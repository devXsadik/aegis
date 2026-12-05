"""
Automated notification hub for the CV pipeline.
One criminal detection on any camera triggers ALL channels automatically.
"""

import logging
import threading
from typing import Optional, Callable

from utils.alerts.event_publisher import dispatch_alert
from utils.config.camera_registry import maps_url

logger = logging.getLogger("HumanAnalysis")

# What the pose says about a confirmed weapon, so the operator knows what to look for.
WEAPON_HELD_NOTE = {
    True: " (in hand)",
    False: " (not in hand: check for a holster, bag or a look-alike object)",
}

# Weapon model classes (models/weapon_yolo.labels.json) → kind, so the operator reads "firearm"
# at a glance. Unknown classes are shown as they are.
WEAPON_KIND = {
    "pistol": "firearm", "rifle": "firearm", "gun": "firearm", "firearm": "firearm",
    "ramda": "blade", "chapati": "blade", "churi": "blade", "boti": "blade", "sickle": "blade",
    "sword": "blade", "axe": "blade", "knife": "blade", "blade": "blade",
    "rod": "blunt", "blunt": "blunt", "stick": "blunt",
}


def track_number(track_id) -> Optional[int]:
    """Tracker ids are strings ("7", DeepSORT style) or ints; None for no / negative / non-numeric id.
    Comparing the raw id with 0 raised TypeError and lost every weapon alert."""
    try:
        n = int(track_id)
    except (TypeError, ValueError):
        return None
    return n if n >= 0 else None


def weapon_description(weapon_class: Optional[str]) -> str:
    """"churi" → "blade (churi)", "pistol" → "FIREARM (pistol)"."""
    if not weapon_class or weapon_class == "weapon":
        return ""
    kind = WEAPON_KIND.get(str(weapon_class).lower())
    if kind is None or kind == weapon_class:
        return str(weapon_class)
    return f"{kind.upper() if kind == 'firearm' else kind} ({weapon_class})"


class NotificationHub:
    """Central hub — throttles and dispatches alerts across every defense channel."""

    def __init__(
        self,
        alarm_callback: Optional[Callable] = None,
        alarm_interval: float = 5.0,
    ):
        self.alarm_callback = alarm_callback
        self.alarm_interval = alarm_interval
        self._last_alarm: dict = {}

    def _should_fire(self, key: str, now: float) -> bool:
        if now - self._last_alarm.get(key, 0) < self.alarm_interval:
            return False
        self._last_alarm[key] = now
        return True

    def _sound_alarm(self) -> None:
        if self.alarm_callback:
            threading.Thread(target=self.alarm_callback, daemon=True).start()

    def _geo_message(self, base: str, camera_location: str, camera_id: str,
                     camera_lat: Optional[float], camera_lng: Optional[float]) -> str:
        msg = f"{base} at {camera_location} (Camera: {camera_id})"
        if camera_lat is not None and camera_lng is not None:
            msg += f" — GPS: {camera_lat:.5f}, {camera_lng:.5f}"
            url = maps_url(camera_lat, camera_lng)
            if url:
                msg += f" | Map: {url}"
        return msg

    def criminal_detected(
        self,
        criminal_name: str,
        camera_location: str,
        camera_id: str,
        track_id: int,
        now: float,
        camera_name: str = "",
        camera_lat: Optional[float] = None,
        camera_lng: Optional[float] = None,
        confidence: Optional[float] = None,
    ) -> None:
        key = f"criminal_{camera_id}_{track_id}"
        if not self._should_fire(key, now):
            return

        self._sound_alarm()
        message = self._geo_message(
            f"WATCHLIST MATCH (unverified): {criminal_name}",
            camera_location, camera_id, camera_lat, camera_lng,
        )
        logger.critical(message)

        dispatch_alert(
            alert_type="CRIMINAL_DETECTED",
            severity="critical",
            camera_location=camera_location,
            camera_id=camera_id,
            track_id=track_id,
            person_name=criminal_name,
            camera_name=camera_name or camera_location,
            camera_lat=camera_lat,
            camera_lng=camera_lng,
            message=message,
            confidence=confidence,
            target_key=f"name:{criminal_name}",
        )

    def person_tracked(
        self,
        label: str,
        target_key: str,
        camera_location: str,
        camera_id: str,
        track_id: int,
        now: float,
        person_name: Optional[str] = None,
        origin_location: str = "",
        camera_name: str = "",
        camera_lat: Optional[float] = None,
        camera_lng: Optional[float] = None,
    ) -> None:
        """A red-alert subject was picked up again by appearance, usually on another camera."""
        key = f"tracked_{camera_id}_{target_key}"
        if not self._should_fire(key, now):
            return

        self._sound_alarm()
        seen = f", first seen at {origin_location}" if origin_location else ""
        message = self._geo_message(
            f"TRACKING (appearance match, unverified): {label}{seen} — now",
            camera_location, camera_id, camera_lat, camera_lng,
        )
        logger.critical(message)

        dispatch_alert(
            alert_type="PERSON_TRACKED",
            severity="critical",
            camera_location=camera_location,
            camera_id=camera_id,
            track_id=track_id,
            person_name=person_name,
            camera_name=camera_name or camera_location,
            camera_lat=camera_lat,
            camera_lng=camera_lng,
            message=message,
            target_key=target_key,
            target_label=label,
        )

    def weapon_detected(
        self,
        camera_location: str,
        camera_id: str,
        track_id: int,
        now: float,
        camera_lat: Optional[float] = None,
        camera_lng: Optional[float] = None,
        confidence: Optional[float] = None,
        held: Optional[bool] = None,
        weapon_class: Optional[str] = None,
        raised: bool = False,
    ) -> None:
        key = f"weapon_{camera_id}"
        if not self._should_fire(key, now):
            return

        self._sound_alarm()
        # The weapon type is never shown (operator's choice: the model's type guesses were unreliable);
        # `weapon_class` still rides in the alert data for the false-detection review queue.
        headline = "WEAPON DETECTED" + WEAPON_HELD_NOTE.get(held, "")
        if raised:
            headline += " — RAISED (threatening posture)"
        if track_number(track_id) is not None:          # a person holds it: they are now a criminal subject
            headline += " — person flagged as ARMED CRIMINAL"
        dispatch_alert(
            alert_type="WEAPON_DETECTED",
            severity="critical",
            camera_location=camera_location,
            camera_id=camera_id,
            track_id=track_id,
            confidence=confidence,
            camera_lat=camera_lat,
            camera_lng=camera_lng,
            message=self._geo_message(headline, camera_location, camera_id, camera_lat, camera_lng),
            target_key=f"armed:{camera_id}:{track_number(track_id)}" if track_number(track_id) is not None else None,
            target_label="Armed criminal",
            weapon_class=weapon_class,
        )

    def associate_contact(
        self,
        level: int,
        description: str,
        subject_label: str,
        camera_location: str,
        camera_id: str,
        track_id: int,
        now: float,
        camera_name: str = "",
        camera_lat: Optional[float] = None,
        camera_lng: Optional[float] = None,
    ) -> None:
        """Someone stayed next to a red-alert subject (core/analysis/association.py).
        Level 1: suspicious contact (high). Level 2: criminal associate (critical; operator verifies)."""
        critical = level >= 2
        alert_type = "ASSOCIATE_CRIMINAL" if critical else "ASSOCIATE_SUSPICIOUS"
        if not self._should_fire(f"assoc_{camera_id}_{track_id}_{level}", now):
            return
        if critical:
            self._sound_alarm()
        headline = ("CRIMINAL ASSOCIATE (unverified): person " if critical else "SUSPICIOUS CONTACT: person ") + description
        message = self._geo_message(headline, camera_location, camera_id, camera_lat, camera_lng)
        (logger.critical if critical else logger.warning)(message)
        dispatch_alert(
            alert_type=alert_type,
            severity="critical" if critical else "high",
            camera_location=camera_location,
            camera_id=camera_id,
            track_id=track_id,
            camera_name=camera_name or camera_location,
            camera_lat=camera_lat,
            camera_lng=camera_lng,
            message=message,
            target_key=f"assoc:{camera_id}:{track_id}" if critical else None,
            target_label=f"Associate of {subject_label}",
        )

    def fire_smoke_detected(
        self,
        camera_location: str,
        camera_id: str,
        now: float,
        kind: str = "fire",
        confidence: Optional[float] = None,
        camera_lat: Optional[float] = None,
        camera_lng: Optional[float] = None,
    ) -> None:
        if not self._should_fire(f"fire_{camera_id}", now):
            return
        self._sound_alarm()
        dispatch_alert(
            alert_type="FIRE_SMOKE_DETECTED",
            severity="critical",
            camera_location=camera_location,
            camera_id=camera_id,
            confidence=confidence,
            camera_lat=camera_lat,
            camera_lng=camera_lng,
            message=self._geo_message(
                f"{kind.upper()} DETECTED (confirmed over several frames)",
                camera_location, camera_id, camera_lat, camera_lng,
            ),
        )

    def fall_suspected(
        self,
        camera_location: str,
        camera_id: str,
        track_id: int,
        now: float,
        camera_lat: Optional[float] = None,
        camera_lng: Optional[float] = None,
    ) -> None:
        if not self._should_fire(f"fall_{camera_id}_{track_id}", now):
            return
        dispatch_alert(
            alert_type="FALL_SUSPECTED",
            severity="high",
            camera_location=camera_location,
            camera_id=camera_id,
            track_id=track_id,
            camera_lat=camera_lat,
            camera_lng=camera_lng,
            message=self._geo_message(
                "Possible fall — person down, please check on camera",
                camera_location, camera_id, camera_lat, camera_lng,
            ),
        )

    def fight_suspected(
        self,
        camera_location: str,
        camera_id: str,
        track_ids: list,
        now: float,
        camera_lat: Optional[float] = None,
        camera_lng: Optional[float] = None,
    ) -> None:
        """Possible fight (core/analysis/fight.py heuristic, off unless fight.enabled): one alert per
        camera per dedupe window, whichever people are involved."""
        if not track_ids or not self._should_fire(f"fight_{camera_id}", now):
            return
        dispatch_alert(
            alert_type="FIGHT_SUSPECTED",
            severity="high",
            camera_location=camera_location,
            camera_id=camera_id,
            track_id=track_number(track_ids[0]),
            camera_lat=camera_lat,
            camera_lng=camera_lng,
            message=self._geo_message(
                f"Possible fight — {len(track_ids)} people, fast arm movements at close range; check the camera",
                camera_location, camera_id, camera_lat, camera_lng,
            ),
        )

    def suspicious_behavior(
        self,
        name: str,
        reasons: list,
        camera_location: str,
        camera_id: str,
        track_id: int,
        now: float,
        camera_lat: Optional[float] = None,
        camera_lng: Optional[float] = None,
    ) -> None:
        key = f"suspicious_{camera_id}_{track_id}"
        if not self._should_fire(key, now):
            return

        dispatch_alert(
            alert_type="SUSPICIOUS_BEHAVIOR",
            severity="high",
            camera_location=camera_location,
            camera_id=camera_id,
            track_id=track_id,
            person_name=name,
            camera_lat=camera_lat,
            camera_lng=camera_lng,
            message=f"Suspicious: {', '.join(reasons)} at {camera_location}",
        )

    def watchlisted_vehicle(
        self,
        plate_number: str,
        vehicle_type: str,
        camera_location: str,
        camera_id: str,
        now: float,
        camera_lat: Optional[float] = None,
        camera_lng: Optional[float] = None,
        match: str = "exact",
        listed: Optional[str] = None,
        confidence: Optional[float] = None,
    ) -> None:
        key = f"plate_{camera_id}_{plate_number}"
        if not self._should_fire(key, now):
            return

        if match == "exact":
            message = f"Watchlisted plate {plate_number} ({vehicle_type}) at {camera_location}"
        else:
            message = (f"Possible watchlisted plate: read {plate_number}, listed {listed} — one character "
                       f"differs (OCR slip or another vehicle; check the snapshot) ({vehicle_type}) at {camera_location}")
        dispatch_alert(
            alert_type="SUSPICIOUS_VEHICLE",
            severity="high",
            camera_location=camera_location,
            camera_id=camera_id,
            plate_number=plate_number,           # what was read; the listed plate is in the message
            camera_lat=camera_lat,
            camera_lng=camera_lng,
            message=message,
            confidence=confidence,
        )

    def anomaly_detected(
        self,
        anomaly_message: str,
        camera_location: str,
        camera_id: str,
        now: float,
        camera_lat: Optional[float] = None,
        camera_lng: Optional[float] = None,
        zone: Optional[str] = None,
        track_id: Optional[int] = None,
        anomaly_type: str = "ANOMALY_DETECTED",
    ) -> None:
        key = f"anomaly_{camera_id}_{anomaly_type}_{zone}_{track_id}"
        if not self._should_fire(key, now):
            return

        dispatch_alert(
            alert_type=anomaly_type,
            severity="high" if anomaly_type in ("INTRUSION", "WRONG_WAY", "ABANDONED_OBJECT", "CROWD_SURGE") else "medium",
            zone=zone,
            track_id=track_id,
            camera_location=camera_location,
            camera_id=camera_id,
            camera_lat=camera_lat,
            camera_lng=camera_lng,
            message=anomaly_message,
        )

