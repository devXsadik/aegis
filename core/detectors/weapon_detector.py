"""Weapon detector.

On CCTV a weapon is 15-40 px across; the model was trained on photos where it is ~100 px, and
scanning a 1920x1080 frame at 640 px shrinks it three times more. `mode` decides where it looks:

    full         the whole frame (old behaviour; finds close-ups and weapons nobody holds)
    person_crop  each person (box widened to take in outstretched arms) cut out and enlarged to
                 `crop_size`, so a knife in a hand is back at the size the model knows. One batched
                 pass for up to `max_crops` people (most confident first).
    both         full frame + person crops, overlapping boxes merged (default)

Two extra looks, each off unless configured (config.yaml `weapon:`):

    hand_crops   a square around each visible wrist of the latest pose pass, enlarged to
                 `hand_crop_size`: what a person holds is where the hands are, and a hand crop
                 enlarges it ~2-3x more than the whole-person crop does.
    tiles        the full frame split into N x N overlapping tiles (SAHI-style) for 2-4K cameras:
                 the model sees each tile at its own resolution instead of the frame shrunk to 640.

With more people in view than `max_crops`, the close look rotates through them frame by frame
(most confident first), so a fifth person in a crowd is also inspected, not only the top four.
"""

from __future__ import annotations

from typing import List, Optional, Sequence

import numpy as np
from ultralytics import YOLO

from core.detectors.device import lock_for, read_boxes

MODES = ("full", "person_crop", "both")


def crop_region(box, frame_shape, pad_x: float = 0.35, pad_y: float = 0.12):
    """Person box widened (arms, a raised blade) and clipped to the frame → (x1, y1, x2, y2)."""
    h, w = frame_shape[:2]
    x1, y1, x2, y2 = box
    bw, bh = x2 - x1, y2 - y1
    return (max(0, int(x1 - pad_x * bw)), max(0, int(y1 - pad_y * bh)),
            min(w, int(x2 + pad_x * bw)), min(h, int(y2 + pad_y * bh)))


def hand_region(wrist, person_h: float, frame_shape, frac: float = 0.6):
    """Square around a wrist, `frac` of the person's height on a side (a forearm and what the hand
    holds), clipped to the frame → (x1, y1, x2, y2)."""
    h, w = frame_shape[:2]
    half = max(8.0, frac * person_h / 2)
    x, y = wrist
    return (max(0, int(x - half)), max(0, int(y - half)), min(w, int(x + half)), min(h, int(y + half)))


def tile_regions(frame_shape, n: int = 2, overlap: float = 0.2):
    """n x n tiles covering the frame, each overlapping its neighbours by `overlap` of a tile, so an
    object cut by a tile edge is whole in the next one → [(x1, y1, x2, y2)]."""
    h, w = frame_shape[:2]
    if n < 2:
        return [(0, 0, w, h)]
    tw, th = w / (n - (n - 1) * overlap), h / (n - (n - 1) * overlap)
    sx, sy = tw * (1 - overlap), th * (1 - overlap)
    out = []
    for r in range(n):
        for c in range(n):
            x1, y1 = int(c * sx), int(r * sy)
            x2 = w if c == n - 1 else min(w, int(x1 + tw))      # the last column / row reaches the edge
            y2 = h if r == n - 1 else min(h, int(y1 + th))
            out.append((x1, y1, x2, y2))
    return out


WRISTS = ("left_wrist", "right_wrist")


def wrists_from_poses(poses: Optional[dict], min_conf: float = 0.3) -> list:
    """Visible wrists of the last pose pass → [((x, y), person_height)]."""
    out = []
    for p in (poses or {}).values():
        kpts, box = p.get("kpts") or {}, p.get("bbox")
        if not box:
            continue
        ph = max(1.0, float(box[3] - box[1]))
        for name in WRISTS:
            k = kpts.get(name)
            if k is not None and (len(k) < 3 or k[2] >= min_conf):
                out.append(((float(k[0]), float(k[1])), ph))
    return out


def to_frame(box, region, scale: float):
    """A box found in an enlarged crop → frame coordinates."""
    rx, ry = region[0], region[1]
    return (int(rx + box[0] / scale), int(ry + box[1] / scale),
            int(rx + box[2] / scale), int(ry + box[3] / scale))


def _iou(a, b) -> float:
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def merge(dets: Sequence[dict], iou: float = 0.45) -> List[dict]:
    """Class-agnostic NMS: the same weapon seen in the frame and in a crop (or in two overlapping
    crops) is kept once, with the higher score."""
    kept: List[dict] = []
    for d in sorted(dets, key=lambda d: d["score"], reverse=True):
        if all(_iou(d["bbox"], k["bbox"]) < iou for k in kept):
            kept.append(d)
    return kept


class WeaponDetector:
    # Defaults for the optional looks (also for instances built without __init__, as tests do).
    hand_crops = False
    hand_crop_size = 320
    max_hand_crops = 4
    hand_crop_frac = 0.6
    tiles = 0
    tta = False
    score_temperature = 1.0
    _turn = 0

    def __init__(self, model_path: str, conf_threshold: float = 0.4, device: str = "cpu",
                 mode: str = "both", crop_size: int = 640, max_crops: int = 4, min_person_px: int = 40,
                 hand_crops: bool = False, hand_crop_size: int = 320, max_hand_crops: int = 4,
                 hand_crop_frac: float = 0.6, tiles: int = 0, tta: bool = False, model=None,
                 score_temperature: float = 1.0):
        self.model = model if model is not None else YOLO(model_path)
        self.names = dict(getattr(self.model, "names", {}) or {})
        self.conf_threshold = conf_threshold
        self.device = device
        self.mode = mode if mode in MODES else "both"
        self.crop_size = crop_size
        self.max_crops = max_crops
        self.min_person_px = min_person_px      # smaller people: even enlarged, nothing to see
        self.hand_crops = hand_crops
        self.hand_crop_size = hand_crop_size
        self.max_hand_crops = max_hand_crops
        self.hand_crop_frac = hand_crop_frac
        self.tiles = int(tiles or 0)
        self.tta = bool(tta)                    # flipped + rescaled passes (Ultralytics augment)
        # Temperature from training/calibration.py: score' = sigmoid(logit(score) / T). 1 = raw scores.
        self.score_temperature = float(score_temperature or 1.0)
        self._turn = 0                         # rotates the close look through a crowd
        self._lock = lock_for(device)

    def _scale(self, p: float) -> float:
        if self.score_temperature == 1.0:
            return p
        p = min(max(float(p), 1e-6), 1 - 1e-6)
        return float(1 / (1 + np.exp(-np.log(p / (1 - p)) / self.score_temperature)))

    def _raw_threshold(self) -> float:
        """The raw model score whose scaled value is conf_threshold (the model filters raw scores)."""
        if self.score_temperature == 1.0:
            return self.conf_threshold
        c = min(max(self.conf_threshold, 1e-6), 1 - 1e-6)
        return float(1 / (1 + np.exp(-np.log(c / (1 - c)) * self.score_temperature)))

    def _det(self, x1, y1, x2, y2, conf, cls) -> dict:
        return {"bbox": (x1, y1, x2, y2), "score": self._scale(conf), "class_id": cls,
                "class_name": self.names.get(cls, "weapon")}

    def _pick(self, people) -> list:
        """Up to `max_crops` people for a close look: the most confident first, and with more
        people than that, a different group every frame so everyone gets looked at."""
        tall = sorted((p for p in people or [] if (p[0][3] - p[0][1]) >= self.min_person_px),
                      key=lambda p: p[1], reverse=True)
        if len(tall) <= self.max_crops:
            return tall
        start = (self._turn * self.max_crops) % len(tall)
        self._turn += 1
        return [tall[(start + i) % len(tall)] for i in range(self.max_crops)]

    @staticmethod
    def _enlarge(frame, region, size: int):
        import cv2
        rw, rh = region[2] - region[0], region[3] - region[1]
        scale = size / max(rw, rh)
        img = frame[region[1]:region[3], region[0]:region[2]]
        if abs(scale - 1.0) > 0.05:
            img = cv2.resize(img, (max(1, int(rw * scale)), max(1, int(rh * scale))),
                             interpolation=cv2.INTER_LINEAR if scale > 1 else cv2.INTER_AREA)
        else:
            scale = 1.0
        return region, scale, img

    def _hand_crops(self, frame, hands) -> list:
        """[(region, scale, image)] around visible wrists; two hands of one person close together
        share a crop."""
        out, regions = [], []
        for wrist, ph in sorted(hands or [], key=lambda h: -h[1]):
            if ph < self.min_person_px:
                continue
            r = hand_region(wrist, ph, frame.shape, self.hand_crop_frac)
            if r[2] - r[0] < 8 or r[3] - r[1] < 8 or any(_iou(r, q) > 0.5 for q in regions):
                continue
            regions.append(r)
            if len(regions) >= self.max_hand_crops:
                break
        for r in regions:
            out.append(self._enlarge(frame, r, self.hand_crop_size))
        return out

    def _crops(self, frame: np.ndarray, people) -> list:
        """[(region, scale, image)] for the people worth a closer look."""
        import cv2
        picked = self._pick(people)
        out = []
        for box, _conf, _cls in picked:
            region = crop_region(box, frame.shape)
            rw, rh = region[2] - region[0], region[3] - region[1]
            if rw < 8 or rh < 8:
                continue
            scale = self.crop_size / max(rw, rh)
            if scale <= 1.15:                  # already big: the full-frame pass sees it well enough
                if self.mode == "both":
                    continue
                scale = 1.0
            img = frame[region[1]:region[3], region[0]:region[2]]
            if scale != 1.0:
                img = cv2.resize(img, (int(rw * scale), int(rh * scale)), interpolation=cv2.INTER_LINEAR)
            out.append((region, scale, img))
        return out

    def detect(self, frame: np.ndarray, people: Optional[list] = None, hands: Optional[list] = None):
        """`people`: the person detections of this frame ([box, conf, cls]); needed for crops.
        `hands`: [((x, y), person_height)] visible wrists (wrists_from_poses), for hand crops."""
        crops = self._crops(frame, people) if self.mode != "full" and people else []
        if self.hand_crops and hands:
            crops += self._hand_crops(frame, hands)
        full = self.mode in ("full", "both") or not crops     # person_crop with nobody usable: whole frame
        whole = []
        if full:
            if self.tiles >= 2 and max(frame.shape[:2]) > 1280:          # 1080p and up
                whole = [(r, 1.0, frame[r[1]:r[3], r[0]:r[2]]) for r in tile_regions(frame.shape, self.tiles)]
            whole = [((0, 0, frame.shape[1], frame.shape[0]), 1.0, frame)] + whole
        looks = whole + crops
        if not looks:
            return []
        with self._lock:
            extra = {"augment": True} if self.tta else {}
            results = self.model([img for _, _, img in looks], conf=self._raw_threshold(), verbose=False,
                                 device=self.device, **extra)
            per_image = [read_boxes([r]) for r in results]       # tensor reads inside the lock
        dets = []
        for (region, scale, _img), boxes in zip(looks, per_image):
            for x1, y1, x2, y2, conf, cls in boxes:
                dets.append(self._det(*to_frame((x1, y1, x2, y2), region, scale), conf, cls))
        return merge(dets) if len(looks) > 1 else dets
