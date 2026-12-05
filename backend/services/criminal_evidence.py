"""Criminal stills → case evidence → a folder per person (Evidence page, People tab).

The capture basket keeps zoomed stills of red-alert subjects, but those lived only in
`alert_captures`; the People folders are built from case evidence (`evidence_items` + face
grouping). So the first few stills of every criminal / armed / followed subject are attached to the
alert's incident as system snapshots (chain of custody starts there), then face grouping files the
face into a folder:

* a watchlist criminal → that person's folder (linked to the watchlist entry; officers confirm);
* anyone else (an armed person, an associate) → the folder of the same face if one exists, else a
  new one, named for why it was opened ("Armed criminal") and marked `armed` / `associate`.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Optional

from sqlalchemy.orm import Session

from backend.models.alert import Alert
from backend.models.incident import Incident, IncidentEvent

logger = logging.getLogger("HumanAnalysis")

# Alert type → (folder label, folder status) for folders opened by it. None: the watchlist decides.
FOLDER_TYPES = {
    "CRIMINAL_DETECTED": None,
    "PERSON_TRACKED": None,
    "WEAPON_DETECTED": ("Armed criminal", "armed"),
    "ASSOCIATE_CRIMINAL": ("Criminal associate", "associate"),
}
PER_ALERT = int(os.getenv("CRIMINAL_EVIDENCE_PER_ALERT", "3"))   # stills per alert filed as evidence


def incident_for_alert(db: Session, alert: Alert) -> Optional[Incident]:
    """The incident the alert opened, or the running one it was added to (timeline payload)."""
    inc = db.query(Incident).filter(Incident.alert_id == alert.id).first()
    if inc is not None:
        return inc
    for ev in (db.query(IncidentEvent).filter(IncidentEvent.payload.like(f'%"alert_id": {alert.id}%'))
               .order_by(IncidentEvent.id.desc()).limit(5)):
        try:
            if json.loads(ev.payload or "{}").get("alert_id") == alert.id:
                return db.get(Incident, ev.incident_id)
        except ValueError:
            continue
    return None


def file_capture(db: Session, alert: Alert, image: bytes, taken: int) -> Optional[int]:
    """Attach one capture still to the alert's incident. Returns the evidence item id to group
    (the caller schedules grouping after its commit), or None when not filed."""
    if alert.alert_type not in FOLDER_TYPES or taken >= PER_ALERT:
        return None
    inc = incident_for_alert(db, alert)
    if inc is None:
        return None
    from backend.services.case_evidence import attach_snapshot
    from backend.services.incident_service import add_event
    who = alert.person_name or (FOLDER_TYPES[alert.alert_type] or ("Subject",))[0]
    item = attach_snapshot(db, inc.id, image, alert.camera_id,
                           f"{who}: capture from {alert.camera_id} (alert #{alert.id})"[:500])
    if item is None:                       # identical still already filed
        return None
    add_event(db, inc, "EVIDENCE", f"Capture {item.ref} of {who} filed to the person folders", "SYSTEM",
              camera_id=alert.camera_id, payload={"ref": item.ref, "sha256": item.sha256, "alert_id": alert.id})
    return item.id


def label_folders(db: Session, item_id: int, alert_type: str) -> None:
    """Folders this item's faces OPENED (still unnamed and unknown) get the reason they exist."""
    from backend.models.case_evidence import EvidenceFace, PersonGroup
    label = FOLDER_TYPES.get(alert_type)
    if not label:
        return
    for (gid,) in db.query(EvidenceFace.group_id).filter(EvidenceFace.item_id == item_id).distinct():
        g = db.get(PersonGroup, gid)
        if g is not None and g.status == "unknown" and not g.name:
            g.name, g.status = label


def group(item_id: int, alert_type: str) -> None:
    """Face grouping for a filed capture, then the folder label (background, like uploads)."""
    from backend.services import face_grouping
    face_grouping.schedule(item_id, after=lambda db: label_folders(db, item_id, alert_type))
