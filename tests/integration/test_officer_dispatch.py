"""A criminal alert on a camera is auto-assigned to that camera's police officer and SMSed to them."""
import asyncio
import os
import sys
import types
from clock import utcnow

os.environ.setdefault("DATABASE_URL", "sqlite:///./test_review.db")   # conftest sets a temp DB first
sys.modules.setdefault("face_recognition", types.ModuleType("face_recognition"))

from unittest.mock import AsyncMock, patch  # noqa: E402

from backend.db.database import Base, SessionLocal, engine, init_db  # noqa: E402
from backend.models.alert import Alert  # noqa: E402,F401
from backend.models.camera import Camera  # noqa: E402
from backend.models.camera_officer import CameraOfficer  # noqa: E402
from backend.models.incident import Incident  # noqa: E402
from backend.models.known_person import KnownPerson
from tests.watch_helpers import approved  # noqa: E402
from backend.models.user import User  # noqa: E402
from backend.services import alert_dispatcher as ad  # noqa: E402
from backend.services import officer_dispatch as od  # noqa: E402
from backend.utils import http_retry  # noqa: E402


def test_alert_routes_to_assigned_officer(monkeypatch):
    monkeypatch.setenv("ALERTS_ENABLED", "true")
    monkeypatch.setenv("SMS_WEBHOOK", "http://sms.test/send")
    init_db()
    db = SessionLocal()
    db.add_all([
        User(username="off1", email="o1@t", hashed_password="x", role="police", phone="+8801700000001"),
        User(username="off2", email="o2@t", hashed_password="x", role="police"),
        Camera(camera_id="gate_a", name="Gate A", lat=23.8, lng=90.4),
        Camera(camera_id="gate_b", name="Gate B", lat=23.9, lng=90.5),
        KnownPerson(person_id="X", name="Test Crook", category="criminal", criminal_status="wanted", **approved()),
    ])
    db.commit()
    o1 = db.query(User).filter(User.username == "off1").first()
    db.add(CameraOfficer(camera_id="gate_a", user_id=o1.id, priority=0))
    db.commit()
    db.close()

    loop = asyncio.get_event_loop_policy().new_event_loop()
    posted = []

    class FakeClient:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json=None, timeout=None):
            posted.append((url, json))
            return types.SimpleNamespace(status_code=200)

    with patch.object(ad, "broadcast_live_event", new=AsyncMock(side_effect=lambda **kw: dict(kw.get("extra") or {}))), \
         patch.object(ad.manager, "broadcast", new=AsyncMock()), \
         patch.object(od.httpx, "AsyncClient", FakeClient):
        monkeypatch.setenv("ALERT_DEDUPE_SECONDS", "0")
        res = loop.run_until_complete(ad.dispatch_alert(
            alert_type="CRIMINAL_DETECTED", severity="critical", person_name="X",
            camera_id="gate_a", camera_location="Gate A"))
        assert [o["name"] for o in res["payload"]["assigned_officers"]] == ["off1"]
        assert len(posted) == 1 and posted[0][1]["to"] == "+8801700000001"
        assert "Test Crook" not in posted[0][1]["message"] or "unverified" in posted[0][1]["message"]
        assert "23.80000,90.40000" in posted[0][1]["message"]            # camera coordinates

        db = SessionLocal()
        inc = db.query(Incident).filter(Incident.alert_id == res["alert_id"]).first()
        assert inc.assigned_name == "off1"
        db.close()

        # a camera with no officer: alert still raised, nobody paged
        posted.clear()
        res2 = loop.run_until_complete(ad.dispatch_alert(
            alert_type="CRIMINAL_DETECTED", severity="critical", person_name="X", camera_id="gate_b"))
        assert res2["payload"]["assigned_officers"] == [] and posted == []
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def test_retry_helper_retries_then_succeeds_and_reports_failure():
    calls = []

    class Flaky:
        async def post(self, url, json=None, timeout=None):
            calls.append(1)
            return types.SimpleNamespace(status_code=503 if len(calls) < 3 else 200)

    loop = asyncio.get_event_loop_policy().new_event_loop()
    assert loop.run_until_complete(http_retry.post_with_retry(Flaky(), "http://x", {}, backoff=0)) is True
    assert len(calls) == 3

    class Dead:
        async def post(self, url, json=None, timeout=None):
            return types.SimpleNamespace(status_code=500)

    assert loop.run_until_complete(http_retry.post_with_retry(Dead(), "http://x", {}, backoff=0)) is False


def test_dedupe_then_escalation_pages_backup_once(monkeypatch):
    from datetime import timedelta

    from backend.services import escalation
    monkeypatch.setenv("ALERTS_ENABLED", "true")
    monkeypatch.setenv("SMS_WEBHOOK", "http://sms.test/send")
    monkeypatch.setenv("ALERT_DEDUPE_SECONDS", "120")
    init_db()
    db = SessionLocal()
    db.add_all([
        User(username="p1", email="p1@t", hashed_password="x", role="police", phone="+8801700000011"),
        User(username="p2", email="p2@t", hashed_password="x", role="police", phone="+8801700000012"),
        Camera(camera_id="cam_e", name="Cam E", lat=1.0, lng=2.0),
        KnownPerson(person_id="Z", name="Z Crook", category="criminal", criminal_status="wanted", **approved()),
    ])
    db.commit()
    for prio, name in enumerate(["p1", "p2"]):
        db.add(CameraOfficer(camera_id="cam_e", priority=prio, user_id=db.query(User).filter(User.username == name).first().id))
    db.commit()
    db.close()

    posted = []

    class FakeClient:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json=None, timeout=None):
            posted.append(json)
            return types.SimpleNamespace(status_code=200)

    loop = asyncio.get_event_loop_policy().new_event_loop()
    with patch.object(ad, "broadcast_live_event", new=AsyncMock(side_effect=lambda **kw: dict(kw.get("extra") or {}))), \
         patch.object(ad.manager, "broadcast", new=AsyncMock()), \
         patch.object(escalation.manager, "broadcast", new=AsyncMock()), \
         patch.object(od.httpx, "AsyncClient", FakeClient):
        first = loop.run_until_complete(ad.dispatch_alert(
            alert_type="CRIMINAL_DETECTED", severity="critical", person_name="Z", camera_id="cam_e"))
        again = loop.run_until_complete(ad.dispatch_alert(
            alert_type="CRIMINAL_DETECTED", severity="critical", person_name="Z", camera_id="cam_e"))
        assert again["status"] == "deduplicated" and again["alert_id"] == first["alert_id"]
        assert len(posted) == 2                       # initial page went to both officers, none for the duplicate

        posted.clear()
        db = SessionLocal()
        assert loop.run_until_complete(escalation.escalate_unacknowledged(db, 120)) == 0          # too early
        later = utcnow() + timedelta(seconds=300)
        assert loop.run_until_complete(escalation.escalate_unacknowledged(db, 120, now=later)) == 1
        assert [p["officer"] for p in posted] == ["p2"] and "ESCALATION" in posted[0]["message"]
        assert db.get(Alert, first["alert_id"]).escalated_at is not None
        assert loop.run_until_complete(escalation.escalate_unacknowledged(db, 120, now=later)) == 0  # only once
        db.close()
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def test_unassigned_camera_pages_nearest_on_duty_officer_of_its_area(monkeypatch):
    """No officer linked to the camera: the alert goes to an available / on-duty police officer
    of the area the camera lies in; off-duty officers and other areas are skipped."""
    import json as _json

    from backend.models.jurisdiction import Jurisdiction, OfficerJurisdiction, OfficerProfile
    monkeypatch.setenv("ALERT_DEDUPE_SECONDS", "0")
    init_db()
    db = SessionLocal()
    box = lambda la, ln: _json.dumps({"type": "Polygon", "coordinates": [[  # noqa: E731
        [ln - .01, la - .01], [ln + .01, la - .01], [ln + .01, la + .01], [ln - .01, la + .01], [ln - .01, la - .01]]]})
    here = Jurisdiction(code="T-HERE", name_en="Here", level="thana", geojson=box(23.8, 90.4))
    there = Jurisdiction(code="T-THERE", name_en="There", level="thana", geojson=box(24.5, 91.0))
    db.add_all([here, there, Camera(camera_id="cam_area", name="Cam Area", lat=23.8, lng=90.4)])
    db.flush()
    for name, area, duty in [("sleepy", here, "off_duty"), ("ready", here, "available"), ("faraway", there, "available")]:
        u = User(username=name, email=f"{name}@t", hashed_password="x", role="police")
        db.add(u)
        db.flush()
        db.add_all([OfficerProfile(user_id=u.id, station_id=area.id, duty_status=duty),
                    OfficerJurisdiction(user_id=u.id, jurisdiction_id=area.id)])
    db.commit()
    officers, how = od.officers_for_alert(db, "cam_area")
    assert [u.username for u in officers] == ["ready"] and how == "area"
    db.close()

    loop = asyncio.get_event_loop_policy().new_event_loop()
    with patch.object(ad, "broadcast_live_event", new=AsyncMock(side_effect=lambda **kw: dict(kw.get("extra") or {}))), \
         patch.object(ad.manager, "broadcast", new=AsyncMock()):
        res = loop.run_until_complete(ad.dispatch_alert(
            alert_type="WEAPON_DETECTED", severity="critical", camera_id="cam_area"))
    assert [o["name"] for o in res["payload"]["assigned_officers"]] == ["ready"]
    db = SessionLocal()
    inc = db.query(Incident).filter(Incident.alert_id == res["alert_id"]).first()
    assert inc is None or inc.assigned_name == "ready"
    db.close()
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def test_seed_police_links_officers_to_camera_and_map_shows_them(monkeypatch):
    import importlib.util
    from pathlib import Path

    from backend.api.map_routes import get_map_police
    monkeypatch.setenv("SEED_OFFICER_PASSWORD", "test-only-pass")
    init_db()
    db = SessionLocal()
    db.add(Camera(camera_id="laptop", name="Laptop Camera", lat=23.8103, lng=90.4125))
    db.commit()
    db.close()
    spec = importlib.util.spec_from_file_location("seed_police", Path(__file__).resolve().parents[2] / "scripts" / "seed_police.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.seed("laptop", 2)
    mod.seed("laptop", 2)                                  # idempotent

    db = SessionLocal()
    officers, how = od.officers_for_alert(db, "laptop")
    assert [u.username for u in officers] == ["police_laptop_1", "police_laptop_2"] and how == "camera"
    cam = db.query(Camera).filter(Camera.camera_id == "laptop").first()
    assert cam.jurisdiction_id is not None
    data = get_map_police(db=db, user=None)
    assert [s["name"] for s in data["stations"]] == ["Laptop Camera Police Station"]
    by_name = {o["username"]: o for o in data["officers"]}
    assert by_name["police_laptop_1"]["cameras"] == ["laptop"]
    assert by_name["police_laptop_1"]["location_source"] == "gps" and "phone" not in by_name["police_laptop_1"]
    db.close()
    Base.metadata.drop_all(bind=engine)
    engine.dispose()
