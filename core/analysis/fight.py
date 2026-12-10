"""Possible fight: two people close together, both moving their arms fast, for a while.

A pose heuristic, not a trained model. The models tried before (ST-GCN fighting/pushing
classes, public VideoMAE fight models) missed real CCTV fights and could not tell staged
fights from normal clips (see AGENTS.md), so this ships OFF (`fight.enabled: false`) and is
meant to be turned on only after scripts/evaluate_accuracy.py shows it stays inside an
acceptable false-alert rate on your cameras.

Per pair of people, on every fresh pose pass:
  close   — box centres within `near` box-widths of each other and heights alike (same depth)
  violent — both people's fastest wrist moved more than `arm_speed` body-heights per second
A pair that is close and violent in at least `min_hits` of the last `window` passes is flagged:
one hand wave is not a fight; a sustained exchange is.

`fight.method: stgcn` uses `FightClassifier` instead: ST-GCN fine-tuned on fight / no-fight CCTV
clips (RWF-2000, Surveillance Camera Fight, own staged clips) by training/train_fight.py, on the
same two-person keypoint clips the action model uses (core.analysis.action.make_clip).
"""

import logging
import threading
from collections import defaultdict, deque
from itertools import combinations
from pathlib import Path
from typing import Dict, Optional, Set, Tuple

import numpy as np

from core.analysis.action import ActionRecognizer

logger = logging.getLogger("HumanAnalysis")
FIGHT_MODEL = Path(__file__).resolve().parents[2] / "models" / "fight_stgcn.onnx"

WRISTS = ("left_wrist", "right_wrist")


def _centre(b):
    return (b[0] + b[2]) / 2, (b[1] + b[3]) / 2


class FightDetector:
    def __init__(self, near: float = 1.3, arm_speed: float = 1.6, window: int = 6, min_hits: int = 4,
                 min_conf: float = 0.3):
        self.near, self.arm_speed = near, arm_speed
        self.window, self.min_hits, self.min_conf = window, min_hits, min_conf
        self._last: Dict[int, Tuple[float, dict, float]] = {}          # tid -> (t, wrists, body height)
        self._pairs = defaultdict(lambda: deque(maxlen=window))

    @classmethod
    def from_config(cls, cfg: Optional[dict], base_dir: Optional[str] = None):
        """None when off; FightClassifier for `method: stgcn` when its model exists, else this heuristic."""
        cfg = cfg or {}
        if not cfg.get("enabled", False):
            return None
        if cfg.get("method", "heuristic") == "stgcn":
            path = Path(cfg.get("model") or FIGHT_MODEL)
            if base_dir and not path.is_absolute():
                path = Path(base_dir) / path
            if path.is_file():
                keys = ("window_seconds", "every_seconds", "min_confidence", "votes_window", "votes_needed")
                return FightClassifier(model_path=path, **{k: cfg[k] for k in keys if k in cfg})
            logger.warning(f"fight.method stgcn: no model at {path} (training/train_fight.py); using the heuristic")
        keys = ("near", "arm_speed", "window", "min_hits", "min_conf")
        return cls(**{k: cfg[k] for k in keys if k in cfg})

    def _arm_speed(self, tid: int, pose: dict, now: float) -> Optional[float]:
        """Fastest wrist speed in body-heights per second since this person's previous pose."""
        x1, y1, x2, y2 = pose["bbox"]
        height = max(1.0, y2 - y1)
        wrists = {w: pose["kpts"][w][:2] for w in WRISTS
                  if w in pose["kpts"] and pose["kpts"][w][2] >= self.min_conf}
        prev = self._last.get(tid)
        self._last[tid] = (now, wrists, height)
        if not prev or now <= prev[0]:
            return None
        t0, before, h0 = prev
        moves = [((wrists[w][0] - before[w][0]) ** 2 + (wrists[w][1] - before[w][1]) ** 2) ** 0.5
                 for w in wrists if w in before]
        if not moves:
            return None
        return max(moves) / ((height + h0) / 2) / (now - t0)

    def update(self, now: float, poses: Dict[int, dict], frame_shape=None) -> Set[int]:
        """`poses`: track_id -> {'bbox', 'kpts'} from this pose pass. Returns tracks in a likely fight."""
        speeds = {tid: self._arm_speed(tid, p, now) for tid, p in poses.items()}
        for tid in [t for t in self._last if t not in poses]:
            del self._last[tid]
        flagged: Set[int] = set()
        seen = set()
        for a, b in combinations(sorted(poses), 2):
            pa, pb = poses[a]["bbox"], poses[b]["bbox"]
            wa, wb = pa[2] - pa[0], pb[2] - pb[0]
            ha, hb = pa[3] - pa[1], pb[3] - pb[1]
            (ax, ay), (bx, by) = _centre(pa), _centre(pb)
            close = (abs(ax - bx) <= self.near * (wa + wb) / 2 and abs(ay - by) <= 0.5 * (ha + hb) / 2
                     and min(ha, hb) / max(ha, hb, 1) >= 0.6)
            violent = all(s is not None and s >= self.arm_speed for s in (speeds[a], speeds[b]))
            key = (a, b)
            seen.add(key)
            self._pairs[key].append(close and violent)
            if sum(self._pairs[key]) >= self.min_hits:
                flagged |= {a, b}
        for key in [k for k in self._pairs if k not in seen]:
            del self._pairs[key]
        return flagged


class FightClassifier(ActionRecognizer):
    """Learned fight detector: the action recogniser's machinery (keypoint history, background
    thread, two-person clips) with a 2-class ST-GCN (no_fight, fight).

    One clip is never enough: a track is flagged when `votes_needed` of its last `votes_window`
    classifications reached `min_confidence` (the same N-of-W idea that cut weapon false alarms).
    Returns the flagged tracks and, for each, the nearest other person in the clip's last frame.
    """

    def __init__(self, model_path: Path = FIGHT_MODEL, window_seconds: float = 3.0, every_seconds: float = 0.5,
                 min_confidence: float = 0.7, votes_window: int = 4, votes_needed: int = 2):
        super().__init__(model_path=model_path, window_seconds=window_seconds, every_seconds=every_seconds,
                         min_confidence=min_confidence)
        self.votes_window, self.votes_needed = votes_window, votes_needed
        self._votes: Dict[int, deque] = defaultdict(lambda: deque(maxlen=votes_window))
        self._vote_lock = threading.Lock()

    def update(self, now: float, poses: Dict[int, dict], frame_shape=None) -> Set[int]:
        if frame_shape is None:
            frame_shape = (1080, 1920)
        flagged = set(super().update(now, frame_shape, poses))
        with self._vote_lock:
            for tid in [t for t in self._votes if t not in poses]:
                del self._votes[tid]
        partners = set()
        for tid in flagged:                        # the person they are fighting with
            me = poses.get(tid, {}).get("bbox")
            if me is None:
                continue
            others = [(abs((b["bbox"][0] + b["bbox"][2]) - (me[0] + me[2])), o) for o, b in poses.items() if o != tid]
            if others:
                partners.add(min(others, key=lambda x: x[0])[1])
        return flagged | partners

    def _classify(self, tid: int, clip: np.ndarray) -> None:
        try:
            self.net.setInput(clip)
            logits = self.net.forward()[0]
        except Exception as e:
            logger.warning(f"Fight classifier error: {e}")
            return
        prob = np.exp(logits - logits.max())
        prob /= prob.sum()
        p_fight = float(prob[-1])
        with self._vote_lock:
            votes = self._votes[tid]
            votes.append(p_fight >= self.min_confidence)
            hit = sum(votes) >= self.votes_needed
        with self._lock:
            if hit:
                self._results[tid] = ("fight", "fight", p_fight)
            else:
                self._results.pop(tid, None)
