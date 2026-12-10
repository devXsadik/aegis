"""Privacy by default: pixelate the faces of everyone who is not a red-alert subject.

A surveillance system sees thousands of people for every suspect. With `PRIVACY_BLUR` on, the
dashboard stream (`stream`) and also the capture-basket stills (`all`) show bystanders' faces as
coarse mosaics; faces inside a red-alert subject's box (watchlist match, armed, cross-camera
tracked) stay visible. Face recognition and every model still run on the raw frame: only what
leaves the pipeline is changed. Pixelation, not Gaussian blur: a blur of a small face can be
partly undone, a 6x6 mosaic cannot.

    PRIVACY_BLUR=off | stream | all          (default off)

scripts/eval_privacy_blur.py measures it: how often a face model still matches a blurred face.
"""

from __future__ import annotations

import os
import threading
from typing import Iterable, List, Optional, Sequence, Tuple

import numpy as np

Box = Tuple[float, float, float, float]
_local = threading.local()          # one YuNet per thread: camera threads run in parallel


def mode() -> str:
    m = os.getenv("PRIVACY_BLUR", "off").lower()
    return m if m in ("off", "stream", "all") else "off"


def face_boxes(bgr: np.ndarray, min_conf: float = 0.6) -> List[Box]:
    """(x1, y1, x2, y2) of every face YuNet finds; [] when the model is not installed."""
    import cv2

    from utils.face_detect import YUNET_MODEL
    det = getattr(_local, "det", None)
    if det is None:
        det = cv2.FaceDetectorYN.create(str(YUNET_MODEL), "", (320, 320), min_conf, 0.3, 200) \
            if YUNET_MODEL.is_file() else False
        _local.det = det
    if det is False or bgr is None or bgr.size == 0:
        return []
    h, w = bgr.shape[:2]
    det.setInputSize((w, h))
    _, faces = det.detect(bgr)
    return [(float(f[0]), float(f[1]), float(f[0] + f[2]), float(f[1] + f[3])) for f in (faces if faces is not None else [])]


def _inside(face: Box, keep: Sequence[Box]) -> bool:
    cx, cy = (face[0] + face[2]) / 2, (face[1] + face[3]) / 2
    return any(k[0] <= cx <= k[2] and k[1] <= cy <= k[3] for k in keep)


def pixelate(img: np.ndarray, box: Box, blocks: int = 6, pad: float = 0.15) -> None:
    """In place: the box (+ margin for hair / ears) becomes a blocks x blocks mosaic."""
    import cv2
    h, w = img.shape[:2]
    x1, y1, x2, y2 = box
    mx, my = (x2 - x1) * pad, (y2 - y1) * pad
    x1, y1 = max(0, int(x1 - mx)), max(0, int(y1 - my))
    x2, y2 = min(w, int(x2 + mx)), min(h, int(y2 + my))
    if x2 - x1 < 2 or y2 - y1 < 2:
        return
    roi = img[y1:y2, x1:x2]
    small = cv2.resize(roi, (blocks, blocks), interpolation=cv2.INTER_AREA)
    img[y1:y2, x1:x2] = cv2.resize(small, (x2 - x1, y2 - y1), interpolation=cv2.INTER_NEAREST)


def blur_bystanders(img: np.ndarray, keep: Iterable[Box] = (), faces: Optional[List[Box]] = None) -> int:
    """Pixelate, in place, every face whose centre is outside all `keep` boxes. Returns how many."""
    keep = list(keep)
    n = 0
    for f in face_boxes(img) if faces is None else faces:
        if not _inside(f, keep):
            pixelate(img, f)
            n += 1
    return n


def subject_boxes(ctx, scale: float = 1.0) -> List[Box]:
    """Boxes of the red-alert subjects in this frame (watchlist, armed, cross-camera tracked)."""
    if ctx is None:
        return []
    keep_ids = set(getattr(ctx, "criminal_ids", ()) or ()) | set((getattr(ctx, "armed_criminals", None) or {}).keys()) \
        | set((getattr(ctx, "tracked", None) or {}).keys())
    out = []
    for t in getattr(ctx, "tracks", ()) or ():
        if t.track_id in keep_ids:
            x1, y1, x2, y2 = t.to_ltrb()
            out.append((x1 * scale, y1 * scale, x2 * scale, y2 * scale))
    return out
