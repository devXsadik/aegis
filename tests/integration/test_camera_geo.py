"""Camera position from IP geolocation: which IP is looked up, and that it never overrides a
position set by hand or this computer's own (browser) location. No real lookups: requests is faked."""
import types
import uuid

from fastapi.testclient import TestClient

from backend.db.database import SessionLocal, init_db
from backend.main import app
from backend.models.camera import Camera
from backend.models.user import User
from backend.services import camera_geo

client = TestClient(app)
RUN = uuid.uuid4().hex[:6]


def _admin():
    from backend.auth.auth import hash_password, issue_token
    init_db()
    db = SessionLocal()
    name = f"geo_admin_{RUN}"
    u = db.query(User).filter(User.username == name).first()
    if not u:
        u = User(username=name, email=f"{name}@t.local", hashed_password=hash_password("pass12345678"), role="admin", is_active=True)
        db.add(u)
        db.commit()
    tok = issue_token(u)
    db.close()
    return {"Authorization": f"Bearer {tok}"}


def _fake_ipwho(monkeypatch, calls):
    """ipwho.is stand-in: the site's own IP → Mirpur, any other IP → Chattogram."""
    def get(url, params=None, timeout=None):
        calls.append(url)
        ip = url.rsplit("/", 1)[-1]
        body = ({"success": True, "ip": "103.1.1.1", "latitude": 23.8223, "longitude": 90.3654, "city": "Mirpur", "country": "Bangladesh"}
                if not ip else
                {"success": True, "ip": ip, "latitude": 22.3569, "longitude": 91.7832, "city": "Chattogram", "country": "Bangladesh"})
        return types.SimpleNamespace(json=lambda: body)
    monkeypatch.setenv("GEOIP_PROVIDER", "ipwho")
    monkeypatch.setattr(camera_geo.requests, "get", get)
    camera_geo._cache.clear()


def test_host_of_and_public_check():
    assert camera_geo.host_of("device:46435DF4-8948") is None
    assert camera_geo.host_of("0") is None
    assert camera_geo.host_of("data/demo/clips/a.mp4") is None
    assert camera_geo.host_of("rtsp://u:p@192.168.0.100:554/h264") == "192.168.0.100"
    assert camera_geo.host_of("8.8.8.8:554") == "8.8.8.8"
    assert not camera_geo.is_public("192.168.0.100") and not camera_geo.is_public("10.1.2.3")
    assert camera_geo.is_public("8.8.8.8")


def test_lan_and_webcam_use_site_ip_public_camera_uses_its_own(monkeypatch):
    calls = []
    _fake_ipwho(monkeypatch, calls)
    lan = camera_geo.locate_source("rtsp://admin:x@192.168.1.64:554/Streaming/Channels/101")
    assert lan["geo_source"] == "site_ip" and lan["private"] and (lan["lat"], lan["lng"]) == (23.8223, 90.3654)
    cam = camera_geo.locate_source("rtsp://8.8.4.4:554/live")
    assert cam["geo_source"] == "camera_ip" and cam["lat"] == 22.3569
    assert calls == ["https://ipwho.is/", "https://ipwho.is/8.8.4.4"]
    camera_geo.locate_source("device:abc")                 # the site lookup is cached
    assert len(calls) == 2


def test_off_and_failures_give_no_guess(monkeypatch):
    monkeypatch.setenv("GEOIP_PROVIDER", "off")
    camera_geo._cache.clear()
    assert "error" in camera_geo.locate_source("device:abc")

    def boom(*a, **k):
        raise OSError("offline")
    monkeypatch.setenv("GEOIP_PROVIDER", "ipwho")
    monkeypatch.setattr(camera_geo.requests, "get", boom)
    res = camera_geo.locate_source("device:abc")
    assert "error" in res and "lat" not in res


def test_new_camera_is_located_by_ip_but_a_typed_position_wins(monkeypatch):
    calls = []
    _fake_ipwho(monkeypatch, calls)
    h = _admin()
    r = client.post("/api/v1/cameras/", headers=h, json={"camera_id": f"geo_web_{RUN}", "name": "Webcam", "rtsp_url": "device:ABC"})
    assert r.status_code == 200, r.text
    cam = r.json()
    assert (cam["lat"], cam["lng"], cam["geo_source"]) == (23.8223, 90.3654, "site_ip") and cam["is_local_device"]
    assert cam["geo_accuracy_m"] >= 1000                  # honest: city-level

    typed = client.post("/api/v1/cameras/", headers=h, json={"camera_id": f"geo_typed_{RUN}", "name": "Typed",
                                                             "lat": 23.75, "lng": 90.39, "rtsp_url": "rtsp://8.8.4.4/x"}).json()
    assert (typed["lat"], typed["geo_source"]) == (23.75, "manual")

    # this computer's own location from the browser
    r = client.post(f"/api/v1/cameras/geo_web_{RUN}/locate", headers=h, json={"lat": 23.78123456, "lng": 90.40123456, "accuracy_m": 35})
    assert r.status_code == 200, r.text
    assert (r.json()["lat"], r.json()["geo_source"], r.json()["geo_accuracy_m"]) == (23.781235, "device", 35)

    # IP detection on request; then dragging it on the map marks it manual
    assert client.post(f"/api/v1/cameras/geo_typed_{RUN}/locate", headers=h).json()["geo_source"] == "camera_ip"
    moved = client.put(f"/api/v1/cameras/geo_typed_{RUN}", headers=h,
                       json={"camera_id": f"geo_typed_{RUN}", "name": "Typed", "lat": 23.7, "lng": 90.4}).json()
    assert moved["geo_source"] == "manual" and moved["geo_accuracy_m"] is None

    monkeypatch.setenv("GEOIP_PROVIDER", "off")
    camera_geo._cache.clear()
    assert client.post(f"/api/v1/cameras/geo_typed_{RUN}/locate", headers=h).status_code == 502
    db = SessionLocal()
    assert db.query(Camera).filter(Camera.camera_id == f"geo_typed_{RUN}").first().lat == 23.7   # unchanged
    db.close()
