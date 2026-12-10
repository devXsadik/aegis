"""Quality-aware identity per track (F1): pool a track's face embeddings, weighted by face quality.

The live rule matches every face read on its own and names a track after 2 agreeing reads
(core/recognition/voting.py). At CCTV distance most reads are small, blurred or turned, and each
one is matched (or missed) alone. Here a track keeps its best `top_k` embeddings, ranked by a
quality score (size × sharpness × frontalness, core/recognition/quality.py), and the quality-
weighted mean of those is matched once — one decent template instead of several bad votes.

Two thresholds, both cosine similarity: a track is named when the pooled vector reaches
`threshold` against an enrolled person AND beats the runner-up by `margin`. Bad reads (quality
under `min_quality`) never enter the pool, so they cannot drag a good template down.

scripts/eval_face_tracks.py compares this with the per-frame voting rule on the same tracks.
"""

from __future__ import annotations

import heapq
from collections import defaultdict
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np


def face_quality(face_px: float, sharpness: float, yaw_deg: Optional[float],
                 full_px: float = 80.0, full_sharp: float = 180.0) -> float:
    """0..1: 1 for a frontal, sharp face at least `full_px` tall. Same cues as quality.check."""
    size = min(1.0, max(0.0, face_px / full_px))
    sharp = min(1.0, max(0.0, sharpness / full_sharp))
    turn = 1.0 if yaw_deg is None else max(0.0, 1.0 - abs(yaw_deg) / 90.0)
    return round(size * sharp * turn, 4)


class TrackAggregator:
    def __init__(self, top_k: int = 5, min_quality: float = 0.05, threshold: float = 0.36, margin: float = 0.05):
        self.top_k, self.min_quality = top_k, min_quality
        self.threshold, self.margin = threshold, margin
        self._pool: Dict[object, List[Tuple[float, int, np.ndarray]]] = defaultdict(list)
        self._n = 0

    def add(self, track_id, embedding: np.ndarray, quality: float) -> None:
        if embedding is None or quality < self.min_quality:
            return
        v = np.asarray(embedding, np.float32).ravel()
        v = v / (np.linalg.norm(v) + 1e-9)
        self._n += 1                                     # tie-breaker: heap never compares arrays
        heap = self._pool[track_id]
        item = (float(quality), self._n, v)
        if len(heap) < self.top_k:
            heapq.heappush(heap, item)
        elif quality > heap[0][0]:
            heapq.heapreplace(heap, item)

    def template(self, track_id) -> Optional[np.ndarray]:
        heap = self._pool.get(track_id)
        if not heap:
            return None
        w = np.array([q for q, _, _ in heap], np.float32)
        v = (np.stack([e for _, _, e in heap]) * w[:, None]).sum(0)
        return v / (np.linalg.norm(v) + 1e-9)

    def identify(self, track_id, gallery: np.ndarray, names: Sequence[str]) -> Optional[Tuple[str, float]]:
        """(name, similarity) or None. `gallery`: (n, d) unit vectors, several rows per person allowed."""
        t = self.template(track_id)
        if t is None or len(gallery) == 0:
            return None
        sims = np.asarray(gallery, np.float32) @ t
        best: Dict[str, float] = {}
        for s, n in zip(sims, names):
            best[n] = max(best.get(n, -1.0), float(s))
        ranked = sorted(best.items(), key=lambda kv: -kv[1])
        name, top = ranked[0]
        second = ranked[1][1] if len(ranked) > 1 else -1.0
        if top >= self.threshold and top - second >= self.margin:
            return name, top
        return None

    def forget(self, track_ids) -> None:
        """Drop these tracks only (the live pipeline shares one aggregator between cameras)."""
        for tid in track_ids:
            self._pool.pop(tid, None)

    def prune(self, live_ids) -> None:
        for tid in [t for t in self._pool if t not in live_ids]:
            del self._pool[tid]
