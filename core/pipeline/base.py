"""
Pipeline Framework — Base Classes
=================================
Provides abstract base for building modular, configurable CV pipelines.

Each stage receives a FrameContext, processes it, and passes it forward.
The SurveillancePipeline orchestrates stages in sequence.
"""

import time
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

logger = logging.getLogger("HumanAnalysis")
STAGE_ERROR_LOG_SECONDS = 30.0      # a failing stage logs its trace at most this often


@dataclass
class FrameContext:
    """
    Carries all data through the pipeline.
    Each stage reads what it needs and writes its results back.
    """

    # --- Input ---
    frame: np.ndarray                          # BGR frame from camera
    frame_number: int = 0
    timestamp: float = 0.0                     # time.time()
    camera_id: str = ""
    camera_location: str = ""
    camera_name: str = ""
    camera_lat: Optional[float] = None
    camera_lng: Optional[float] = None

    # --- Detection results ---
    human_detections: list = field(default_factory=list)    # [(bbox, conf, cls)]
    vehicle_detections: list = field(default_factory=list)  # [{"bbox", "score", ...}]
    weapon_detections: list = field(default_factory=list)   # [{"bbox", "score", ...}]
    bag_detections: list = field(default_factory=list)      # backpacks / handbags / suitcases

    # --- Tracking results ---
    tracks: list = field(default_factory=list)              # DeepSORT tracks
    vehicle_tracks: list = field(default_factory=list)

    # --- Recognition results ---
    identities: dict = field(default_factory=dict)          # track_id → name
    identity_conf: dict = field(default_factory=dict)        # track_id → real match confidence (0-1)
    criminal_ids: set = field(default_factory=set)           # track_ids of criminals
    active_criminals: list = field(default_factory=list)     # criminal names in frame

    # --- Behavior & Anomaly ---
    suspicious_tracks: dict = field(default_factory=dict)   # track_id → reasons
    poses: dict = field(default_factory=dict)               # track_id → {"bbox", "kpts": {name: (x, y, conf)}}
    anomalies: list = field(default_factory=list)           # anomaly dicts

    # --- Analytics ---
    heatmap: Optional[np.ndarray] = None
    dwell_stats: dict = field(default_factory=dict)
    traffic_flow: dict = field(default_factory=dict)

    # --- ANPR ---
    plate_detections: list = field(default_factory=list)    # [{"plate_number", ...}]
    watchlisted_plates: list = field(default_factory=list)

    # --- Aggregated ---
    threat_score: int = 0
    weapon_present: bool = False                            # raw, unconfirmed
    fire_detections: list = field(default_factory=list)
    confirmed_fire: dict = field(default_factory=dict)      # {'fire': detection}
    fall_tracks: dict = field(default_factory=dict)         # track_id → {'bbox'}
    fight_tracks: set = field(default_factory=set)          # tracks in a possible fight (fight.enabled)
    confirmed_weapons: dict = field(default_factory=dict)   # track_id|-1 → detection
    # People once confirmed armed: criminal subjects for the rest of their track, weapon visible or
    # not (track_id → {"first", "last_armed", "score"}; OutputStage)
    armed_criminals: dict = field(default_factory=dict)
    tracked: dict = field(default_factory=dict)             # track_id → cross-camera Target
    associates: dict = field(default_factory=dict)          # track_id → {level, seconds, subject, text}: time next to a subject
    live_flags: list = field(default_factory=list)          # red alerts in view now: [{type, label, origin}]
    alerts_to_send: list = field(default_factory=list)
    evidence_to_save: list = field(default_factory=list)

    # --- Metadata ---
    metadata: dict = field(default_factory=dict)


class PipelineStage(ABC):
    """Abstract base class for a pipeline stage."""

    def __init__(self, name: str, enabled: bool = True):
        self.name = name
        self.enabled = enabled
        self._total_time_ms: float = 0.0
        self._call_count: int = 0
        self._recent_ms: float = 0.0          # moving average: the all-time mean hides a slowdown now
        self._max_ms: float = 0.0
        self._errors: int = 0
        self._last_error: Optional[str] = None
        self._last_logged: float = 0.0

    @abstractmethod
    def process(self, ctx: FrameContext) -> FrameContext:
        """Process the frame context and return the (possibly modified) context."""
        ...

    def __call__(self, ctx: FrameContext) -> FrameContext:
        if not self.enabled:
            return ctx
        start = time.perf_counter()
        try:
            result = self.process(ctx)
        except Exception as e:  # noqa: BLE001
            # One stage failing must not lose the frame for the others: a TypeError in the weapon
            # alert once dropped every later stage (and every weapon alert) without a trace.
            result = ctx
            self._errors += 1
            self._last_error = f"{type(e).__name__}: {e}"
            now = time.monotonic()
            if now - self._last_logged > STAGE_ERROR_LOG_SECONDS:   # full trace, but not every frame
                self._last_logged = now
                logger.exception(f"Pipeline stage '{self.name}' failed ({self._errors} so far): {e}")
        elapsed_ms = (time.perf_counter() - start) * 1000
        self._total_time_ms += elapsed_ms
        self._call_count += 1
        self._recent_ms = elapsed_ms if self._call_count == 1 else self._recent_ms * 0.9 + elapsed_ms * 0.1
        self._max_ms = max(self._max_ms, elapsed_ms)
        return result

    @property
    def avg_time_ms(self) -> float:
        return self._total_time_ms / max(self._call_count, 1)

    def get_stats(self) -> dict:
        return {
            "name": self.name,
            "enabled": self.enabled,
            "calls": self._call_count,
            "avg_ms": round(self.avg_time_ms, 2),
            "recent_ms": round(self._recent_ms, 2),
            "max_ms": round(self._max_ms, 2),
            "total_ms": round(self._total_time_ms, 2),
            "errors": self._errors,
            "last_error": self._last_error,
        }


class SurveillancePipeline:
    """
    Orchestrates a sequence of PipelineStage instances.

    Usage:
        pipeline = SurveillancePipeline()
        pipeline.add_stage(DetectionStage(...))
        pipeline.add_stage(TrackingStage(...))
        ...
        ctx = pipeline.run(frame, camera_id="gate_1")
    """

    def __init__(self):
        self.stages: list[PipelineStage] = []
        self._frame_count = 0

    def add_stage(self, stage: PipelineStage):
        """Add a stage to the end of the pipeline."""
        self.stages.append(stage)
        logger.info(f"Pipeline: added stage '{stage.name}' (enabled={stage.enabled})")

    def run(self, frame: np.ndarray, camera_id: str = "",
            camera_location: str = "", camera_name: str = "",
            camera_lat: Optional[float] = None,
            camera_lng: Optional[float] = None) -> FrameContext:
        """Run all stages on the given frame."""
        self._frame_count += 1
        ctx = FrameContext(
            frame=frame,
            frame_number=self._frame_count,
            timestamp=time.time(),
            camera_id=camera_id,
            camera_location=camera_location,
            camera_name=camera_name,
            camera_lat=camera_lat,
            camera_lng=camera_lng,
        )
        for stage in self.stages:
            ctx = stage(ctx)
        return ctx

    def get_stats(self) -> dict:
        """Return per-stage timing statistics."""
        return {
            "frame_count": self._frame_count,
            "stages": [s.get_stats() for s in self.stages],
        }

