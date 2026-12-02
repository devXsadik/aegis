#!/usr/bin/env python3
"""Feature tour: fill the dashboard with a small, realistic day so every feature can be seen.

    python scripts/seed_feature_tour.py            # add the tour (idempotent: re-running replaces it)
    python scripts/seed_feature_tour.py --reset    # remove everything the tour added

No API server or cameras needed: it writes through the same code the live system uses
(alert dispatch → incident, audit, cross-camera track; watchlist governance), so what you see is
what production would show. Everything it creates is named `tour_*` / `TOUR-*`.

What to look at afterwards (sign in as tour_operator, password printed at the end):

  Map → Paths            1. Watchlist subject "Rakib Hasan": matched by face at the Main gate, then
                            picked up by appearance at the Lobby and the Corridor, matched again at
                            the Car park — one red line with direction arrows and stop times
                         2. "Associate of Rakib Hasan": stood next to him in the Corridor for 2 min
                            (suspicious) then 5 min (criminal associate), followed to the East exit
                         3. "Armed person (churi)": blade raised at the Market, picked up at the Bus stand
                         4. Watchlisted car ঢাকা মেট্রো-ঘ ১৫-৭৭৩১ along the Road cameras, plus a
                            "possible" read one digit off
  Command map            the same subjects as live targets with their trail
  Alerts / Incidents     one incident per subject (sightings on other cameras join it), associate
                         alerts held for review, every other alert type (fire, fall, tamper, …)
  Settings → Live thresholds   "Meeting a watchlisted person" times (2 min / 5 min by default)
  Vehicle search         plate reads, including full Bangla plates

Outside channels are switched off for this process (no webhooks, SMS or push), whatever .env says.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import random
import secrets
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv()


def quiet_outside_channels(env=os.environ) -> None:
    """Never page anyone with demo data, whatever .env says (dispatch reads these at call time)."""
    env["ALERTS_ENABLED"] = "false"
    env["WEB_PUSH_ENABLED"] = "false"
    env["ALERT_DEDUPE_SECONDS"] = "0"        # the tour sends many alerts on purpose

PREFIX = "tour_"
# Dhaka, around Motijheel / Dilkusha: a small site plus a road corridor.
CAMERAS = [
    # id, name, lat, lng, heading, road
    ("tour_gate", "Main gate", 23.73290, 90.41750, 0, "Dilkusha Road"),
    ("tour_lobby", "Lobby", 23.73345, 90.41780, 20, None),
    ("tour_corridor", "Corridor, 2nd floor", 23.73390, 90.41820, 45, None),
    ("tour_parking", "Car park", 23.73445, 90.41890, 60, None),
    ("tour_exit_east", "East exit", 23.73380, 90.41960, 90, "Inner Circular Road"),
    ("tour_market", "Market entrance", 23.72930, 90.41620, 300, "Motijheel C/A"),
    ("tour_busstand", "Bus stand", 23.72860, 90.41380, 270, "Motijheel C/A"),
    ("tour_road_a", "Road cam A (Shapla Chattar)", 23.72660, 90.42010, 0, "Inner Circular Road"),
    ("tour_road_b", "Road cam B (Arambagh)", 23.73140, 90.42230, 0, "Inner Circular Road"),
    ("tour_road_c", "Road cam C (Kamalapur)", 23.73590, 90.42520, 30, "Inner Circular Road"),
]
PERSON = ("TOUR-P-001", "Rakib Hasan", "wanted", "Armed robbery (tour data)")
SUSPECT = ("TOUR-P-002", "Shila Akter", "suspect", "Fraud (tour data)")
CAR = ("TOUR-V-001", "ঢাকা মেট্রো-ঘ ১৫-৭৭৩১", "car", "white", "toyota_premio")


# ——— helpers ———

def _dispatch(**kw) -> dict:
    from backend.services.alert_dispatcher import dispatch_alert
    from backend.services.tracking import subject_from_alert
    target = subject_from_alert(kw["alert_type"], kw.get("camera_id"), kw.get("track_id"), kw.get("person_name"),
                                kw.get("plate_number"), kw.pop("target_key", None), kw.pop("target_label", None))
    extra = kw.pop("extra", None)
    return asyncio.run(dispatch_alert(track_target=target, extra=extra, **kw))


def _backdate(db, result: dict, minutes_ago: float) -> None:
    """Move what one dispatch created to `minutes_ago`: the alert, its event, its incident, its
    sighting on the subject's track. The tour then reads like a morning, not like one second."""
    from backend.models.alert import Alert
    from backend.models.event import Event
    from backend.models.incident import Incident, IncidentEvent
    from backend.models.tracking import CrossCameraTrack, TrackHop
    from clock import utcnow
    when = utcnow() - timedelta(minutes=minutes_ago)
    aid = result.get("alert_id")
    if not aid:
        return
    a = db.get(Alert, aid)
    if a is not None:
        a.timestamp = when
    for e in db.query(Event).filter(Event.alert_id == aid):
        e.timestamp = when
    inc = db.query(Incident).filter(Incident.alert_id == aid).first()
    if inc is not None:
        inc.created_at = when
        for ev in db.query(IncidentEvent).filter(IncidentEvent.incident_id == inc.id):
            ev.created_at = when
    for hop in db.query(TrackHop).filter(TrackHop.alert_id == aid):
        hop.seen_at = when
        t = db.get(CrossCameraTrack, hop.track_id)
        last = max(h.seen_at.replace(tzinfo=None) for h in t.hops)
        t.last_seen = last
        t.last_camera = max(t.hops, key=lambda h: h.seen_at.replace(tzinfo=None)).camera_id
    db.commit()


def _cam(cid: str):
    return next(c for c in CAMERAS if c[0] == cid)


def step(db, minutes_ago: float, **kw) -> dict:
    cid = kw["camera_id"]
    c = _cam(cid)
    kw.setdefault("camera_location", c[1])
    kw.setdefault("camera_name", c[1])
    res = _dispatch(**kw)
    _backdate(db, res, minutes_ago)
    return res


# ——— reset ———

def reset(db) -> int:
    from backend.models.alert import Alert
    from backend.models.audit_log import AuditLog  # noqa: F401  (append-only: tour audit entries stay)
    from backend.models.bolo import Bolo, BoloCamera
    from backend.models.camera import Camera
    from backend.models.event import Event
    from backend.models.incident import Incident, IncidentAssignment, IncidentEvent
    from backend.models.known_person import KnownPerson
    from backend.models.tracking import CameraEdge, CrossCameraTrack, TrackHop
    from backend.models.user import User
    from backend.models.vehicle import VehicleDetection
    from backend.models.watchlist import WatchlistVehicle
    cams = [c[0] for c in CAMERAS]
    n = 0
    alert_ids = [a.id for a in db.query(Alert.id).filter(Alert.camera_id.in_(cams))]
    inc_ids = [i.id for i in db.query(Incident.id).filter(Incident.camera_id.in_(cams))]
    track_ids = [t.id for t in db.query(CrossCameraTrack.id).join(TrackHop).filter(TrackHop.camera_id.in_(cams))]
    bolo_ids = [b.id for b in db.query(Bolo.id).filter(Bolo.cross_track_id.in_(track_ids or [-1]))]
    n += db.query(BoloCamera).filter(BoloCamera.bolo_id.in_(bolo_ids or [-1])).delete(synchronize_session=False)
    n += db.query(Bolo).filter(Bolo.id.in_(bolo_ids or [-1])).delete(synchronize_session=False)
    n += db.query(TrackHop).filter(TrackHop.track_id.in_(track_ids or [-1])).delete(synchronize_session=False)
    n += db.query(CrossCameraTrack).filter(CrossCameraTrack.id.in_(track_ids or [-1])).delete(synchronize_session=False)
    n += db.query(IncidentEvent).filter(IncidentEvent.incident_id.in_(inc_ids or [-1])).delete(synchronize_session=False)
    n += db.query(IncidentAssignment).filter(IncidentAssignment.incident_id.in_(inc_ids or [-1])).delete(synchronize_session=False)
    n += db.query(Incident).filter(Incident.id.in_(inc_ids or [-1])).delete(synchronize_session=False)
    n += db.query(Event).filter(Event.camera_id.in_(cams)).delete(synchronize_session=False)
    try:
        from backend.models.capture import AlertCapture
        n += db.query(AlertCapture).filter(AlertCapture.alert_id.in_(alert_ids or [-1])).delete(synchronize_session=False)
    except Exception:  # noqa: BLE001
        pass
    n += db.query(Alert).filter(Alert.id.in_(alert_ids or [-1])).delete(synchronize_session=False)
    n += db.query(VehicleDetection).filter(VehicleDetection.camera_location.like("Road cam%")
                                           | VehicleDetection.camera_location.in_(cams)).delete(synchronize_session=False)
    n += db.query(CameraEdge).filter(CameraEdge.from_camera.in_(cams) | CameraEdge.to_camera.in_(cams)).delete(synchronize_session=False)
    n += db.query(Camera).filter(Camera.camera_id.in_(cams)).delete(synchronize_session=False)
    n += db.query(KnownPerson).filter(KnownPerson.person_id.in_([PERSON[0], SUSPECT[0]])).delete(synchronize_session=False)
    n += db.query(WatchlistVehicle).filter(WatchlistVehicle.ref == CAR[0]).delete(synchronize_session=False)
    n += db.query(User).filter(User.username.in_(["tour_operator", "tour_supervisor"])).delete(synchronize_session=False)
    db.commit()
    return n


# ——— seed ———

def seed_base(db, password: str) -> dict:
    from backend.auth.auth import hash_password
    from backend.models.camera import Camera
    from backend.models.known_person import KnownPerson
    from backend.models.user import User
    from backend.models.watchlist import WatchlistVehicle
    from backend.services import tracking
    from clock import utcnow
    from core.analysis.bd_plate import canonical

    for cid, name, lat, lng, heading, road in CAMERAS:
        cam = db.query(Camera).filter(Camera.camera_id == cid).first() or Camera(camera_id=cid)
        cam.name, cam.location, cam.lat, cam.lng = name, name, lat, lng
        cam.heading, cam.fov, cam.range_m, cam.road_name, cam.active = heading, 70, 45, road, True
        db.add(cam)
    users = {}
    for uname, role in (("tour_operator", "operator"), ("tour_supervisor", "supervisor")):
        u = db.query(User).filter(User.username == uname).first()
        if not u:
            u = User(username=uname, email=f"{uname}@example.invalid", role=role, is_active=True,
                     hashed_password=hash_password(password))
            db.add(u)
            db.flush()
        users[role] = u
    db.flush()
    # Road links between tour cameras only (suggest_edges would also tie them to real cameras nearby).
    from backend.models.tracking import CameraEdge
    from backend.services import geo
    for a in CAMERAS:
        near = sorted(((geo.haversine_m(a[2], a[3], b[2], b[3]), b) for b in CAMERAS if b[0] != a[0]), key=lambda x: x[0])
        for d, b in near[:3]:
            if d > 1500 or db.query(CameraEdge).filter(
                    ((CameraEdge.from_camera == a[0]) & (CameraEdge.to_camera == b[0]))
                    | ((CameraEdge.from_camera == b[0]) & (CameraEdge.to_camera == a[0]))).first():
                continue
            db.add(CameraEdge(from_camera=a[0], to_camera=b[0], distance_m=round(d, 1),
                              travel_s=round(d * 1.3 / tracking.URBAN_SPEED_MS, 1),
                              bearing_deg=round(geo.bearing_deg(a[2], a[3], b[2], b[3]), 1),
                              bidirectional=True, auto_suggested=False))
            db.flush()

    now = utcnow()
    legal = dict(case_no="TOUR-FIR 7/2026", issuing_authority="Tour data (not a real case)",
                 legal_basis="Demonstration data created by scripts/seed_feature_tour.py",
                 starts_at=now - timedelta(days=1), expires_at=now + timedelta(days=30), wl_status="active",
                 requested_by=users["operator"].id, approved_by=users["supervisor"].id, approved_at=now)
    for pid, name, status, offence in (PERSON, SUSPECT):
        if not db.query(KnownPerson).filter(KnownPerson.person_id == pid).first():
            db.add(KnownPerson(person_id=pid, name=name, category="criminal", criminal_status=status,
                               risk_level="high", offence=offence, **legal))
    if not db.query(WatchlistVehicle).filter(WatchlistVehicle.ref == CAR[0]).first():
        db.add(WatchlistVehicle(ref=CAR[0], plate_raw=CAR[1], plate_canonical=canonical(CAR[1]), vehicle_type=CAR[2],
                                color_primary=CAR[3], make_model=CAR[4], risk_level="high",
                                offence="Getaway car (tour data)", **legal))
    db.commit()
    return users


def seed_story(db) -> dict:
    pid, name = PERSON[0], PERSON[1]
    out = {}

    # 1. Watchlist subject across four cameras: face → appearance → appearance → face.
    out["subject"] = step(db, 24, alert_type="CRIMINAL_DETECTED", severity="critical", camera_id="tour_gate",
                          track_id=3, person_name=pid, confidence=0.82, target_key=f"name:{pid}",
                          message=f"WATCHLIST MATCH (unverified): {pid} at Main gate")
    step(db, 21, alert_type="PERSON_TRACKED", severity="critical", camera_id="tour_lobby", track_id=8, person_name=pid,
         target_key=f"name:{pid}", target_label=pid,
         message=f"TRACKING (appearance match, unverified): {name}, first seen at Main gate — now at Lobby")
    step(db, 18, alert_type="PERSON_TRACKED", severity="critical", camera_id="tour_corridor", track_id=4, person_name=pid,
         target_key=f"name:{pid}", target_label=pid,
         message=f"TRACKING (appearance match, unverified): {name}, first seen at Main gate — now at Corridor, 2nd floor")

    # 2. Someone meets him in the corridor: 2 min → suspicious, 5 min → criminal associate, followed.
    step(db, 16, alert_type="ASSOCIATE_SUSPICIOUS", severity="high", camera_id="tour_corridor", track_id=5,
         message=f"SUSPICIOUS CONTACT: person with {name} for 2m 04s (facing each other 71% of the time) at Corridor, 2nd floor")
    out["associate"] = step(db, 13, alert_type="ASSOCIATE_CRIMINAL", severity="critical", camera_id="tour_corridor",
                            track_id=5, target_key="assoc:tour_corridor:5", target_label=f"Associate of {name}",
                            message=f"CRIMINAL ASSOCIATE (unverified): person with {name} for 5m 02s "
                                    "(facing each other 68% of the time) at Corridor, 2nd floor")
    step(db, 9, alert_type="PERSON_TRACKED", severity="critical", camera_id="tour_exit_east", track_id=12,
         target_key="assoc:tour_corridor:5", target_label=f"Associate of {name}",
         message=f"TRACKING (appearance match, unverified): Associate of {name}, first seen at Corridor, 2nd floor — now at East exit")

    step(db, 6, alert_type="CRIMINAL_DETECTED", severity="critical", camera_id="tour_parking", track_id=2,
         person_name=pid, confidence=0.77, target_key=f"name:{pid}",
         message=f"WATCHLIST MATCH (unverified): {pid} at Car park")

    # 3. An armed person: blade raised at the market, picked up at the bus stand.
    out["armed"] = step(db, 11, alert_type="WEAPON_DETECTED", severity="critical", camera_id="tour_market", track_id=7,
                        confidence=0.71, target_key="armed:tour_market:7", target_label="Armed person (churi)",
                        extra={"weapon_class": "churi"},
                        message="WEAPON DETECTED: blade (churi) (in hand) — RAISED (threatening posture) at Market entrance")
    step(db, 7, alert_type="PERSON_TRACKED", severity="critical", camera_id="tour_busstand", track_id=3,
         target_key="armed:tour_market:7", target_label="Armed person (churi)",
         message="TRACKING (appearance match, unverified): Armed person (churi), first seen at Market entrance — now at Bus stand")

    # 4. The watchlisted car along the road, then a read one digit off.
    for mins, cam in ((32, "tour_road_a"), (27, "tour_road_b"), (21, "tour_road_c")):
        res = step(db, mins, alert_type="SUSPICIOUS_VEHICLE", severity="high", camera_id=cam, plate_number=CAR[1],
                   confidence=0.88, message=f"Watchlisted plate {CAR[1]} (car) at {_cam(cam)[1]}")
        out.setdefault("car", res)
    step(db, 3, alert_type="SUSPICIOUS_VEHICLE", severity="high", camera_id="tour_road_b",
         plate_number="ঢাকা মেট্রো-ঘ ১৫-৭৭৩৭", confidence=0.61,
         message=f"Possible watchlisted plate: read ঢাকা মেট্রো-ঘ ১৫-৭৭৩৭, listed {CAR[1]} — one character differs "
                 "(OCR slip or another vehicle; check the snapshot) (car) at Road cam B (Arambagh)")
    return out


def seed_background(db) -> int:
    """The rest of a day: every other alert type somewhere, and ordinary plate reads."""
    from backend.models.vehicle import VehicleDetection
    rnd = random.Random(7)
    other = [
        ("FIRE_SMOKE_DETECTED", "critical", "tour_parking", "SMOKE DETECTED (confirmed over several frames)"),
        ("FALL_SUSPECTED", "high", "tour_lobby", "Possible fall — person down, please check on camera"),
        ("INTRUSION", "high", "tour_parking", "Restricted zone entered: Generator room"),
        ("CAMERA_TAMPER", "high", "tour_exit_east", "Camera covered (picture dark for 5 s)"),
        ("ABANDONED_OBJECT", "high", "tour_busstand", "Unattended suitcase for 2 min"),
        ("CROWD_SURGE", "high", "tour_market", "People in zone doubled within a minute (11 → 24)"),
        ("SUSPICIOUS_BEHAVIOR", "high", "tour_gate", "Suspicious: loitering at Main gate"),
        ("WRONG_WAY", "high", "tour_road_b", "Vehicle against the one-way direction"),
        ("OCCUPANCY_LIMIT", "medium", "tour_lobby", "Lobby over its limit of 30 people"),
    ]
    n = 0
    for i, (atype, sev, cam, msg) in enumerate(other * 2):
        step(db, 40 + i * 70 + rnd.randint(0, 30), alert_type=atype, severity=sev, camera_id=cam, message=msg,
             track_id=rnd.randint(1, 40))
        n += 1
    plates = ["ঢাকা মেট্রো-গ ২৭-৪৫১৮", "ঢাকা মেট্রো-খ ১১-২২৩৩", "ঢাকা মেট্রো-চ ৫১-৯০০১", "চট্টগ্রাম মেট্রো-গ ১২-০০৪২",
              "ঢাকা-হ ৩২-৭৭০০", "ঢাকা মেট্রো-ঠ ১৪-০০৪২", CAR[1]]
    from clock import utcnow
    for k in range(40):
        cam = rnd.choice(["tour_road_a", "tour_road_b", "tour_road_c"])
        db.add(VehicleDetection(camera_location=cam, track_id=k + 1, vehicle_type=rnd.choice(["car", "microbus", "cng", "bus"]),
                                license_plate=rnd.choice(plates), plate_confidence=f"{rnd.uniform(0.6, 0.97):.3f}",
                                is_suspicious=False, timestamp=utcnow() - timedelta(minutes=rnd.randint(1, 600))))
    db.commit()
    return n


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--reset", action="store_true", help="remove everything the tour added, then stop")
    args = ap.parse_args()
    quiet_outside_channels()

    from backend.db.database import SessionLocal, init_db
    init_db()
    db = SessionLocal()
    try:
        removed = reset(db)
        if args.reset:
            print(f"Feature tour removed ({removed} rows).")
            return
        password = os.getenv("TOUR_PASSWORD") or secrets.token_urlsafe(10)
        seed_base(db, password)
        story = seed_story(db)
        n = seed_background(db)
        from backend.models.tracking import CrossCameraTrack
        paths = db.query(CrossCameraTrack).filter(CrossCameraTrack.label.isnot(None)).count()
        print(f"Feature tour added: {len(CAMERAS)} cameras, 2 watchlisted people, 1 watchlisted car, "
              f"{paths} subject path(s), {n} other alerts, 40 plate reads.")
        print(f"  incident for {PERSON[1]}: #{story['subject'].get('incident_id')}  "
              f"(sightings on the other cameras joined it)")
        print("Sign in as tour_operator or tour_supervisor, password: "
              + ("(from TOUR_PASSWORD)" if os.getenv("TOUR_PASSWORD") else f"{password}   <- shown once"))
        print("Then open Map → Paths, Command map, Alerts, Incidents, Settings → Live thresholds.")
        print("Remove it all with: python scripts/seed_feature_tour.py --reset")
    finally:
        db.close()


if __name__ == "__main__":
    main()
