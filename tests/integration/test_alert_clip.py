"""Critical alert → 10 s before / after cut from the DVR recording → incident video evidence."""

import os
from datetime import timedelta

import cv2
import numpy as np

os.environ.setdefault("SECRET_KEY", "test-secret-key-for-ci-only-32chars")

from backend.db.database import SessionLocal, init_db  # noqa: E402
from backend.models.alert import Alert  # noqa: E402
from backend.models.case_evidence import EvidenceItem  # noqa: E402
from backend.models.incident import Incident, IncidentEvent  # noqa: E402
from backend.models.recording import RecordingClip  # noqa: E402
from backend.services import alert_clip, face_grouping  # noqa: E402
from clock import utcnow  # noqa: E402


def _video(path, seconds=40, fps=5):
    w = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (64, 48))
    for i in range(seconds * fps):
        w.write(np.full((48, 64, 3), i % 255, np.uint8))
    w.release()


def _alert(db, cam, at, kind="WEAPON_DETECTED"):
    a = Alert(alert_type=kind, severity="critical", camera_id=cam, timestamp=at, message="WEAPON DETECTED")
    db.add(a)
    db.commit()
    inc = Incident(ticket_id=f"T-CLIP-{a.id}", title="Weapon", alert_id=a.id, camera_id=cam)
    db.add(inc)
    db.commit()
    return a, inc


def test_clip_of_a_critical_alert_is_cut_from_the_recording_and_filed(tmp_path, monkeypatch):
    import paths
    monkeypatch.setattr(paths, "RECORDINGS_DIR", tmp_path)
    monkeypatch.setattr(face_grouping, "schedule", lambda *a, **k: None)
    init_db()
    db = SessionLocal()
    now = utcnow().replace(tzinfo=None)
    seg_start = now - timedelta(seconds=60)
    _video(tmp_path / "seg.mp4")
    db.add(RecordingClip(camera_id="clip_cam", started_at=seg_start, ended_at=seg_start + timedelta(seconds=40),
                         trigger="continuous", file_path=str(tmp_path / "seg.mp4")))
    a, inc = _alert(db, "clip_cam", seg_start + timedelta(seconds=15))
    assert alert_clip.file_clips(db, now=now) == 1
    item = db.query(EvidenceItem).filter(EvidenceItem.incident_id == inc.id).one()
    assert (item.kind, item.source, item.camera_id) == ("video", "system", "clip_cam")
    assert item.size > 0
    assert db.query(IncidentEvent).filter(IncidentEvent.incident_id == inc.id, IncidentEvent.event_type == "CLIP").count() == 1
    assert alert_clip.file_clips(db, now=now) == 0              # done once
    db.close()


def test_waits_for_the_segment_then_gives_up_with_a_note(tmp_path, monkeypatch):
    import paths
    monkeypatch.setattr(paths, "RECORDINGS_DIR", tmp_path)
    init_db()
    db = SessionLocal()
    now = utcnow().replace(tzinfo=None)
    a, inc = _alert(db, "clip_cam_none", now - timedelta(seconds=30))
    alert_clip.file_clips(db, now=now)                           # segment may still be recording: wait
    assert db.query(IncidentEvent).filter(IncidentEvent.incident_id == inc.id).count() == 0
    alert_clip.file_clips(db, now=now + timedelta(seconds=alert_clip.CLIP_GIVE_UP_SECONDS))
    ev = db.query(IncidentEvent).filter(IncidentEvent.incident_id == inc.id).one()
    assert ev.event_type == "CLIP_UNAVAILABLE"
    db.close()


def test_cut_keeps_only_the_window(tmp_path):
    from datetime import datetime
    _video(tmp_path / "a.mp4", seconds=40, fps=5)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    data = alert_clip.cut([(tmp_path / "a.mp4", t0)], t0 + timedelta(seconds=5), t0 + timedelta(seconds=25))
    (tmp_path / "out.mp4").write_bytes(data)
    cap = cv2.VideoCapture(str(tmp_path / "out.mp4"))
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cap.release()
    assert 95 <= n <= 105                                        # 20 s at 5 fps
