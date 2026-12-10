"""Live watchlist matching with the ArcFace-family embedder (SFace / ArcFace / AdaFace) instead of dlib.

`face_matcher: embedder` in config/config.yaml. Same interface as FaceRecognizerDB (recognize_detail,
confidence, tolerance), so RecognitionStage and its 2-vote rule are unchanged. The gallery is the
watchlist vectors stored for the active model (`FaceEncoding.encoding_version == embedder.name`,
written at enrolment or by scripts/reembed_faces.py); dlib vectors are a different space and are
never compared with these.

Similarity is cosine; `distance` = 1 - similarity so the stage's confidence works unchanged.

With `aggregate` on (F1, core/recognition/track_aggregate.py) each read joins its track's pool of
best-quality faces and the pooled template is matched instead of the single read.

Runs in the pipeline process (OpenCV DNN / onnxruntime, no dlib): one lock, since the YuNet and
embedder objects are not thread-safe.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np

from core.recognition import embedder as embedder_mod
from core.recognition import quality
from core.recognition.track_aggregate import TrackAggregator, face_quality
from utils import face_detect

logger = logging.getLogger("HumanAnalysis")

GalleryLoader = Callable[[str], Tuple[List[np.ndarray], List[str]]]


class EmbedMatcher:
    def __init__(self, emb: embedder_mod.Embedder, loader: GalleryLoader, threshold: float = 0.5,
                 min_margin: float = 0.05, cache_ttl: float = 30.0, aggregate: bool = False,
                 top_k: int = 5, min_quality: float = 0.05):
        self.emb = emb
        self.loader = loader
        self.threshold = threshold
        self.tolerance = 1.0 - threshold          # distance at the threshold (stage confidence)
        self.min_margin = min_margin
        self.cache_ttl = cache_ttl
        self.aggregator = TrackAggregator(top_k=top_k, min_quality=min_quality,
                                          threshold=threshold, margin=min_margin) if aggregate else None
        self._lock = threading.Lock()
        self._cache: Optional[Tuple[np.ndarray, List[str]]] = None
        self._loaded_at = 0.0
        self._warned_empty = False

    @property
    def name(self) -> str:
        return self.emb.name

    def _gallery(self) -> Tuple[np.ndarray, List[str]]:
        if self._cache is None or time.time() - self._loaded_at > self.cache_ttl:
            vecs, names = self.loader(self.emb.name)
            m = np.stack([v / (np.linalg.norm(v) + 1e-9) for v in vecs]).astype(np.float32) \
                if vecs else np.zeros((0, self.emb.dim or 1), np.float32)
            self._cache, self._loaded_at = (m, list(names)), time.time()
            if not names and not self._warned_empty:
                logger.warning(f"Face matcher {self.emb.name}: no watchlist vectors for this model. "
                               "Run scripts/reembed_faces.py")
                self._warned_empty = True
        return self._cache

    def invalidate_cache(self):
        self._cache = None

    def match(self, sims: np.ndarray, names: List[str]) -> Optional[Tuple[str, float, float]]:
        """(person, similarity, margin over the next person) or None."""
        best: Dict[str, float] = {}
        for s, n in zip(sims, names):
            best[n] = max(best.get(n, -1.0), float(s))
        if not best:
            return None
        ranked = sorted(best.items(), key=lambda kv: -kv[1])
        name, top = ranked[0]
        margin = top - (ranked[1][1] if len(ranked) > 1 else self.threshold)
        if top < self.threshold or (len(ranked) > 1 and margin < self.min_margin):
            return None
        return name, top, margin

    def read(self, face_bgr: np.ndarray) -> Optional[Tuple[np.ndarray, float]]:
        """(unit vector, quality 0..1) of the largest good face, or None."""
        with self._lock:
            rows = face_detect.yunet_rows(face_bgr)
            if len(rows) == 0:
                return None
            row = max(rows, key=lambda r: r[2] * r[3])
            x, y, w, h = (int(round(v)) for v in row[:4])
            crop = face_bgr[max(0, y):y + h, max(0, x):x + w]
            ok, _, _ = quality.check(crop, row)
            if not ok:
                return None
            vec = self.emb.embed(face_bgr, row)
        if vec is None:
            return None
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        q = face_quality(min(w, h), quality.sharpness(cv2.resize(gray, (112, 112))),
                         quality.yaw_from_landmarks(row))
        return vec, q

    def recognize_detail(self, face_roi, source=None) -> Optional[dict]:
        got = self.read(face_roi)
        if got is None:
            return None
        vec, q = got
        gallery, names = self._gallery()
        if not names:
            return None
        if self.aggregator is not None and source is not None:
            self.aggregator.add(source, vec, q)
            res = self.aggregator.identify(source, gallery, names)
            if res is None:
                return None
            name, sim = res
            sims = gallery @ self.aggregator.template(source)
            others = [float(s) for s, n in zip(sims, names) if n != name]
            margin = sim - (max(others) if others else self.threshold)
        else:
            res = self.match(gallery @ vec, names)
            if res is None:
                return None
            name, sim, margin = res
        return {"name": name, "distance": round(1.0 - sim, 4), "margin": round(margin, 4)}

    def forget(self, sources) -> None:
        if self.aggregator is not None:
            self.aggregator.forget(sources)

    @staticmethod
    def confidence(distance: float, tolerance: float) -> float:
        """Same scale as FaceRecognizerDB: 1.0 at distance 0, 0.5 at the tolerance."""
        return round(max(0.0, min(1.0, 1.0 - distance / (2 * tolerance))), 3)
