"""On-site pipeline alerts → cross-camera paths on the map.

A watchlisted person matched on camera A and picked up by appearance on camera B is ONE track (one
line on the map) and ONE incident; an armed person likewise; a weapon nobody holds is no subject.
Also: meeting-time thresholds (ordered, served to the pipeline) and associate alerts."""
import os
import uuid

from fastapi.testclient import TestClient

from backend.auth.auth import create_access_token, hash_password
from backend.db.database import SessionLocal, init_db
from backend.main import app
from backend.models.alert import Alert
from backend.models.camera import Camera
from backend.models.incident import Incident, IncidentEvent
from backend.models.known_person import KnownPerson
from backend.models.tracking import CrossCameraTrack
from backend.models.user import User
from backend.services.tracking import subject_from_alert
from tests.watch_helpers import approved

client = TestClient(app)
R = uuid.uuid4().hex[:6]
A, B, C = f"pp_a_{R}", f"pp_b_{R}", f"pp_c_{R}"
PID = f"PP-{R}"
KEY = {"X-Internal-Key": os.environ["INTERNAL_API_KEY"]}


def _setup():
    init_db()
    db = SessionLocal()
    if not db.query(Camera).filter(Camera.camera_id == A).first():
        db.add_all([Camera(camera_id=A, name="Gate", lat=23.800, lng=90.400, active=True),
                    Camera(camera_id=B, name="Lobby", lat=23.801, lng=90.401, active=True),
                    Camera(camera_id=C, name="Parking", lat=23.802, lng=90.402, active=True)])
        db.add(KnownPerson(person_id=PID, name="Rakib Hasan", category="criminal", criminal_status="wanted", **approved()))
        db.add(User(username=f"pp_admin_{R}", email=f"pp_{R}@t.local", hashed_password=hash_password("x" * 12),
                    role="admin", is_active=True))
        db.commit()
    uid = db.query(User).filter(User.username == f"pp_admin_{R}").first().id
    db.close()
    return {"Authorization": f"Bearer {create_access_token({'user_id': uid, 'role': 'admin'})}"}


def dispatch(**body):
    r = client.post("/api/v1/alerts/dispatch", headers=KEY, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def paths(hdr):
    r = client.get("/api/v1/map/paths?hours=1", headers=hdr)
    assert r.status_code == 200, r.text
    return r.json()


def test_subject_keys():
    assert subject_from_alert("CRIMINAL_DETECTED", "cam", 3, "P1", None) == \
        {"kind": "person", "ref": "P1", "label": "P1", "method": "face"}
    assert subject_from_alert("WEAPON_DETECTED", "cam", 4, None, None)["ref"] == "armed:cam:4"
    assert subject_from_alert("WEAPON_DETECTED", "cam", -1, None, None) is None        # nobody holds it
    assert subject_from_alert("SUSPICIOUS_BEHAVIOR", "cam", 4, None, None) is None
    assert subject_from_alert("PERSON_TRACKED", "cam", 9, None, None, "name:P1")["ref"] == "P1"
    long_key = "armed:" + "x" * 50 + ":3"
    assert len(subject_from_alert("PERSON_TRACKED", "c", 1, None, None, long_key)["ref"]) == 40
    v = subject_from_alert("SUSPICIOUS_VEHICLE", "cam", None, None, "Dhaka Metro Ga 12-3456")
    assert v["kind"] == "vehicle" and v["ref"] == "DHAKA-METRO-GA-12-3456"


def test_watchlist_match_then_appearance_on_another_camera_is_one_path_and_one_incident(monkeypatch):
    monkeypatch.setenv("ALERT_DEDUPE_SECONDS", "120")      # other modules set 0 process-wide
    hdr = _setup()
    first = dispatch(alert_type="CRIMINAL_DETECTED", severity="critical", camera_id=A, camera_location="Gate",
                     track_id=3, person_name=PID, target_key=f"name:{PID}", confidence=0.8)
    assert first["status"] == "dispatched" and first["incident_id"]
    second = dispatch(alert_type="PERSON_TRACKED", severity="critical", camera_id=B, camera_location="Lobby",
                      track_id=11, person_name=PID, target_key=f"name:{PID}", target_label=PID)
    assert second["status"] == "dispatched"

    db = SessionLocal()
    track = db.query(CrossCameraTrack).filter(CrossCameraTrack.target_ref == PID).one()
    assert [h.camera_id for h in track.hops] == [A, B] and track.incident_id == first["incident_id"]
    assert track.label == "Rakib Hasan"
    # The sighting on B joined the incident opened on A (no second incident), with a HANDOFF entry.
    assert db.query(Incident).filter(Incident.alert_id == second["alert_id"]).count() == 0
    kinds = {e.event_type for e in db.query(IncidentEvent).filter(IncidentEvent.incident_id == first["incident_id"])}
    assert "HANDOFF" in kinds
    db.close()

    (p,) = [p for p in paths(hdr) if p["target_ref"] == PID]
    assert p["label"] == "Rakib Hasan" and p["status"] == "active" and p["cameras"] == 2
    assert [s["camera_id"] for s in p["trail"]] == [A, B]
    assert p["trail"][0]["lat"] == 23.800 and p["trail"][1]["method"] == "appearance"

    # Still in view on B: the alert is deduplicated, the path keeps one stop there.
    again = dispatch(alert_type="PERSON_TRACKED", severity="critical", camera_id=B, track_id=11, person_name=PID,
                     target_key=f"name:{PID}")
    assert again["status"] == "deduplicated"
    (p,) = [p for p in paths(hdr) if p["target_ref"] == PID]
    assert len(p["trail"]) == 2


def test_armed_person_followed_to_another_camera():
    hdr = _setup()
    dispatch(alert_type="WEAPON_DETECTED", severity="critical", camera_id=A, track_id=5,
             target_key=f"armed:{A}:5", target_label="Armed person (churi)", weapon_class="churi")
    dispatch(alert_type="PERSON_TRACKED", severity="critical", camera_id=C, track_id=2,
             target_key=f"armed:{A}:5", target_label="Armed person (churi)")
    (p,) = [p for p in paths(hdr) if p["target_ref"] == f"armed:{A}:5"]
    assert p["label"] == "Armed criminal" and [s["camera_id"] for s in p["trail"]] == [A, C]   # weapon never named, old labels too
    db = SessionLocal()
    a = db.query(Alert).filter(Alert.camera_id == A, Alert.alert_type == "WEAPON_DETECTED").first()
    assert '"weapon_class": "churi"' in a.details
    db.close()
    # A weapon on nobody: an alert, but nobody to follow.
    before = len(paths(hdr))
    dispatch(alert_type="WEAPON_DETECTED", severity="critical", camera_id=B, track_id=-1)
    assert len(paths(hdr)) == before


def test_associates_are_held_for_review_and_each_one_alerts():
    _setup()
    one = dispatch(alert_type="ASSOCIATE_CRIMINAL", severity="critical", camera_id=C, track_id=21,
                   target_key=f"assoc:{C}:21", target_label="Associate of Rakib Hasan", message="CRIMINAL ASSOCIATE")
    two = dispatch(alert_type="ASSOCIATE_CRIMINAL", severity="critical", camera_id=C, track_id=22,
                   target_key=f"assoc:{C}:22", target_label="Associate of Rakib Hasan", message="CRIMINAL ASSOCIATE")
    assert one["status"] == two["status"] == "dispatched"       # two people, two alerts
    db = SessionLocal()
    assert db.get(Alert, one["alert_id"]).review_status == "pending"
    db.close()
    low = dispatch(alert_type="ASSOCIATE_SUSPICIOUS", severity="high", camera_id=C, track_id=23, message="SUSPICIOUS CONTACT")
    db = SessionLocal()
    assert db.get(Alert, low["alert_id"]).review_status == "not_required"
    db.close()


def test_meeting_times_are_admin_settings_kept_in_order():
    hdr = _setup()
    put = lambda k, v: client.put(f"/api/v1/config/threshold.{k}", headers=hdr, json={"value": str(v)})  # noqa: E731
    assert put("associate_suspicious_seconds", 400).status_code == 400        # above the criminal time (300)
    assert put("associate_criminal_seconds", 600).status_code == 200
    assert put("associate_suspicious_seconds", 400).status_code == 200
    assert put("associate_suspicious_seconds", 10).status_code == 400         # under the minimum
    rt = client.get("/api/v1/config/runtime", headers=KEY).json()
    assert rt["associate_suspicious_seconds"] == 400 and rt["associate_criminal_seconds"] == 600
    specs = client.get("/api/v1/config/thresholds/specs", headers=hdr).json()
    assert specs["associate_criminal_seconds"]["default"] == 300
    # back to the defaults for any later test
    assert put("associate_suspicious_seconds", 120).status_code == 200
    assert put("associate_criminal_seconds", 300).status_code == 200


def test_a_false_weapon_alert_becomes_training_negatives(monkeypatch):
    """Rejected as a false detection: its stills land in the review queue as weapon negatives.
    Rejected for another reason (a drill): nothing is kept."""
    monkeypatch.setenv("ALERT_DEDUPE_SECONDS", "0")      # two weapon alerts on one camera, on purpose
    from backend.models.capture import AlertCapture
    from backend.models.ml import ReviewQueueItem
    from backend.utils.at_rest import seal
    hdr = _setup()

    def weapon_alert_with_stills(track):
        res = dispatch(alert_type="WEAPON_DETECTED", severity="critical", camera_id=B, track_id=track,
                       target_key=f"armed:{B}:{track}", weapon_class="ramda")
        db = SessionLocal()
        for k in range(4):
            blob, enc = seal(b"\xff\xd8 still %d" % k)
            db.add(AlertCapture(alert_id=res["alert_id"], alert_type="WEAPON_DETECTED", camera_id=B, track_id=track,
                                image_data=blob, encrypted=enc, width=10, height=10, confidence=0.7))
        db.commit()
        db.close()
        return res["alert_id"]

    false_one, drill = weapon_alert_with_stills(31), weapon_alert_with_stills(32)
    for aid, note in ((false_one, "false_detection: a black umbrella"), (drill, "test: monthly drill")):
        r = client.put(f"/api/v1/alerts/{aid}/acknowledge", headers=hdr,
                       json={"acknowledged": False, "dismissed": True, "note": note})
        assert r.status_code == 200, r.text
    db = SessionLocal()
    got = db.query(ReviewQueueItem).filter(ReviewQueueItem.alert_id.in_([false_one, drill])).all()
    db.close()
    assert len(got) == 3 and {g.alert_id for g in got} == {false_one}          # 3 stills max, drill kept nothing
    assert {(g.kind, g.reason, g.predicted) for g in got} == {("weapon", "false_weapon", "ramda")}
    queue = client.get("/api/v1/ml/review?status=open", headers=hdr)
    if queue.status_code == 200:                                                 # admins see the queue
        assert any(q["kind"] == "weapon" for q in queue.json())
