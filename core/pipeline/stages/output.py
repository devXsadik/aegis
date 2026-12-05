"""
Output Stage — evidence saving and automated multi-channel alert dispatch.
"""

import logging
import threading

from core.pipeline.base import PipelineStage, FrameContext
from utils.data import save_evidence_db
from utils.alerts import NotificationHub
from utils.alerts.capture import AlertCapturer
from utils.alerts.event_publisher import publish_vehicle_detection
from core.analysis.association import LEVEL_CRIMINAL, AssociateMonitor
from core.analysis.weapon_confirm import UNASSIGNED, StaticObjectFilter, WeaponConfirmer, WeaponScreen, associate
from core.tracking.cross_camera import shared_tracker

logger = logging.getLogger("HumanAnalysis")


class OutputStage(PipelineStage):
    """Saves evidence and auto-dispatches alerts to all defense channels."""

    def __init__(self, camera_location: str = "",
                 evidence_throttle_seconds: float = 10.0,
                 alarm_interval_seconds: float = 5.0,
                 alarm_callback=None, enabled: bool = True, weapon_screen: WeaponScreen | None = None,
                 weapon_confirmer: WeaponConfirmer | None = None,
                 ptz_follow: bool = False, static_filter: StaticObjectFilter | None = None,
                 associates: AssociateMonitor | None = None, armed_forget_seconds: float = 10.0):
        super().__init__(name="output", enabled=enabled)
        self.camera_location = camera_location
        self.evidence_throttle = evidence_throttle_seconds
        self.notifications = NotificationHub(
            alarm_callback=alarm_callback,
            alarm_interval=alarm_interval_seconds,
        )
        self._last_saved: dict = {}
        self._plates_published: set = set()
        self.capturer = AlertCapturer()
        self.cross_camera = shared_tracker()
        self.ptz_follow = ptz_follow          # core/analysis/ptz_follow.py; the backend gates it per camera
        self._followers: dict = {}
        self.weapon_confirmer = weapon_confirmer or WeaponConfirmer(window=6, min_hits=4)
        self.weapon_screen = weapon_screen or WeaponScreen()
        # Unheld "weapons" that never move (a rod on a wall, a coat on a hook) stop alerting.
        self.static_filter = static_filter or StaticObjectFilter()
        # People who stay next to a red-alert subject (core/analysis/association.py).
        self.associates = associates or AssociateMonitor()
        # Fire/smoke flickers more than weapons do: demand a longer persistence.
        self.fire_confirmer = WeaponConfirmer(window=8, min_hits=5)
        # A person confirmed with a weapon is an armed criminal for as long as the tracker keeps
        # them: hiding the weapon, lowering it or turning away does not clear them. Dropped
        # `armed_forget_seconds` after their track is last seen.
        self.armed: dict = {}
        self.armed_forget_seconds = armed_forget_seconds

    def _update_armed(self, ctx, now: float) -> dict:
        for key, w in ctx.confirmed_weapons.items():
            if key == UNASSIGNED:
                continue
            prev = self.armed.get(key) or {"first": now, "score": 0.0}
            self.armed[key] = {**prev, "last_armed": now, "seen": now, "score": max(prev["score"], float(w["score"]))}
        alive = {t.track_id for t in ctx.tracks if t.is_confirmed()}
        for key in list(self.armed):
            if key in alive:
                self.armed[key]["seen"] = now
            elif now - self.armed[key]["seen"] > self.armed_forget_seconds:
                del self.armed[key]
        return {k: v for k, v in self.armed.items() if k in alive}

    def process(self, ctx: FrameContext) -> FrameContext:
        now = ctx.timestamp
        location = ctx.camera_location or self.camera_location
        camera_id = ctx.camera_id
        fh, fw = ctx.frame.shape[:2]
        # Red alert in view: a zoomed still of the subject goes to the capture basket every few seconds.
        capture_meta = dict(
            camera_id=camera_id, camera_location=location, camera_name=ctx.camera_name,
            camera_lat=ctx.camera_lat, camera_lng=ctx.camera_lng,
        )

        # Weapon evidence must be attached to a person track and persist over frames.
        shape = ctx.frame.shape if ctx.frame is not None else None
        sized = [w for w in ctx.weapon_detections
                 if self.weapon_screen.big_enough(w) and self.weapon_screen.fits_frame(w, shape)]
        assigned = self.weapon_screen.screen(associate(sized, ctx.tracks), ctx.tracks, ctx.poses)
        assigned = self.static_filter.filter(assigned, now)
        confirmed_keys = self.weapon_confirmer.update(assigned)
        ctx.confirmed_weapons = {k: self.weapon_confirmer.confirmed_detection(k, assigned[k]) for k in confirmed_keys}
        ctx.armed_criminals = self._update_armed(ctx, now)

        best_fire = max(ctx.fire_detections, key=lambda d: d["score"], default=None)
        fire_keys = self.fire_confirmer.update({"fire": best_fire} if best_fire else {})
        if "fire" in fire_keys:
            ctx.confirmed_fire = {"fire": best_fire}
            self.notifications.fire_smoke_detected(
                camera_location=location, camera_id=camera_id, now=now,
                kind=best_fire.get("class_name", "fire"), confidence=best_fire["score"],
                camera_lat=ctx.camera_lat, camera_lng=ctx.camera_lng,
            )
            self.capturer.capture(
                "fire", now, ctx.frame, best_fire.get("bbox"), alert_type="FIRE_SMOKE_DETECTED",
                confidence=best_fire["score"], **capture_meta,
            )

        for tid in ctx.fall_tracks:
            self.notifications.fall_suspected(
                camera_location=location, camera_id=camera_id, track_id=tid, now=now,
                camera_lat=ctx.camera_lat, camera_lng=ctx.camera_lng,
            )

        if ctx.fight_tracks:                        # one alert per fight, on its lowest track id
            self.notifications.fight_suspected(
                camera_location=location, camera_id=camera_id, track_ids=sorted(ctx.fight_tracks, key=str),
                now=now, camera_lat=ctx.camera_lat, camera_lng=ctx.camera_lng,
            )

        if UNASSIGNED in ctx.confirmed_weapons:
            self.notifications.weapon_detected(
                camera_location=location, camera_id=camera_id,
                track_id=UNASSIGNED, now=now,
                camera_lat=ctx.camera_lat, camera_lng=ctx.camera_lng,
                confidence=ctx.confirmed_weapons[UNASSIGNED]["score"],
                held=None,
                weapon_class=ctx.confirmed_weapons[UNASSIGNED].get("class_name"),
            )
            self.capturer.capture(
                "weapon", now, ctx.frame, ctx.confirmed_weapons[UNASSIGNED].get("bbox"),
                alert_type="WEAPON_DETECTED",
                confidence=ctx.confirmed_weapons[UNASSIGNED]["score"], **capture_meta,
            )

        # Red-alert subjects are remembered by appearance; anyone else who looks like one of them,
        # here or on another camera, is flagged as tracked.
        subjects, others = [], []
        for track in ctx.tracks:
            if not track.is_confirmed() or getattr(track, "time_since_update", 0) > 0:
                continue
            tid, box = track.track_id, track.to_ltrb()
            if tid in ctx.criminal_ids:
                name = ctx.identities.get(tid, "Unknown")
                subjects.append((tid, box, f"name:{name}", name, "CRIMINAL_DETECTED", name))
            elif tid in ctx.confirmed_weapons or tid in ctx.armed_criminals:
                subjects.append((tid, box, f"armed:{camera_id}:{tid}", "Armed criminal", "WEAPON_DETECTED", None))
            else:
                others.append((tid, box))

        # Time spent next to a red-alert subject. At the "criminal" level the person becomes a
        # subject too: captured, and followed on the other cameras.
        try:
            contacts = self.associates.update(
                now, [(tid, box, key, label) for tid, box, key, label, _, _ in subjects], others, ctx.poses)
        except Exception as e:
            logger.warning(f"Associate check failed: {e}")
            contacts = {}
        ctx.associates = {tid: {"level": c.level, "seconds": round(c.together), "subject": c.subject_label,
                                "text": c.describe()} for tid, c in contacts.items()}
        promoted = {tid for tid, c in contacts.items() if c.level >= LEVEL_CRIMINAL}
        if promoted:
            for tid, box in [o for o in others if o[0] in promoted]:
                label = f"Associate of {contacts[tid].subject_label}"
                subjects.append((tid, box, f"assoc:{camera_id}:{tid}", label, "ASSOCIATE_CRIMINAL", None))
            others = [o for o in others if o[0] not in promoted]
        try:
            ctx.tracked = self.cross_camera.step(camera_id, location, now, ctx.frame, subjects, others)
        except Exception as e:
            logger.warning(f"Cross-camera tracking failed: {e}")
        flags = {}
        for _, _, key, label, alert_type, _ in subjects:
            origin = self.cross_camera.targets[key].origin_location if key in self.cross_camera.targets else ""
            flags[key] = {"type": alert_type, "label": label, "origin": origin if origin != location else ""}
        for target in ctx.tracked.values():
            flags[target.key] = {"type": "PERSON_TRACKED", "label": target.label,
                                 "origin": target.origin_location if target.origin_camera != camera_id else ""}
        ctx.live_flags = list(flags.values())

        for track in ctx.tracks:
            if not track.is_confirmed():
                continue

            track_id = track.track_id
            x1, y1, x2, y2 = map(int, track.to_ltrb())
            x1, y1 = max(0, x1), max(0, y1)
            x2, y2 = min(fw, x2), min(fh, y2)

            roi = ctx.frame[y1:y2, x1:x2]
            if roi.size == 0:
                continue

            name = ctx.identities.get(track_id, "Unknown")
            is_criminal = track_id in ctx.criminal_ids
            is_suspicious = track_id in ctx.suspicious_tracks
            reasons = ctx.suspicious_tracks.get(track_id, [])
            has_weapon = track_id in ctx.confirmed_weapons             # weapon confirmed on this frame
            armed = has_weapon or track_id in ctx.armed_criminals      # armed criminal: weapon seen on this track
            alert = is_criminal or armed or is_suspicious

            if is_criminal:
                self.notifications.criminal_detected(
                    criminal_name=name,
                    camera_location=location,
                    camera_id=camera_id,
                    track_id=track_id,
                    now=now,
                    camera_name=ctx.camera_name,
                    camera_lat=ctx.camera_lat,
                    camera_lng=ctx.camera_lng,
                    confidence=ctx.identity_conf.get(track_id),
                )

            if has_weapon:
                self.notifications.weapon_detected(
                    camera_location=location,
                    camera_id=camera_id,
                    track_id=track_id,
                    now=now,
                    camera_lat=ctx.camera_lat,
                    camera_lng=ctx.camera_lng,
                    confidence=ctx.confirmed_weapons[track_id]["score"],
                    held=ctx.confirmed_weapons[track_id].get("held"),
                    weapon_class=ctx.confirmed_weapons[track_id].get("class_name"),
                    raised=bool(ctx.confirmed_weapons[track_id].get("raised")),
                )

            if is_criminal or armed:
                self.capturer.capture(
                    f"track_{track_id}", now, ctx.frame, (x1, y1, x2, y2),
                    alert_type="CRIMINAL_DETECTED" if is_criminal else "WEAPON_DETECTED",
                    track_id=track_id, person_name=name if is_criminal else None,
                    confidence=(ctx.identity_conf.get(track_id) if is_criminal
                                else (ctx.confirmed_weapons.get(track_id) or ctx.armed_criminals[track_id])["score"]),
                    **capture_meta,
                )

            target = ctx.tracked.get(track_id)
            if target is not None:
                self.notifications.person_tracked(
                    label=target.label, person_name=target.person_name, target_key=target.key,
                    origin_location=target.origin_location if target.origin_camera != camera_id else "",
                    camera_location=location, camera_id=camera_id, track_id=track_id, now=now,
                    camera_name=ctx.camera_name, camera_lat=ctx.camera_lat, camera_lng=ctx.camera_lng,
                )
                self.capturer.capture(
                    f"track_{track_id}", now, ctx.frame, (x1, y1, x2, y2), alert_type="PERSON_TRACKED",
                    track_id=track_id, person_name=target.person_name, **capture_meta,
                )

            contact = ctx.associates.get(track_id)
            if contact is not None:
                self.notifications.associate_contact(
                    level=contact["level"], description=contact["text"], subject_label=contact["subject"],
                    camera_location=location, camera_id=camera_id, track_id=track_id, now=now,
                    camera_name=ctx.camera_name, camera_lat=ctx.camera_lat, camera_lng=ctx.camera_lng,
                )
                if (contact["level"] >= LEVEL_CRIMINAL or self.capturer.include_suspicious) \
                        and not (is_criminal or armed or target):
                    self.capturer.capture(
                        f"track_{track_id}", now, ctx.frame, (x1, y1, x2, y2),
                        alert_type="ASSOCIATE_CRIMINAL" if contact["level"] >= LEVEL_CRIMINAL else "ASSOCIATE_SUSPICIOUS",
                        track_id=track_id, **capture_meta,
                    )
                if not is_suspicious:
                    reasons = [f"met {contact['text'][5:]}"]
                    alert = True

            if is_suspicious:
                self.notifications.suspicious_behavior(
                    name=name,
                    reasons=reasons,
                    camera_location=location,
                    camera_id=camera_id,
                    track_id=track_id,
                    now=now,
                    camera_lat=ctx.camera_lat,
                    camera_lng=ctx.camera_lng,
                )
                if self.capturer.include_suspicious and not (is_criminal or armed or target):
                    self.capturer.capture(
                        f"track_{track_id}", now, ctx.frame, (x1, y1, x2, y2),
                        alert_type="SUSPICIOUS_BEHAVIOR", track_id=track_id,
                        person_name=name if name != "Unknown" else None, **capture_meta,
                    )

            if alert and (now - self._last_saved.get(track_id, 0) >= self.evidence_throttle):
                try:
                    threading.Thread(
                        target=save_evidence_db,
                        args=(
                            location, track_id, name,
                            is_criminal, armed, is_suspicious,
                            reasons, ctx.frame.copy(), roi.copy(),
                        ),
                        daemon=True,
                    ).start()
                    self._last_saved[track_id] = now
                except Exception as e:
                    logger.warning(f"Evidence save failed: {e}")

        watchlisted_keys = set()
        for plate in ctx.watchlisted_plates:
            vehicle_type = "unknown"
            for v in ctx.vehicle_detections:
                if v.get("bbox") == plate.get("vehicle_bbox"):
                    vehicle_type = v.get("class_name", "vehicle")
                    break
            self.notifications.watchlisted_vehicle(
                plate_number=plate["plate_number"],
                vehicle_type=vehicle_type,
                camera_location=location,
                camera_id=camera_id,
                now=now,
                camera_lat=ctx.camera_lat,
                camera_lng=ctx.camera_lng,
                match=plate.get("match", "exact"),
                listed=plate.get("listed"),
                confidence=plate.get("confidence"),
            )
            key = (camera_id, plate.get("track_id"), plate["plate_number"])
            watchlisted_keys.add(key)

        # Persist non-watchlisted confirmed plates once per track (watchlisted ones land via alert dispatch).
        for plate in ctx.plate_detections:
            key = (camera_id, plate.get("track_id"), plate.get("plate_number"))
            if (
                key in self._plates_published
                or key in watchlisted_keys
                or not plate.get("plate_number")
            ):
                continue
            vehicle_type = "vehicle"
            for v in ctx.vehicle_detections:
                if v.get("bbox") == plate.get("vehicle_bbox"):
                    vehicle_type = v.get("class_name", "vehicle")
                    break
            publish_vehicle_detection(
                camera_location=location or camera_id or "unknown",
                track_id=int(plate.get("track_id") or 0),
                vehicle_type=vehicle_type,
                license_plate=plate["plate_number"],
                plate_confidence=plate.get("confidence"),
                is_suspicious=False,
            )
            self._plates_published.add(key)
        live_plate_keys = {
            (camera_id, p.get("track_id"), p.get("plate_number")) for p in ctx.plate_detections
        }
        self._plates_published &= live_plate_keys | watchlisted_keys

        for anomaly in ctx.anomalies:
            if anomaly.get("type") == "line_cross":
                continue   # counting event: analytics only, not an alert
            self.notifications.anomaly_detected(
                anomaly_message=anomaly.get("message", "Anomaly detected"),
                camera_location=location,
                camera_id=camera_id,
                now=now,
                camera_lat=ctx.camera_lat,
                camera_lng=ctx.camera_lng,
                zone=anomaly.get("zone"),
                track_id=anomaly.get("track_id"),
                anomaly_type={"intrusion": "INTRUSION", "occupancy": "OCCUPANCY_LIMIT", "wrong_way": "WRONG_WAY",
                              "abandoned_object": "ABANDONED_OBJECT", "crowd_surge": "CROWD_SURGE",
                              }.get(anomaly.get("type"), "ANOMALY_DETECTED"),
            )

        if self.ptz_follow and camera_id:
            try:
                from core.analysis.ptz_follow import PtzFollower
                self._followers.setdefault(camera_id, PtzFollower(camera_id)).update(ctx)
            except Exception as e:
                logger.debug(f"PTZ follow error: {e}")

        ctx.threat_score = min(
            100,
            len(ctx.tracks) * 5
            + (50 if ctx.confirmed_weapons else 0)
            + (len(ctx.active_criminals) + len(ctx.tracked)) * 50
            + sum(25 * c["level"] for c in ctx.associates.values())
            + len(ctx.anomalies) * 10,
        )

        return ctx
