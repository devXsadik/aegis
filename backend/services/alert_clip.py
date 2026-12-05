"""Video clip of a critical alert → incident evidence.

Stills show who; a clip shows what happened. For every critical alert that opened (or joined) an
incident, CLIP_BEFORE seconds before to CLIP_AFTER seconds after the alert are cut from the
continuous DVR recording and attached to the incident as a system video (chain of custody starts
there; face grouping runs on it like any video).

The DVR closes a segment every 60 s and only then registers it, so the job waits: an alert is tried
every loop until its recording is there, for up to CLIP_GIVE_UP_SECONDS. The outcome (filed, or no
recording) is an incident timeline entry, which is also what stops a second attempt.
"""

from __future__ import annotations

import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

from sqlalchemy.orm import Session

from backend.models.alert import Alert
from backend.models.incident import Incident, IncidentEvent
from clock import utcnow

logger = logging.getLogger("HumanAnalysis")

CLIP_BEFORE = float(os.getenv("CLIP_BEFORE_SECONDS", "10"))
CLIP_AFTER = float(os.getenv("CLIP_AFTER_SECONDS", "10"))
CLIP_GIVE_UP_SECONDS = float(os.getenv("CLIP_GIVE_UP_SECONDS", "300"))
CLIP_TYPES = {"CRIMINAL_DETECTED", "WEAPON_DETECTED", "PERSON_TRACKED", "ASSOCIATE_CRIMINAL",
              "FALL_SUSPECTED", "FIGHT_SUSPECTED"}
DONE_EVENTS = ("CLIP", "CLIP_UNAVAILABLE")


def _naive(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def segments(db: Session, camera_id: str, start: datetime, end: datetime) -> list:
    """Finished recordings of the camera that overlap [start, end], oldest first."""
    from backend.models.recording import RecordingClip
    rows = (db.query(RecordingClip)
            .filter(RecordingClip.camera_id == camera_id, RecordingClip.started_at <= end,
                    RecordingClip.ended_at.isnot(None))
            .order_by(RecordingClip.started_at).all())
    return [r for r in rows if _naive(r.ended_at) >= start and str(r.file_path).lower().endswith((".mp4", ".avi"))]


def cut(paths_and_starts: List[tuple], start: datetime, end: datetime) -> Optional[bytes]:
    """Frames between start and end from (file, segment start) pairs → one H.264 (or mp4v) MP4."""
    import cv2
    writer, out, fps_out = None, None, None
    tmp = Path(tempfile.mkstemp(suffix=".mp4")[1])
    try:
        for path, seg_start in paths_and_starts:
            cap = cv2.VideoCapture(str(path))
            if not cap.isOpened():
                continue
            fps = cap.get(cv2.CAP_PROP_FPS) or 15.0
            offset_ms = max(0.0, (start - seg_start).total_seconds() * 1000)
            if offset_ms:
                cap.set(cv2.CAP_PROP_POS_MSEC, offset_ms)
            while True:
                ok, frame = cap.read()
                if not ok:
                    break
                at = seg_start + timedelta(milliseconds=cap.get(cv2.CAP_PROP_POS_MSEC))
                if at < start:
                    continue
                if at > end:
                    break
                if writer is None:
                    h, w = frame.shape[:2]
                    fps_out = fps
                    for fourcc in ("avc1", "mp4v"):          # H.264 plays in browsers; mp4v is the fallback
                        writer = cv2.VideoWriter(str(tmp), cv2.VideoWriter_fourcc(*fourcc), fps_out, (w, h))
                        if writer.isOpened():
                            break
                    out = (w, h)
                if (frame.shape[1], frame.shape[0]) != out:
                    frame = cv2.resize(frame, out)
                writer.write(frame)
            cap.release()
    finally:
        if writer is not None:
            writer.release()
    try:
        data = tmp.read_bytes() if writer is not None else None
    finally:
        tmp.unlink(missing_ok=True)
    return data or None


def _pending(db: Session, now: datetime) -> list:
    """(alert, incident) pairs whose clip is due: critical, after CLIP_AFTER (+ slack), not done."""
    since = now - timedelta(seconds=CLIP_GIVE_UP_SECONDS + 120)
    rows = (db.query(Alert, Incident).join(Incident, Incident.alert_id == Alert.id)
            .filter(Alert.alert_type.in_(CLIP_TYPES), Alert.timestamp >= since,
                    Alert.timestamp <= now - timedelta(seconds=CLIP_AFTER + 5))
            .order_by(Alert.id).limit(20).all())
    out = []
    for alert, inc in rows:
        done = (db.query(IncidentEvent.id)
                .filter(IncidentEvent.incident_id == inc.id, IncidentEvent.event_type.in_(DONE_EVENTS),
                        IncidentEvent.payload.like(f'%"alert_id": {alert.id}%')).first())
        if not done:
            out.append((alert, inc))
    return out


def file_clips(db: Session, now: Optional[datetime] = None) -> int:
    """One pass: cut and attach every due clip. Returns clips filed."""
    from backend.auth.guards import safe_media_path
    from backend.services.case_evidence import EvidenceError, create
    from backend.services.incident_service import add_event
    from paths import RECORDINGS_DIR, ROOT
    now = _naive(now or utcnow())
    filed = 0
    for alert, inc in _pending(db, now):
        at = _naive(alert.timestamp)
        start, end = at - timedelta(seconds=CLIP_BEFORE), at + timedelta(seconds=CLIP_AFTER)
        segs = segments(db, alert.camera_id or "", start, end)
        covered = bool(segs) and _naive(segs[-1].ended_at) >= end
        payload = {"alert_id": alert.id}
        if not covered and (now - at).total_seconds() < CLIP_GIVE_UP_SECONDS:
            continue                                     # the segment is still being written
        data = None
        if segs:
            files = []
            for s in segs:
                try:
                    p = safe_media_path(s.file_path, RECORDINGS_DIR, ROOT)
                except Exception:  # noqa: BLE001 - a path outside the recordings folder is skipped
                    continue
                if p.exists():
                    files.append((p, _naive(s.started_at)))
            data = cut(files, start, end) if files else None
        if not data:
            add_event(db, inc, "CLIP_UNAVAILABLE", f"No recording of {alert.camera_id} around this alert "
                      "(DVR off, or the camera was not recording)", "SYSTEM", camera_id=alert.camera_id, payload=payload)
            db.commit()
            continue
        try:
            item = create(db, incident_id=inc.id, data=data, content_type="video/mp4",
                          filename=f"{alert.camera_id}_{at:%Y%m%d-%H%M%S}_alert{alert.id}.mp4", user=None,
                          description=f"Video {int(CLIP_BEFORE)} s before to {int(CLIP_AFTER)} s after: {alert.message or alert.alert_type}"[:500],
                          source="system", camera_id=alert.camera_id, captured_at=at, kind="video")
        except EvidenceError as e:
            add_event(db, inc, "CLIP_UNAVAILABLE", f"Clip not filed: {e}", "SYSTEM", camera_id=alert.camera_id,
                      payload=payload)
            db.commit()
            continue
        add_event(db, inc, "CLIP", f"Video {item.ref} of the alert filed as evidence", "SYSTEM",
                  camera_id=alert.camera_id, payload={**payload, "ref": item.ref, "sha256": item.sha256})
        db.commit()
        from backend.services import face_grouping
        face_grouping.schedule(item.id)
        filed += 1
    return filed


def run_once() -> int:
    from backend.db.database import SessionLocal
    db = SessionLocal()
    try:
        return file_clips(db)
    except Exception as e:  # noqa: BLE001
        db.rollback()
        logger.warning(f"Alert clips failed: {e}")
        return 0
    finally:
        db.close()


async def alert_clip_loop() -> None:
    """Every CLIP_LOOP_SECONDS (default 20; 0 = off): file due clips (in a thread: video work)."""
    import asyncio
    every = float(os.getenv("CLIP_LOOP_SECONDS", "20"))
    if every <= 0:
        return
    while True:
        await asyncio.sleep(every)
        await asyncio.to_thread(run_once)
