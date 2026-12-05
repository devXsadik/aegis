"""Capture basket API: the pipeline uploads a still for a live red alert, operators read it back."""

import os

import cv2
import numpy as np
from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "sqlite:///./test_captures.db")
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-ci-only-32chars")
os.environ.setdefault("ENCRYPTION_KEY", "test-encryption-key-32-chars!!")
os.environ.setdefault("ENVIRONMENT", "development")

from backend.main import app  # noqa: E402
from backend.api import capture_routes  # noqa: E402
from backend.db.database import SessionLocal, init_db  # noqa: E402
from backend.models.alert import Alert  # noqa: E402
from backend.models.user import User  # noqa: E402

client = TestClient(app)
KEY = {"X-Internal-Key": os.environ["INTERNAL_API_KEY"]}


def _jpeg():
    ok, buf = cv2.imencode(".jpg", np.full((400, 160, 3), 90, np.uint8))
    assert ok
    return buf.tobytes()


def _token():
    from backend.auth.auth import hash_password, issue_token

    db = SessionLocal()
    user = db.query(User).filter(User.username == "capop").first()
    if not user:
        user = User(username="capop", email="cap@t.local", hashed_password=hash_password("pass1234"),
                    role="operator", is_active=True)
        db.add(user)
        db.commit()
    token = issue_token(user)       # logins are rate limited across the test run
    db.close()
    return token


def _ingest(camera_id, **extra):
    data = {"camera_id": camera_id, "alert_type": "WEAPON_DETECTED", "track_id": "7",
            "camera_location": "Gate", "camera_lat": "23.8103", "camera_lng": "90.4125",
            "bbox": "0.1000,0.2000,0.3000,0.5000", **extra}
    return client.post("/api/v1/captures/ingest", data=data, headers=KEY,
                       files={"file": ("capture.jpg", _jpeg(), "image/jpeg")})


def test_capture_is_stored_for_a_live_red_alert_and_served_back():
    init_db()
    db = SessionLocal()
    alert = Alert(alert_type="WEAPON_DETECTED", severity="critical", camera_id="cap_cam_1", track_id=7)
    db.add(alert)
    db.commit()
    alert_id = alert.id
    db.close()

    r = _ingest("cap_cam_1")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "stored"
    assert r.json()["alert_id"] == alert_id

    token = _token()
    items = client.get(f"/api/v1/captures/?alert_id={alert_id}", headers={"Authorization": f"Bearer {token}"}).json()
    assert len(items) == 1
    item = items[0]
    assert item["camera_id"] == "cap_cam_1"
    assert item["bbox"] == [0.1, 0.2, 0.3, 0.5]
    assert item["maps_url"].endswith("23.8103,90.4125")
    assert (item["width"], item["height"]) == (160, 400)
    assert len(item["content_sha256"]) == 64

    client.cookies.clear()
    img = client.get(f"/api/v1/captures/{item['id']}/image", headers={"Authorization": f"Bearer {token}"})
    assert img.status_code == 200
    assert img.content[:2] == b"\xff\xd8"
    assert client.get(f"/api/v1/captures/{item['id']}/image").status_code == 401


def test_no_capture_without_a_red_alert(monkeypatch):
    init_db()
    monkeypatch.setattr(capture_routes.time, "sleep", lambda s: None)
    r = _ingest("cap_cam_without_alert")
    assert r.status_code == 200
    assert r.json()["status"] == "no_alert"


def test_ingest_needs_the_internal_key_and_a_real_image():
    init_db()
    r = client.post("/api/v1/captures/ingest", data={"camera_id": "c", "alert_type": "WEAPON_DETECTED"},
                    files={"file": ("capture.jpg", _jpeg(), "image/jpeg")})
    assert r.status_code == 401
    r = client.post("/api/v1/captures/ingest", data={"camera_id": "c", "alert_type": "WEAPON_DETECTED"},
                    headers=KEY, files={"file": ("capture.jpg", b"not an image", "image/jpeg")})
    assert r.status_code == 400
    assert client.get("/api/v1/captures/").status_code == 401


def test_suspicious_people_only_go_in_the_basket_when_chosen():
    init_db()
    db = SessionLocal()
    alert = Alert(alert_type="SUSPICIOUS_BEHAVIOR", severity="high", camera_id="cap_cam_sus", track_id=7)
    db.add(alert)
    db.commit()
    alert_id = alert.id
    db.close()
    auth = {"Authorization": f"Bearer {_token()}"}

    assert client.put("/api/v1/captures/scope", json={"scope": "red"}, headers=auth).status_code == 200
    assert client.get("/api/v1/captures/scope", headers=auth).json() == {"scope": "red"}
    assert client.get("/api/v1/config/runtime", headers=KEY).json()["capture_scope"] == "red"
    assert _ingest("cap_cam_sus", alert_type="SUSPICIOUS_BEHAVIOR").json()["status"] == "off"

    assert client.put("/api/v1/captures/scope", json={"scope": "suspicious"}, headers=auth).status_code == 200
    assert client.get("/api/v1/config/runtime", headers=KEY).json()["capture_scope"] == "suspicious"
    r = _ingest("cap_cam_sus", alert_type="SUSPICIOUS_BEHAVIOR")
    assert r.json()["status"] == "stored" and r.json()["alert_id"] == alert_id
    assert any(c["alert_id"] == alert_id for c in client.get("/api/v1/captures/", headers=auth).json())

    # Back to criminals only: suspicious stills drop out of the basket.
    client.put("/api/v1/captures/scope", json={"scope": "red"}, headers=auth)
    assert not any(c["alert_id"] == alert_id for c in client.get("/api/v1/captures/", headers=auth).json())
    assert client.put("/api/v1/captures/scope", json={"scope": "everyone"}, headers=auth).status_code == 400


# ——— criminal stills → case evidence → person folders ———

def _jpeg_n(n):
    ok, buf = cv2.imencode(".jpg", np.full((400, 160, 3), 40 + n, np.uint8))
    return buf.tobytes()


def _alert_with_incident(camera_id, alert_type="WEAPON_DETECTED", person_name=None):
    from backend.models.incident import Incident
    init_db()
    db = SessionLocal()
    alert = Alert(alert_type=alert_type, severity="critical", camera_id=camera_id, track_id=7, person_name=person_name)
    db.add(alert)
    db.commit()
    inc = Incident(ticket_id=f"T-{camera_id}"[:20], title="Armed person", alert_id=alert.id, camera_id=camera_id)
    db.add(inc)
    db.commit()
    ids = alert.id, inc.id
    db.close()
    return ids


def test_criminal_capture_is_filed_as_incident_evidence(monkeypatch):
    from backend.models.case_evidence import EvidenceItem
    from backend.models.incident import IncidentEvent
    from backend.services import criminal_evidence
    grouped = []
    monkeypatch.setattr(criminal_evidence, "group", lambda item_id, t: grouped.append((item_id, t)))
    alert_id, inc_id = _alert_with_incident("ev_cam_1")
    for n in range(criminal_evidence.PER_ALERT + 1):          # one more than are filed
        r = client.post("/api/v1/captures/ingest", headers=KEY,
                        data={"camera_id": "ev_cam_1", "alert_type": "WEAPON_DETECTED", "track_id": "7"},
                        files={"file": ("c.jpg", _jpeg_n(n), "image/jpeg")})
        assert r.json()["status"] == "stored", r.text
    db = SessionLocal()
    items = db.query(EvidenceItem).filter(EvidenceItem.incident_id == inc_id).all()
    assert len(items) == criminal_evidence.PER_ALERT
    assert all(i.source == "system" and i.kind == "snapshot" and i.camera_id == "ev_cam_1" for i in items)
    assert [t for _, t in grouped] == ["WEAPON_DETECTED"] * criminal_evidence.PER_ALERT
    assert db.query(IncidentEvent).filter(IncidentEvent.incident_id == inc_id,
                                          IncidentEvent.event_type == "EVIDENCE").count() == criminal_evidence.PER_ALERT
    db.close()


def test_capture_without_incident_or_of_suspicious_type_is_not_filed(monkeypatch):
    from backend.models.case_evidence import EvidenceItem
    from backend.services import criminal_evidence
    monkeypatch.setattr(criminal_evidence, "group", lambda *a: None)
    init_db()
    db = SessionLocal()
    before = db.query(EvidenceItem).count()
    db.add(Alert(alert_type="WEAPON_DETECTED", severity="critical", camera_id="ev_cam_2", track_id=7))
    db.commit()
    db.close()
    assert _ingest("ev_cam_2").json()["status"] == "stored"       # basket keeps it; no incident: not filed
    db = SessionLocal()
    assert db.query(EvidenceItem).count() == before
    db.close()


def test_folder_opened_by_an_armed_capture_is_named_for_it():
    from backend.models.case_evidence import EvidenceFace, EvidenceItem, PersonGroup
    from backend.services.criminal_evidence import label_folders
    init_db()
    db = SessionLocal()
    _, inc_id = _alert_with_incident("ev_cam_3")
    item = EvidenceItem(ref="EV-LBL00001", incident_id=inc_id, kind="snapshot", content_type="image/jpeg", size=1,
                        sha256="0" * 64, storage_path="x", source="system")
    new, named = PersonGroup(code="UNKNOWN-LBL001", status="unknown"), PersonGroup(code="UNKNOWN-LBL002", status="named", name="Rahim")
    db.add_all([item, new, named])
    db.flush()
    face = dict(crop=b"x", embedding=b"x", embedding_model="t")
    db.add_all([EvidenceFace(item_id=item.id, group_id=new.id, **face), EvidenceFace(item_id=item.id, group_id=named.id, **face)])
    db.flush()
    label_folders(db, item.id, "WEAPON_DETECTED")
    assert (new.name, new.status) == ("Armed criminal", "armed")
    assert (named.name, named.status) == ("Rahim", "named")            # existing folders keep their name
    db.rollback()
    db.close()


def test_find_alert_subjects_by_clothing_across_cameras():
    import json as _json
    from backend.models.audit_log import AuditLog
    from backend.models.capture import AlertCapture
    init_db()
    db = SessionLocal()
    a = Alert(alert_type="PERSON_TRACKED", severity="critical", camera_id="cl_cam", track_id=1)
    db.add(a)
    db.commit()
    red = {"upper_colour": {"name": "red", "hex": "#c22"}, "lower_colour": {"name": "blue", "hex": "#22c"}}
    for attrs, cam in ((red, "cl_cam"), (red, "cl_cam"), ({"upper_colour": "green"}, "cl_cam2")):
        db.add(AlertCapture(alert_id=a.id, alert_type="PERSON_TRACKED", camera_id=cam, image_data=b"j",
                            content_sha256="0" * 64, width=10, height=10, attributes=_json.dumps(attrs),
                            camera_lat=23.8, camera_lng=90.4))
    db.commit()
    db.close()
    hdr = {"Authorization": f"Bearer {_token()}"}
    r = client.get("/api/v1/captures/by-clothing?upper=red&lower=blue", headers=hdr).json()
    assert [x["camera_id"] for x in r["results"]] == ["cl_cam"]            # one per alert and camera
    assert client.get("/api/v1/captures/by-clothing?upper=green", headers=hdr).json()["results"][0]["camera_id"] == "cl_cam2"
    assert client.get("/api/v1/captures/by-clothing", headers=hdr).status_code == 400
    assert client.get("/api/v1/captures/by-clothing?upper=plaid", headers=hdr).status_code == 422
    db = SessionLocal()
    assert db.query(AuditLog).filter(AuditLog.action == "CLOTHING_SEARCH").count() >= 2
    db.close()
