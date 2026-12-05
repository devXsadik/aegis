from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Optional, List
import os
from datetime import datetime
import logging
from backend.db.database import get_db
from backend.models.camera import Camera
from backend.models.user import User
from backend.auth.auth import operator_or_admin, admin_only, supervisor_or_admin
from backend.models.audit_log import AuditLog
from backend.services.audit import log_audit
from core.analysis.zones import validate_geometry
import json
from clock import utcnow

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/cameras", tags=["cameras"])

@router.get("/resolve-ip")
def resolve_ip(url: str = Query(..., description="IP or URL of the camera"), user: User = Depends(operator_or_admin)):
    """IP-geolocation guess for a camera source (see services/camera_geo): the camera's own public
    IP, or this site's public IP for a local-network camera / webcam. City-level only."""
    from backend.services import camera_geo
    res = camera_geo.locate_source(url)
    return {"ip": res.get("ip"), "location": res.get("location") or "", "lat": res.get("lat"), "lng": res.get("lng"),
            "geo_source": res.get("geo_source"), "geo_accuracy_m": res.get("geo_accuracy_m"),
            "private": res.get("private", False), **({"error": res["error"]} if "error" in res else {})}


def _apply_ip_location(camera: Camera) -> bool:
    """Fill in a camera's position from IP geolocation. False when no guess could be made."""
    from backend.services import camera_geo
    res = camera_geo.locate_source(camera.rtsp_url)
    if "error" in res:
        logger.info("No IP location for camera %s: %s", camera.camera_id, res["error"])
        return False
    camera.lat, camera.lng = round(res["lat"], 6), round(res["lng"], 6)
    camera.geo_source, camera.geo_accuracy_m = res["geo_source"], res["geo_accuracy_m"]
    camera.jurisdiction_id = None
    if not camera.address and res.get("location"):
        camera.address = res["location"][:200]
    return True


GEO_SOURCES = "^(manual|device|camera_ip|site_ip)$"


class CameraCreate(BaseModel):
    camera_id: str
    name: str
    location: Optional[str] = None
    lat: Optional[float] = Field(None, ge=-90, le=90)
    lng: Optional[float] = Field(None, ge=-180, le=180)
    rtsp_url: Optional[str] = None
    active: Optional[bool] = True
    heading: Optional[float] = Field(None, ge=0, lt=360)
    fov: Optional[float] = Field(None, gt=0, le=360)
    range_m: Optional[float] = None
    protocol: Optional[str] = Field(None, pattern="^(rtsp|onvif|vendor|webhook|device|file)$")
    vendor: Optional[str] = Field(None, max_length=30)
    address: Optional[str] = Field(None, max_length=200)
    road_name: Optional[str] = Field(None, max_length=120)
    capabilities: Optional[List[str]] = None
    ir_mode: Optional[bool] = None
    sample_fps: Optional[float] = Field(None, gt=0, le=60)
    jurisdiction_id: Optional[int] = None
    geo_source: Optional[str] = Field(None, pattern=GEO_SOURCES)        # default with lat/lng: manual
    geo_accuracy_m: Optional[float] = Field(None, ge=0, le=100_000)


class CameraResponse(BaseModel):
    id: int
    camera_id: str
    name: str
    location: Optional[str]
    lat: Optional[float]
    lng: Optional[float]
    active: bool
    heading: Optional[float] = None
    fov: Optional[float] = None
    range_m: Optional[float] = None
    protocol: Optional[str] = "rtsp"
    vendor: Optional[str] = None
    address: Optional[str] = None
    road_name: Optional[str] = None
    capabilities: List[str] = []
    ir_mode: bool = False
    status: Optional[str] = "unknown"
    last_heartbeat: Optional[datetime] = None
    sample_fps: Optional[float] = None
    priority: int = 0
    jurisdiction_id: Optional[int] = None
    has_credentials: bool = False
    has_ingest_token: bool = False
    geo_source: Optional[str] = None
    geo_accuracy_m: Optional[float] = None
    is_local_device: bool = False

    @field_validator("capabilities", mode="before")
    @classmethod
    def _caps(cls, v):
        if isinstance(v, str):
            try:
                return json.loads(v)
            except ValueError:
                return []
        return v or []

    @model_validator(mode="before")
    @classmethod
    def _flags(cls, v):
        if isinstance(v, Camera):
            d = {c.name: getattr(v, c.name) for c in Camera.__table__.columns}
            d["has_credentials"] = bool(v.credentials)
            d["has_ingest_token"] = bool(v.ingest_token_hash)
            d["is_local_device"] = v.is_local_device          # a webcam on this computer
            d.pop("credentials", None)
            return d
        return v

    class Config:
        from_attributes = True


@router.get("/", response_model=List[CameraResponse])
def list_cameras(db: Session = Depends(get_db), user: User = Depends(operator_or_admin)):
    # Auto-sync cameras from cameras.yaml into DB
    yaml_path = CAMERAS_YAML
    if yaml_path.exists():
        try:
            with open(yaml_path, "r") as f:
                ydata = yaml.safe_load(f) or {}
            existing = {c.camera_id: c for c in db.query(Camera).all()}
            existing_ids = set(existing)
            in_yaml = {c.get("id") for c in ydata.get("cameras") or []}
            for cam_id, row in existing.items():
                if cam_id not in in_yaml:
                    row.active = False      # the pipeline doesn't run it: never show it as live
            for cam in ydata.get("cameras") or []:
                cam_id = cam.get("id")
                if cam_id in existing:
                    # cameras.yaml is what the pipeline actually runs: mirror its enabled flag.
                    existing[cam_id].active = bool(cam.get("enabled", True))
                    continue
                if cam_id and cam_id not in existing_ids:
                    # Two dashboards loading at once may both insert it: let the second one lose quietly.
                    sp = db.begin_nested()
                    db.add(Camera(
                        camera_id=cam_id,
                        name=cam.get("name", cam_id),
                        location=cam.get("location", ""),
                        lat=cam.get("lat"),
                        lng=cam.get("lng"),
                        rtsp_url=cam.get("source", ""),
                        active=cam.get("enabled", True),
                    ))
                    try:
                        sp.commit()
                    except IntegrityError:
                        sp.rollback()
                    existing_ids.add(cam_id)
            db.commit()
        except Exception as e:
            logger.error(f"Failed to sync cameras from YAML: {e}")
            db.rollback()
    _maybe_locate_unplaced(db)
    return db.query(Camera).all()


import yaml
from sqlalchemy.exc import IntegrityError
from pathlib import Path


@router.get("/devices")
def list_devices(db: Session = Depends(get_db), user: User = Depends(operator_or_admin)):
    """Cameras connected to this machine, and the registered camera (if any) that uses each one.

    A newly connected camera shows up here unused: nothing runs on it until someone adds it.
    """
    from utils.media.devices import DEVICE_PREFIX, list_host_cameras

    devices = list_host_cameras()
    by_source = {}
    for cam in sorted(db.query(Camera).all(), key=lambda c: not c.active):    # a running camera wins a shared device
        by_source.setdefault(str(cam.rtsp_url if cam.rtsp_url is not None else "").strip(), cam)
    for d in devices:
        bound = by_source.get(d["source"])
        cam = bound or by_source.get(str(d["index"]))
        d["camera_id"] = cam.camera_id if cam else None
        d["camera_name"] = cam.name if cam else None
        d["active"] = bool(cam and cam.active)
        # False for a camera set up by index: that index moves when cameras are plugged in or out.
        d["bound"] = bool(bound)

    connected = {d["source"] for d in devices} | {str(d["index"]) for d in devices}
    unplugged = [
        cam.camera_id for source, cam in by_source.items()
        if devices and (source.isdigit() or source.startswith(DEVICE_PREFIX)) and source not in connected
    ]
    return {"devices": devices, "unplugged": unplugged}


def _forget_heartbeat(camera_id: str):
    """A camera that was just paused must not keep showing as streaming."""
    from backend.api.system_routes import forget_camera
    forget_camera(camera_id)


def _write_cameras_yaml(path: Path, data: dict):
    """Replace cameras.yaml in one step: the pipeline re-reads it every 2 s, and a half-written
    file reads as "no cameras", which stops every camera and restarts it on the next read."""
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=False))
    os.replace(tmp, path)


from paths import CAMERAS_YAML  # noqa: E402  (AEGIS_CAMERAS_YAML override for tests)


def sync_camera_to_yaml(cam: Camera, add_missing: bool = True):
    """Mirror a camera into cameras.yaml. add_missing=False only updates an entry that is already
    there (a position fix must not start running a camera the pipeline doesn't run, e.g. cam_0)."""
    yaml_path = CAMERAS_YAML
    if not yaml_path.exists():
        return
    try:
        with open(yaml_path, "r") as f:
            data = yaml.safe_load(f) or {"cameras": []}
            
        cameras = data.get("cameras", [])
        found = False
        for c in cameras:
            if c.get("id") == cam.camera_id:
                c["name"] = cam.name
                if cam.rtsp_url:                      # never blank a working source on a plain on/off toggle
                    c["source"] = cam.rtsp_url
                if cam.location is not None:
                    c["location"] = cam.location
                if cam.lat is not None:
                    c["lat"] = cam.lat
                if cam.lng is not None:
                    c["lng"] = cam.lng
                c["enabled"] = cam.active
                found = True
                break
                
        if not found and not add_missing:
            return
        if not found:
            # Paused cameras are listed too: a camera missing from the file can't be resumed
            cameras.append({
                "id": cam.camera_id,
                "name": cam.name,
                "source": cam.rtsp_url,
                "location": cam.location,
                "lat": cam.lat,
                "lng": cam.lng,
                "enabled": bool(cam.active),
                "fps_limit": 15,
                "priority": "high"
            })
            
        data["cameras"] = cameras
        _write_cameras_yaml(yaml_path, data)
    except Exception as e:
        logger.error(f"Failed to sync camera to yaml: {e}")


def remove_camera_from_yaml(camera_id: str):
    """Drop the entry outright. Leaving it disabled brought a deleted camera back: the camera
    list copies every cameras.yaml entry missing from the DB into the DB."""
    if not CAMERAS_YAML.exists():
        return
    data = yaml.safe_load(CAMERAS_YAML.read_text()) or {}
    data["cameras"] = [c for c in data.get("cameras") or [] if c.get("id") != camera_id]
    _write_cameras_yaml(CAMERAS_YAML, data)


POWER_ROLES = {"admin", "supervisor", "operator"}


class PowerBody(BaseModel):
    on: bool


def _power_map(data: dict) -> dict:
    return {c["id"]: bool(c.get("started", True)) for c in data.get("cameras") or [] if c.get("id")}


@router.get("/power")
def camera_power(user: User = Depends(operator_or_admin)):
    """Which cameras are switched on. A camera that is off stays closed in the pipeline."""
    if not CAMERAS_YAML.exists():
        return {}
    return _power_map(yaml.safe_load(CAMERAS_YAML.read_text()) or {})


@router.post("/{camera_id}/power")
def set_camera_power(camera_id: str, body: PowerBody, request: Request, db: Session = Depends(get_db),
                     user: User = Depends(operator_or_admin)):
    """Start or stop one camera. The pipeline re-reads cameras.yaml every 2 s and follows it."""
    if user.role not in POWER_ROLES:
        raise HTTPException(status_code=403, detail="Not allowed to start or stop cameras")
    data = (yaml.safe_load(CAMERAS_YAML.read_text()) or {}) if CAMERAS_YAML.exists() else {}
    cam = next((c for c in data.get("cameras") or [] if c.get("id") == camera_id), None)
    if cam is None:
        raise HTTPException(status_code=404, detail="Camera not found")
    if body.on and not cam.get("enabled", True):
        raise HTTPException(status_code=409, detail="This camera is paused. Resume it on the Cameras page first.")
    cam["started"] = body.on
    _write_cameras_yaml(CAMERAS_YAML, data)
    if not body.on:
        _forget_heartbeat(camera_id)
    log_audit(db, user, "CAMERA_START" if body.on else "CAMERA_STOP", "camera", camera_id, "", request)
    db.commit()
    return _power_map(data)


@router.post("/", response_model=CameraResponse)
def create_camera(cam: CameraCreate, request: Request, db: Session = Depends(get_db), admin: User = Depends(admin_only)):
    existing = db.query(Camera).filter(Camera.camera_id == cam.camera_id).first()
    if existing:
        raise HTTPException(status_code=400, detail="Camera ID already exists")
    data = cam.model_dump()
    if data.get("capabilities") is not None:
        data["capabilities"] = json.dumps(data["capabilities"])
    camera = Camera(**{k: v for k, v in data.items() if v is not None or k in ("lat", "lng")})
    if camera.lat is not None and camera.lng is not None:
        camera.geo_source = camera.geo_source or "manual"
    else:
        # No position given: guess it from the camera's IP (or this site's, for a webcam / LAN camera).
        _apply_ip_location(camera)
    _auto_jurisdiction(db, camera)
    db.add(camera)
    log_audit(db, admin, "CAMERA_CREATE", "camera", cam.camera_id, f"name={cam.name}", request)
    db.commit()
    db.refresh(camera)
    sync_camera_to_yaml(camera)
    return camera


@router.put("/{camera_id}", response_model=CameraResponse)
def update_camera(camera_id: str, cam: CameraCreate, request: Request, db: Session = Depends(get_db),
                  admin: User = Depends(admin_only)):
    camera = db.query(Camera).filter(Camera.camera_id == camera_id).first()
    if not camera:
        raise HTTPException(status_code=404, detail="Camera not found")
    changes = cam.model_dump(exclude_unset=True)
    if "capabilities" in changes:
        changes["capabilities"] = json.dumps(changes["capabilities"] or [])
    for key, val in changes.items():
        setattr(camera, key, val)
    if "lat" in changes or "lng" in changes:
        if "jurisdiction_id" not in changes:
            camera.jurisdiction_id = None
        if "geo_source" not in changes:          # typed in or dragged on the map
            camera.geo_source = "manual" if camera.lat is not None else None
            camera.geo_accuracy_m = None
    _auto_jurisdiction(db, camera)
    shown = {k: v for k, v in changes.items() if k != "rtsp_url"}    # URLs may embed credentials
    log_audit(db, admin, "CAMERA_UPDATE", "camera", camera_id, str(shown), request)
    db.commit()
    db.refresh(camera)
    sync_camera_to_yaml(camera)
    if not camera.active:
        _forget_heartbeat(camera_id)
    return camera


class LocateBody(BaseModel):
    """Optional: a position measured elsewhere (the dashboard's browser = this computer's location)."""
    lat: Optional[float] = Field(None, ge=-90, le=90)
    lng: Optional[float] = Field(None, ge=-180, le=180)
    accuracy_m: Optional[float] = Field(None, ge=0, le=100_000)


@router.post("/{camera_id}/locate", response_model=CameraResponse)
def locate_camera(camera_id: str, request: Request, body: Optional[LocateBody] = None,
                  db: Session = Depends(get_db), admin: User = Depends(admin_only)):
    """Detect a camera's position. With lat/lng in the body: this computer's own location, sent by
    the dashboard (only sensible for a webcam on the machine running the dashboard). Without: IP
    geolocation of the camera (or of this site for a webcam / LAN camera), city-level."""
    camera = db.query(Camera).filter(Camera.camera_id == camera_id).first()
    if not camera:
        raise HTTPException(status_code=404, detail="Camera not found")
    if body is not None and body.lat is not None and body.lng is not None:
        camera.lat, camera.lng = round(body.lat, 6), round(body.lng, 6)
        camera.geo_source, camera.geo_accuracy_m = "device", body.accuracy_m
        camera.jurisdiction_id = None
    elif not _apply_ip_location(camera):
        raise HTTPException(status_code=502, detail="Could not detect the location from the IP address "
                                                    "(offline, or GEOIP_PROVIDER=off). Place the camera on the map instead.")
    _auto_jurisdiction(db, camera)
    log_audit(db, admin, "CAMERA_LOCATE", "camera", camera_id,
              f"{camera.geo_source} {camera.lat:.5f},{camera.lng:.5f}", request)
    db.commit()
    db.refresh(camera)
    sync_camera_to_yaml(camera, add_missing=False)
    return camera


_placeholder_checked = False


def _config_placeholder() -> Optional[tuple]:
    """config.yaml camera_lat/lng: a stand-in position every camera without its own used to get."""
    try:
        cfg = yaml.safe_load((Path(__file__).resolve().parents[2] / "config" / "config.yaml").read_text()) or {}
        if cfg.get("camera_lat") is not None and cfg.get("camera_lng") is not None:
            return float(cfg["camera_lat"]), float(cfg["camera_lng"])
    except Exception:  # noqa: BLE001
        pass
    return None


def _locate_unplaced_in_background(camera_ids: List[str]) -> None:
    """Cameras with no position, or only the config stand-in and no record of where it came from:
    detect them once per process, off the request (a lookup can take seconds)."""
    import threading

    def run():
        from backend.db.database import SessionLocal
        db = SessionLocal()
        try:
            for cid in camera_ids:
                cam = db.query(Camera).filter(Camera.camera_id == cid).first()
                if cam is None or cam.geo_source is not None:
                    continue
                if _apply_ip_location(cam):
                    _auto_jurisdiction(db, cam)
                    db.commit()
                    sync_camera_to_yaml(cam, add_missing=False)
                    logger.info("Camera %s located by IP (%s): %.5f, %.5f", cid, cam.geo_source, cam.lat, cam.lng)
        except Exception as e:  # noqa: BLE001
            logger.warning("Background camera locate failed: %s", e)
            db.rollback()
        finally:
            db.close()

    threading.Thread(target=run, name="camera-locate", daemon=True).start()


def _maybe_locate_unplaced(db: Session) -> None:
    global _placeholder_checked
    if _placeholder_checked:
        return
    _placeholder_checked = True
    stand_in = _config_placeholder()
    ids = [c.camera_id for c in db.query(Camera).filter(Camera.geo_source.is_(None)).all()
           if c.lat is None or c.lng is None or (stand_in and (round(c.lat, 6), round(c.lng, 6)) == stand_in)]
    if ids:
        _locate_unplaced_in_background(ids)


@router.delete("/{camera_id}")
def delete_camera(camera_id: str, request: Request, db: Session = Depends(get_db), admin: User = Depends(admin_only)):
    camera = db.query(Camera).filter(Camera.camera_id == camera_id).first()
    if not camera:
        raise HTTPException(status_code=404, detail="Camera not found")
    try:
        remove_camera_from_yaml(camera_id)      # the pipeline stops it within ~2 s
    except Exception as e:
        logger.error(f"Failed to remove camera {camera_id} from yaml: {e}")
        raise HTTPException(status_code=500, detail="Could not update cameras.yaml; camera not deleted")
    _forget_heartbeat(camera_id)
    log_audit(db, admin, "CAMERA_DELETE", "camera", camera_id, f"name={camera.name}", request)
    db.delete(camera)
    db.commit()
    return {"status": "deleted"}


class GeometryBody(BaseModel):
    zones: list = []
    lines: list = []


def _geometry_of(cam: Camera) -> dict:
    if not cam.geometry:
        return {"zones": [], "lines": []}
    try:
        g = json.loads(cam.geometry)
        return {"zones": g.get("zones", []), "lines": g.get("lines", [])}
    except ValueError:
        return {"zones": [], "lines": []}


@router.get("/{camera_id}/geometry")
def get_geometry(camera_id: str, db: Session = Depends(get_db), user: User = Depends(operator_or_admin)):
    cam = db.query(Camera).filter(Camera.camera_id == camera_id).first()
    if not cam:
        raise HTTPException(status_code=404, detail="Camera not found")
    return {**_geometry_of(cam), "configured": cam.geometry is not None,
            "updated_at": cam.geometry_updated_at.isoformat() if cam.geometry_updated_at else None}


@router.put("/{camera_id}/geometry")
def put_geometry(camera_id: str, body: GeometryBody, db: Session = Depends(get_db),
                 user: User = Depends(supervisor_or_admin)):
    """Replace a camera's zones and lines. Cameras pick it up within ~30 s."""
    cam = db.query(Camera).filter(Camera.camera_id == camera_id).first()
    if not cam:
        raise HTTPException(status_code=404, detail="Camera not found")
    try:
        clean = validate_geometry(body.zones, body.lines)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    before = _geometry_of(cam)
    cam.geometry = json.dumps(clean)
    cam.geometry_updated_at = utcnow()
    db.add(AuditLog(
        user_id=user.id, username=user.username, action="GEOMETRY_CHANGE",
        resource="camera", resource_id=camera_id,
        details=f"zones {len(before['zones'])}->{len(clean['zones'])}, "
                f"lines {len(before['lines'])}->{len(clean['lines'])}",
    ))
    db.commit()
    return {**clean, "configured": True, "updated_at": cam.geometry_updated_at.isoformat()}


class OfficerAssign(BaseModel):
    user_ids: List[int]          # first = primary officer, rest = backups


@router.get("/{camera_id}/officers")
def get_camera_officers(camera_id: str, db: Session = Depends(get_db), user: User = Depends(operator_or_admin)):
    from backend.services.officer_dispatch import officers_for_camera, officer_summary
    return {"camera_id": camera_id, "officers": officer_summary(officers_for_camera(db, camera_id))}


@router.put("/{camera_id}/officers")
def set_camera_officers(camera_id: str, body: OfficerAssign, request: Request, db: Session = Depends(get_db),
                        admin: User = Depends(admin_only)):
    from backend.models.camera_officer import CameraOfficer
    if not db.query(Camera).filter(Camera.camera_id == camera_id).first():
        raise HTTPException(status_code=404, detail="Camera not found")
    ids = list(dict.fromkeys(body.user_ids))
    good = {u.id for u in db.query(User).filter(User.id.in_(ids), User.role == "police", User.is_active == True).all()}  # noqa: E712
    bad = [i for i in ids if i not in good]
    if bad:
        raise HTTPException(status_code=422, detail=f"Not active police users: {bad}")
    db.query(CameraOfficer).filter(CameraOfficer.camera_id == camera_id).delete()
    for prio, uid in enumerate(ids):
        db.add(CameraOfficer(camera_id=camera_id, user_id=uid, priority=prio))
    log_audit(db, admin, "OFFICER_ASSIGN", "camera", camera_id, f"user_ids={ids}", request)
    db.commit()
    return {"camera_id": camera_id, "user_ids": ids}


@router.get("/officers/all")
def camera_officer_map(db: Session = Depends(get_db), user: User = Depends(operator_or_admin)):
    """{camera_id: [officer names]} for the Cameras and Map pages."""
    from backend.models.camera_officer import CameraOfficer
    out = {}
    rows = (db.query(CameraOfficer, User).join(User, User.id == CameraOfficer.user_id)
            .order_by(CameraOfficer.priority).all())
    for co, u in rows:
        out.setdefault(co.camera_id, []).append({"id": u.id, "name": u.username})
    return out


def _auto_jurisdiction(db: Session, camera: Camera) -> None:
    """A camera placed on the map belongs to the thana its position falls in (unless set)."""
    if camera.jurisdiction_id is None and camera.lat is not None and camera.lng is not None:
        from backend.services.jurisdiction import locate
        found = locate(db, camera.lat, camera.lng)
        camera.jurisdiction_id = found.id if found else None
