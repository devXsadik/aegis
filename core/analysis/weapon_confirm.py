"""Associate weapon detections with person tracks and confirm over time.

A single frame is never treated as certain: a weapon alert fires only when the
same track (or the unassigned bucket) has a weapon hit in at least `min_hits`
of the last `window` processed frames. Before that, WeaponScreen drops hits that
are tiny, or not in anyone's hand and not confident enough.
"""

from collections import Counter, defaultdict, deque
from typing import Iterable, List, Optional

UNASSIGNED = -1


def overlap_ratio(weapon_bbox, person_bbox) -> float:
    """Fraction of the weapon box that lies inside the person box."""
    wx1, wy1, wx2, wy2 = weapon_bbox
    px1, py1, px2, py2 = person_bbox
    iw = min(wx2, px2) - max(wx1, px1)
    ih = min(wy2, py2) - max(wy1, py1)
    area = max(1, (wx2 - wx1) * (wy2 - wy1))
    return max(0, iw) * max(0, ih) / area


def associate(weapon_detections: Iterable[dict], tracks, min_overlap: float = 0.3) -> dict:
    """Map track_id -> best weapon detection. Unmatched weapons go to UNASSIGNED."""
    boxes = {}
    for t in tracks:
        if t.is_confirmed():
            boxes[t.track_id] = tuple(map(int, t.to_ltrb()))

    out: dict = {}
    for w in weapon_detections:
        best_id: Optional[int] = None
        best = min_overlap
        for tid, pb in boxes.items():
            r = overlap_ratio(w["bbox"], pb)
            if r >= best:
                best, best_id = r, tid
        key = UNASSIGNED if best_id is None else best_id
        if key not in out or w["score"] > out[key]["score"]:
            out[key] = w
    return out


class WeaponConfirmer:
    """A weapon alert needs hits in `min_hits` of the last `window` processed frames.

    The model often names the same object differently from frame to frame (churi / boti / ramda):
    the confirmed detection carries the class seen most often in the window (`class_name`), with
    `class_votes`, so the alert names what was seen most, not whatever the last frame said.

    Fast path: `strong_hits` hits at or above `strong_score` in the window confirm too. A weapon
    the model is sure of should not wait for 4 frames: replayed on own-webcam clips the alert came
    one to two processed frames sooner, and false hits that strong rarely repeat (single-frame false
    alarms above 0.7 were 2 in 117 no-weapon images). `strong_hits` 0 turns the fast path off."""

    def __init__(self, window: int = 5, min_hits: int = 3, strong_score: float = 0.7, strong_hits: int = 0):
        self.window = window
        self.min_hits = min_hits
        self.strong_score = strong_score
        self.strong_hits = strong_hits
        self._hist = defaultdict(lambda: deque(maxlen=window))
        self._scores = defaultdict(lambda: deque(maxlen=window))
        self._classes = defaultdict(lambda: deque(maxlen=window))

    def _strong(self, key) -> bool:
        if self.strong_hits <= 0:
            return False
        return sum(1 for s in self._scores[key] if s >= self.strong_score) >= self.strong_hits

    def update(self, assigned: dict) -> set:
        """Feed one processed frame; return keys confirmed on this frame."""
        for key in set(self._hist) | set(assigned):
            self._hist[key].append(key in assigned)
            hit = assigned.get(key)
            self._classes[key].append(hit.get("class_name") if isinstance(hit, dict) else None)
            self._scores[key].append(float(hit.get("score", 0.0)) if isinstance(hit, dict) else 0.0)
        confirmed = {
            k for k, h in self._hist.items()
            if k in assigned and (sum(h) >= self.min_hits or self._strong(k))
        }
        for k in [k for k, h in self._hist.items() if not any(h)]:
            del self._hist[k]
            self._classes.pop(k, None)
            self._scores.pop(k, None)
        return confirmed

    def dominant_class(self, key) -> Optional[str]:
        votes = Counter(c for c in self._classes.get(key, ()) if c)
        return votes.most_common(1)[0][0] if votes else None

    def confirmed_detection(self, key, hit: dict) -> dict:
        """`hit` with the window's majority class (the raw class of this frame kept as `frame_class`)."""
        votes = Counter(c for c in self._classes.get(key, ()) if c)
        best = votes.most_common(1)[0][0] if votes else hit.get("class_name")
        return {**hit, "frame_class": hit.get("class_name"), "class_name": best, "class_votes": dict(votes)}


class StaticObjectFilter:
    """Scene fixtures the model keeps calling a weapon: a rod leaning on a wall, a hanging coat, a
    machete-shaped shadow. A real weapon nobody holds does not stay perfectly still in the same
    spot for minutes while everybody ignores it; a fixture does.

    Hits that are not in anyone's hand are remembered by position. A spot hit again and again
    without moving for `still_seconds` becomes a fixture: later unheld hits there are dropped
    (held ones never are: someone picking the object up is exactly what must alert). A fixture not
    hit for `forget_seconds` is forgotten (it was moved, or the light changed)."""

    def __init__(self, still_seconds: float = 20.0, forget_seconds: float = 600.0, same_spot_iou: float = 0.6):
        self.still_seconds = still_seconds
        self.forget_seconds = forget_seconds
        self.same_spot_iou = same_spot_iou
        self._spots: List[dict] = []             # {"bbox", "first", "last", "fixture"}

    @staticmethod
    def _iou(a, b) -> float:
        ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
        iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
        inter = ix * iy
        union = _area(a) + _area(b) - inter
        return inter / union if union > 0 else 0.0

    def _spot(self, bbox) -> Optional[dict]:
        best = max(self._spots, key=lambda sp: self._iou(sp["bbox"], bbox), default=None)
        return best if best is not None and self._iou(best["bbox"], bbox) >= self.same_spot_iou else None

    def filter(self, kept: dict, now: float) -> dict:
        """`kept` from WeaponScreen.screen → the same without hits on known fixtures."""
        self._spots = [sp for sp in self._spots if now - sp["last"] <= self.forget_seconds]
        out = {}
        for key, w in kept.items():
            if w.get("held") is True:
                out[key] = w
                continue
            sp = self._spot(w["bbox"])
            if sp is None:
                self._spots.append({"bbox": tuple(w["bbox"]), "first": now, "last": now, "fixture": False})
                out[key] = w
                continue
            sp["last"] = now
            if now - sp["first"] >= self.still_seconds:
                sp["fixture"] = True
            if not sp["fixture"]:
                out[key] = w
        return out

    @property
    def fixtures(self) -> List[tuple]:
        return [sp["bbox"] for sp in self._spots if sp["fixture"]]


WRISTS = ("left_wrist", "right_wrist")


def _gap(point, box) -> float:
    """Distance from a point to a box (0 when inside)."""
    x, y = point
    x1, y1, x2, y2 = box
    dx = max(x1 - x, 0, x - x2)
    dy = max(y1 - y, 0, y - y2)
    return (dx * dx + dy * dy) ** 0.5


def held_in_hand(weapon_bbox, person_bbox, kpts: Optional[dict], reach: float = 0.25) -> Optional[bool]:
    """True: a wrist is on or next to the weapon. False: wrists are visible but away from it.
    None: no visible wrist (no pose, hands hidden), so it cannot be told."""
    wrists = [kpts[w][:2] for w in WRISTS if kpts and w in kpts]
    if not wrists:
        return None
    limit = reach * max(1, person_bbox[3] - person_bbox[1])     # a fraction of the person's height
    return any(_gap(p, weapon_bbox) <= limit for p in wrists)


def _area(b) -> float:
    return max(0, b[2] - b[0]) * max(0, b[3] - b[1])


SHOULDERS = ("left_shoulder", "right_shoulder")


def raised_weapon(weapon_bbox, person_bbox, kpts: Optional[dict], reach: float = 0.25) -> bool:
    """A wrist holding the weapon is above the shoulders: arm raised to strike or aim. The
    threatening posture is worth saying in the alert (the operator judges urgency from it)."""
    if not kpts:
        return False
    shoulders = [kpts[s][1] for s in SHOULDERS if s in kpts]
    if not shoulders:
        return False
    limit = reach * max(1, person_bbox[3] - person_bbox[1])
    top = min(shoulders)
    for w in WRISTS:
        if w in kpts:
            x, y = kpts[w][:2]
            if y < top and _gap((x, y), weapon_bbox) <= limit:
                return True
    return False


class WeaponScreen:
    """Per-frame checks before a weapon hit counts towards confirmation.

    Phones, tools, umbrellas, clothing and whole bodies are the usual false weapons. Cheap cues:
    - tiny boxes: below `min_side_px` the model mostly guesses;
    - huge boxes: a weapon is a hand-held object. A box over `max_frame_frac` of the frame, over
      `max_person_frac` of the person it is on, or nearly the same box as that person (IoU over
      `max_person_iou`) is the model mistaking a body, a coat or a door for a blade;
    - per class: `class_min_score` raises the bar for classes the model confuses most;
    - not in a hand: if the person's wrists are visible but away from the box (or there is no
      person), the hit must reach `unheld_min_score`; if the hands cannot be seen, `unknown_min_score`.
    Each kept detection gets `held` (True / False / None) for the alert text.
    """

    def __init__(self, min_side_px: int = 14, unheld_min_score: float = 0.65, reach: float = 0.25,
                 unknown_min_score: float = 0.55, max_frame_frac: float = 0.25, max_person_frac: float = 0.45,
                 max_person_iou: float = 0.5, class_min_score: Optional[dict] = None):
        self.min_side_px = min_side_px
        self.unheld_min_score = unheld_min_score
        self.unknown_min_score = unknown_min_score
        self.reach = reach
        self.max_frame_frac = max_frame_frac
        self.max_person_frac = max_person_frac
        self.max_person_iou = max_person_iou
        self.class_min_score = {str(k): float(v) for k, v in (class_min_score or {}).items()}

    def big_enough(self, w: dict) -> bool:
        x1, y1, x2, y2 = w["bbox"]
        return min(x2 - x1, y2 - y1) >= self.min_side_px

    def fits_frame(self, w: dict, frame_shape) -> bool:
        """Not a box covering a large part of the picture, and sure enough for its class."""
        if w["score"] < self.class_min_score.get(str(w.get("class_name")), 0.0):
            return False
        if frame_shape is None:
            return True
        return _area(w["bbox"]) <= self.max_frame_frac * frame_shape[0] * frame_shape[1]

    def fits_person(self, w: dict, person_box) -> bool:
        """A hand-held object is a small part of the person holding it."""
        p = _area(person_box)
        if p <= 0:
            return True
        a = _area(w["bbox"])
        x1, y1 = max(w["bbox"][0], person_box[0]), max(w["bbox"][1], person_box[1])
        x2, y2 = min(w["bbox"][2], person_box[2]), min(w["bbox"][3], person_box[3])
        inter = max(0, x2 - x1) * max(0, y2 - y1)
        iou = inter / (a + p - inter) if a + p - inter > 0 else 0.0
        return a <= self.max_person_frac * p and iou <= self.max_person_iou

    def screen(self, assigned: dict, tracks, poses: Optional[dict] = None) -> dict:
        """`assigned` from associate() → the hits that count this frame, each with `held`."""
        boxes = {t.track_id: tuple(map(int, t.to_ltrb())) for t in tracks if t.is_confirmed()}
        kept = {}
        for key, w in assigned.items():
            if key != UNASSIGNED and not self.fits_person(w, boxes[key]):
                continue
            kpts = (poses or {}).get(key, {}).get("kpts") if key != UNASSIGNED else None
            held = None if key == UNASSIGNED else held_in_hand(w["bbox"], boxes[key], kpts, self.reach)
            need = (0.0 if held is True
                    else self.unknown_min_score if (held is None and key != UNASSIGNED)
                    else self.unheld_min_score)
            if w["score"] >= need:
                raised = bool(held) and raised_weapon(w["bbox"], boxes[key], kpts, self.reach)
                kept[key] = {**w, "held": held, "raised": raised}
        return kept


def weapon_guards(weapon_cfg: Optional[dict]) -> tuple:
    """(WeaponScreen, WeaponConfirmer, StaticObjectFilter) from config.yaml's `weapon:` section.
    One place, so the pipeline and the alert-chain ablation (training/eval_alert_chain.py) use the
    same guards with the same settings."""
    c = weapon_cfg or {}
    screen = WeaponScreen(
        min_side_px=int(c.get("min_box_side_px", 14)),
        unheld_min_score=float(c.get("unheld_min_score", 0.65)),
        unknown_min_score=float(c.get("hands_hidden_min_score", 0.55)),
        reach=float(c.get("hand_reach", 0.25)),
        max_frame_frac=float(c.get("max_frame_fraction", 0.25)),
        max_person_frac=float(c.get("max_person_fraction", 0.45)),
        max_person_iou=float(c.get("max_person_iou", 0.5)),
        class_min_score=c.get("class_min_score") or {},
    )
    confirmer = WeaponConfirmer(window=int(c.get("confirm_window", 6)), min_hits=int(c.get("confirm_hits", 4)),
                                strong_score=float(c.get("strong_score", 0.7)), strong_hits=int(c.get("strong_hits", 2)))
    static = StaticObjectFilter(still_seconds=float(c.get("fixture_still_seconds", 20)),
                                forget_seconds=float(c.get("fixture_forget_seconds", 600)))
    return screen, confirmer, static
