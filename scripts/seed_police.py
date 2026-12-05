"""Seed a police station and officers for a camera's location, and assign them to that camera.

    python scripts/seed_police.py                    # the laptop camera (id "laptop")
    python scripts/seed_police.py --camera cam_0     # another camera
    python scripts/seed_police.py --count 3          # 3 officers instead of 2

What it makes (idempotent: re-running updates, never duplicates):
  * a thana-level jurisdiction `STN-<CAMERA>` — a ~1.3 km box centred on the camera — and the
    camera is placed in it (cameras.jurisdiction_id)
  * <count> police users `police_<camera>_<n>` with an officer profile at that station,
    positioned near the camera (GPS fix = now), officer #1 available, the rest on duty
  * camera_officers links: officer #1 primary, the others backup

So a CRIMINAL_DETECTED / WEAPON_DETECTED alert on that camera auto-assigns its incident to these
officers and pages them (SMS webhook, when ALERTS_ENABLED=true and SMS_WEBHOOK is set).
Passwords are random and printed once for new users; set SEED_OFFICER_PASSWORD to choose one."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

from backend.db.database import SessionLocal, init_db  # noqa: E402
from backend.models.camera import Camera  # noqa: E402
from backend.models.camera_officer import CameraOfficer  # noqa: E402
from backend.models.jurisdiction import Jurisdiction, OfficerJurisdiction, OfficerProfile  # noqa: E402
from backend.models.user import User  # noqa: E402
from clock import utcnow  # noqa: E402

HALF = 0.006          # degrees: the station box is about 1.3 km across
NAMES = [("Rahim Uddin", "SI"), ("Nasrin Akter", "ASI"), ("Tanvir Hossain", "Constable"),
         ("Farhana Islam", "Constable"), ("Kamal Ahmed", "Inspector")]
# Officers stand a little apart from the camera (and each other) so the map shows them all.
OFFSETS = [(0.0012, 0.0010), (-0.0010, 0.0014), (0.0015, -0.0012), (-0.0014, -0.0009), (0.0004, 0.0018)]


def _camera_from_yaml(camera_id: str):
    """The camera row may not exist yet if the backend never ran: take it from cameras.yaml."""
    import yaml
    path = Path(os.getenv("AEGIS_CAMERAS_YAML") or Path(__file__).resolve().parents[1] / "config" / "cameras.yaml")
    if path.exists():
        for c in (yaml.safe_load(path.read_text()) or {}).get("cameras", []) or []:
            if str(c.get("id")) == camera_id:
                return c
    return None


def seed(camera_id: str, count: int) -> None:
    init_db()
    db = SessionLocal()
    try:
        cam = db.query(Camera).filter(Camera.camera_id == camera_id).first()
        if cam is None:
            spec = _camera_from_yaml(camera_id)
            if not spec:
                sys.exit(f"Camera '{camera_id}' is neither in the database nor in config/cameras.yaml")
            cam = Camera(camera_id=camera_id, name=spec.get("name") or camera_id, location=spec.get("location"),
                         lat=spec.get("lat"), lng=spec.get("lng"), active=True)
            db.add(cam)
            db.flush()
        if cam.lat is None or cam.lng is None:
            sys.exit(f"Camera '{camera_id}' has no GPS location: set lat/lng first (Map page or cameras.yaml)")
        lat, lng = cam.lat, cam.lng

        tag = re.sub(r"[^A-Za-z0-9]+", "_", camera_id).strip("_").lower() or "cam"
        code = f"STN-{tag.upper()}"[:40]
        station = db.query(Jurisdiction).filter(Jurisdiction.code == code).first()
        if station is None:
            station = Jurisdiction(code=code)
            db.add(station)
        parent = db.query(Jurisdiction).filter(Jurisdiction.code == "DIST-DMP").first()
        station.name_en = f"{cam.name} Police Station"[:100]
        station.level = "thana"
        station.parent_id = parent.id if parent else None
        station.geojson = json.dumps({"type": "Polygon", "coordinates": [[
            [lng - HALF, lat - HALF], [lng + HALF, lat - HALF], [lng + HALF, lat + HALF],
            [lng - HALF, lat + HALF], [lng - HALF, lat - HALF]]]})
        db.flush()
        cam.jurisdiction_id = station.id

        from backend.auth.auth import hash_password
        password = os.getenv("SEED_OFFICER_PASSWORD") or secrets.token_urlsafe(12)
        made, now = [], utcnow()
        for k in range(count):
            username = f"police_{tag}_{k + 1}"[:50]
            u = db.query(User).filter(User.username == username).first()
            if u is None:
                u = User(username=username, email=f"{username}@police.example.invalid",
                         hashed_password=hash_password(password), role="police", is_active=True,
                         phone=f"+8801700{zlib.crc32(username.encode()) % 1000000:06d}")  # demo number
                db.add(u)
                db.flush()
                made.append(username)
            u.role, u.is_active = "police", True
            name, rank = NAMES[k % len(NAMES)]
            dy, dx = OFFSETS[k % len(OFFSETS)]
            prof = db.get(OfficerProfile, u.id)
            if prof is None:
                prof = OfficerProfile(user_id=u.id)
                db.add(prof)
            prof.full_name, prof.rank = name, rank
            prof.badge_no = f"{code}-{k + 1:02d}"[:30]
            prof.station_id = station.id
            prof.duty_status = "available" if k == 0 else "on_duty"
            prof.last_lat, prof.last_lng, prof.last_seen_at = lat + dy, lng + dx, now
            if not db.query(OfficerJurisdiction).filter_by(user_id=u.id, jurisdiction_id=station.id).first():
                db.add(OfficerJurisdiction(user_id=u.id, jurisdiction_id=station.id))
            link = db.query(CameraOfficer).filter_by(camera_id=camera_id, user_id=u.id).first()
            if link is None:
                db.add(CameraOfficer(camera_id=camera_id, user_id=u.id, priority=k))
            else:
                link.priority = k
        db.commit()
        print(f"Station: {station.name_en} ({code}) around {lat:.5f}, {lng:.5f}")
        print(f"Camera '{camera_id}' → {count} officer(s): "
              + ", ".join(f"police_{tag}_{k + 1}{' (primary)' if k == 0 else ''}" for k in range(count)))
        if made:
            print(f"New officer password: {password}  (change it, or set SEED_OFFICER_PASSWORD)")
    finally:
        db.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--camera", default="laptop", help="camera id (default: laptop)")
    ap.add_argument("--count", type=int, default=2, help="officers to create (1-5, default 2)")
    a = ap.parse_args()
    seed(a.camera, max(1, min(5, a.count)))
