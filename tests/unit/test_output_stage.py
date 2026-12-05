"""OutputStage: which pipeline results become alerts, evidence and live flags.

Every alert the operator sees is raised here, so each path is pinned: watchlist match, weapon
(confirmation + in-hand screen), fall, suspicious behaviour, plates, zone anomalies.
"""

import time
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

import core.pipeline.stages.output as output_mod
from core.analysis.weapon_confirm import UNASSIGNED
from core.pipeline.base import FrameContext
from core.pipeline.stages.output import OutputStage


class Track:
    def __init__(self, tid, box=(100, 50, 200, 350)):
        self.track_id, self._box, self.time_since_update = tid, box, 0

    def is_confirmed(self):
        return True

    def to_ltrb(self):
        return self._box


class NoCrossCamera:
    targets: dict = {}

    def step(self, *a, **k):
        return {}


def _look(crop):
    """Fake appearance model: the crop's mean colour as a unit vector (people = painted boxes)."""
    v = crop.reshape(-1, 3).mean(axis=0) + 1.0
    return (v / np.linalg.norm(v)).astype(np.float32)


def _painted(colour, box=(100, 50, 200, 350)):
    f = np.zeros((480, 640, 3), np.uint8)
    f[box[1]:box[3], box[0]:box[2]] = colour
    return f


@pytest.fixture
def stage(monkeypatch):
    saved = MagicMock()
    monkeypatch.setattr(output_mod, "save_evidence_db", saved)
    monkeypatch.setattr(output_mod, "publish_vehicle_detection", MagicMock())
    s = OutputStage(camera_location="Gate", evidence_throttle_seconds=10.0)
    s.cross_camera = NoCrossCamera()
    s.capturer = MagicMock(include_suspicious=False)
    s.saved = saved
    s.armed_embed = _look                  # tests never need models/ (CI has none)
    with patch("utils.alerts.notification_hub.dispatch_alert") as dispatch:
        s.dispatch = dispatch
        yield s


def ctx(t=None, **kw):
    c = FrameContext(frame=np.zeros((480, 640, 3), np.uint8), timestamp=t or time.time(),
                     camera_id="gate_1", camera_location="Gate")
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def sent(stage):
    return [c.kwargs for c in stage.dispatch.call_args_list]


def _wait_saved(stage, n=1):
    end = time.time() + 2
    while stage.saved.call_count < n and time.time() < end:
        time.sleep(0.01)
    return stage.saved.call_count


def test_watchlist_match_alerts_saves_evidence_and_flags_the_tile(stage):
    out = stage.process(ctx(tracks=[Track(7)], criminal_ids={7}, identities={7: "Sadik"},
                            identity_conf={7: 0.81}, active_criminals=["Sadik"]))
    (a,) = sent(stage)
    assert (a["alert_type"], a["person_name"], a["track_id"], a["confidence"]) == ("CRIMINAL_DETECTED", "Sadik", 7, 0.81)
    assert _wait_saved(stage) == 1
    assert stage.capturer.capture.call_args.kwargs["alert_type"] == "CRIMINAL_DETECTED"
    assert out.live_flags == [{"type": "CRIMINAL_DETECTED", "label": "Sadik", "origin": ""}]
    assert out.threat_score == 5 + 50


def test_evidence_is_throttled_per_track(stage):
    now = time.time()
    for dt in (0, 1, 2):
        stage.process(ctx(now + dt, tracks=[Track(3)], suspicious_tracks={3: ["loitering"]}))
    assert _wait_saved(stage) == 1
    stage.process(ctx(now + 11, tracks=[Track(3)], suspicious_tracks={3: ["loitering"]}))
    assert _wait_saved(stage, 2) == 2


def _weapon(box=(150, 180, 180, 220), score=0.5):
    return {"bbox": box, "score": score, "class_id": 0}


def _hand_at(x, y):
    return {7: {"kpts": {"right_wrist": (x, y, 0.9)}}}


def test_held_weapon_alerts_on_the_fourth_of_six_frames(stage):
    now = time.time()
    for i in range(4):
        stage.process(ctx(now + i, tracks=[Track(7)], weapon_detections=[_weapon()], poses=_hand_at(160, 200)))
        assert len(sent(stage)) == (1 if i == 3 else 0)
    a = sent(stage)[0]
    assert a["alert_type"] == "WEAPON_DETECTED" and a["track_id"] == 7
    assert "(in hand)" in a["message"]


def test_weak_weapon_away_from_the_hands_never_alerts(stage):
    now = time.time()
    for i in range(5):
        stage.process(ctx(now + i, tracks=[Track(7)], weapon_detections=[_weapon((150, 60, 180, 90))],
                          poses={7: {"kpts": {"left_wrist": (110, 340, 0.9), "right_wrist": (190, 340, 0.9)}}}))
    assert sent(stage) == []


def test_tiny_weapon_boxes_never_alert(stage):
    now = time.time()
    for i in range(5):
        stage.process(ctx(now + i, tracks=[Track(7)], weapon_detections=[_weapon((150, 180, 158, 186), 0.9)]))
    assert sent(stage) == []


def test_confident_weapon_on_nobody_alerts_as_unassigned(stage):
    now = time.time()
    for i in range(4):
        stage.process(ctx(now + i, weapon_detections=[_weapon((500, 400, 560, 440), 0.8)]))
    (a,) = sent(stage)
    assert a["alert_type"] == "WEAPON_DETECTED" and a["track_id"] == UNASSIGNED


def test_fall_and_suspicious_behaviour_alert(stage):
    stage.process(ctx(tracks=[Track(4)], fall_tracks={4: {"bbox": (0, 0, 1, 1)}},
                      suspicious_tracks={4: ["staggering"]}))
    types = sorted(a["alert_type"] for a in sent(stage))
    assert types == ["FALL_SUSPECTED", "SUSPICIOUS_BEHAVIOR"]


def test_zone_anomalies_alert_but_line_crossings_only_count(stage):
    stage.process(ctx(anomalies=[
        {"type": "line_cross", "message": "crossed"},
        {"type": "intrusion", "message": "in restricted area", "zone": "Vault", "track_id": 2},
    ]))
    (a,) = sent(stage)
    assert a["alert_type"] == "INTRUSION" and a["zone"] == "Vault"


def test_watchlisted_plate_alerts_and_other_plates_are_stored_once(stage):
    car = {"bbox": (10, 10, 200, 120), "score": 0.9, "class_id": 2, "class_name": "car"}
    plate = {"plate_number": "DHA-1234", "track_id": 5, "vehicle_bbox": car["bbox"], "confidence": 0.9}
    stage.process(ctx(vehicle_detections=[car], watchlisted_plates=[plate], plate_detections=[plate]))
    (a,) = sent(stage)
    assert a["alert_type"] == "SUSPICIOUS_VEHICLE" and a["plate_number"] == "DHA-1234"
    other = {"plate_number": "DHA-9999", "track_id": 6, "vehicle_bbox": car["bbox"], "confidence": 0.8}
    for _ in range(3):
        stage.process(ctx(vehicle_detections=[car], plate_detections=[other]))
    output_mod.publish_vehicle_detection.assert_called_once()
    assert output_mod.publish_vehicle_detection.call_args.kwargs["vehicle_type"] == "car"


# ——— weapon: kind, posture, fixtures ———

def test_weapon_alert_names_the_kind_seen_most_and_a_raised_arm(stage):
    now = time.time()
    # image y grows downwards: the wrist (y 80) is above the shoulders (y 110), the blade in that hand
    raised = {7: {"kpts": {"right_wrist": (165, 80, 0.9), "left_shoulder": (130, 110, 0.9),
                           "right_shoulder": (170, 110, 0.9)}}}
    names = ["churi", "boti", "churi", "churi"]
    for i, name in enumerate(names):
        w = {**_weapon((150, 55, 180, 95)), "class_name": name}
        stage.process(ctx(now + i, tracks=[Track(7)], weapon_detections=[w], poses=raised))
    (a,) = sent(stage)
    assert "churi" not in a["message"] and "blade" not in a["message"] and "WEAPON DETECTED" in a["message"] and "RAISED" in a["message"] and "(in hand)" in a["message"]
    assert a["weapon_class"] == "churi" and a["target_key"] == "armed:gate_1:7"


def test_weapon_type_is_never_named(stage):
    now = time.time()
    for i in range(4):
        w = {**_weapon(), "class_name": "pistol"}
        stage.process(ctx(now + i, tracks=[Track(7)], weapon_detections=[w], poses=_hand_at(160, 200)))
    msg = sent(stage)[0]["message"]
    assert msg.startswith("WEAPON DETECTED") and "pistol" not in msg and "FIREARM" not in msg


def test_a_weapon_shaped_fixture_nobody_holds_alerts_once_then_stays_quiet(stage):
    """A rod leaning on the wall: the first confirmation alerts (could be real), but once it has sat
    still in the same spot for the fixture time it is part of the scene."""
    now = time.time()
    rod = {**_weapon((500, 300, 520, 440), 0.9), "class_name": "rod"}
    for i in range(30):                                      # 30 s, one frame a second
        stage.notifications._last_alarm.clear()               # every frame would be allowed to alert
        stage.process(ctx(now + i, weapon_detections=[rod]))
    times = [i for i, a in enumerate(sent(stage)) if a["alert_type"] == "WEAPON_DETECTED"]
    assert 1 <= len(times) <= 20                              # alerted while new, not after 20 s
    before = len(times)
    for i in range(30, 40):
        stage.notifications._last_alarm.clear()
        stage.process(ctx(now + i, weapon_detections=[rod]))
    assert len([a for a in sent(stage) if a["alert_type"] == "WEAPON_DETECTED"]) == before


def test_a_fixture_picked_up_alerts_again(stage):
    now = time.time()
    rod = {**_weapon((150, 150, 180, 190), 0.9), "class_name": "rod"}
    for i in range(25):
        stage.process(ctx(now + i, weapon_detections=[rod]))
    stage.dispatch.reset_mock()
    stage.notifications._last_alarm.clear()
    for i in range(25, 30):                                  # someone holds it now
        stage.process(ctx(now + i, tracks=[Track(7)], weapon_detections=[rod], poses=_hand_at(160, 170)))
    assert any(a["alert_type"] == "WEAPON_DETECTED" and a["track_id"] == 7 for a in sent(stage))


# ——— meeting a watchlisted person ———

class RecordingCrossCamera(NoCrossCamera):
    def __init__(self):
        self.calls = []

    def step(self, camera_id, location, now, frame, subjects, others, learn=None):
        self.calls.append(([s[2] for s in subjects], [o[0] for o in others]))
        self.learn = learn
        return {}


def test_time_next_to_a_watchlisted_person_raises_suspicious_then_criminal(stage):
    from core.analysis.association import AssociateMonitor
    stage.associates = AssociateMonitor(suspicious_seconds=4, criminal_seconds=8)
    stage.cross_camera = RecordingCrossCamera()
    stage.notifications.alarm_interval = 0
    now = time.time()
    tracks = [Track(1, (100, 100, 160, 300)), Track(2, (180, 105, 240, 302))]
    out = None
    for i in range(20):                                      # 10 s side by side
        out = stage.process(ctx(now + i * 0.5, tracks=tracks, criminal_ids={1}, identities={1: "P-001"}))
    types = [a["alert_type"] for a in sent(stage)]
    assert "ASSOCIATE_SUSPICIOUS" in types and "ASSOCIATE_CRIMINAL" in types
    crit = [a for a in sent(stage) if a["alert_type"] == "ASSOCIATE_CRIMINAL"][-1]
    assert crit["severity"] == "critical" and crit["track_id"] == 2
    assert crit["target_key"] == "assoc:gate_1:2" and crit["target_label"] == "Associate of P-001"
    assert "CRIMINAL ASSOCIATE" in crit["message"] and "with P-001 for" in crit["message"]
    # Once a criminal associate, they are followed like the subject (here and on other cameras).
    keys, others = stage.cross_camera.calls[-1]
    assert "assoc:gate_1:2" in keys and 2 not in others
    assert out.associates[2]["level"] == 2
    assert stage.capturer.capture.call_args.kwargs["alert_type"] == "ASSOCIATE_CRIMINAL"


def test_runtime_config_changes_the_meeting_times(stage):
    from types import SimpleNamespace as NS
    from core.runtime.runtime_config import apply_runtime_config
    pipe = NS(stages=[stage])
    applied = apply_runtime_config(pipe, {"associate_suspicious_seconds": 60, "associate_criminal_seconds": 180})
    assert applied == {"associate_suspicious_seconds": 60.0, "associate_criminal_seconds": 180.0}
    assert (stage.associates.suspicious_seconds, stage.associates.criminal_seconds) == (60, 180)
    apply_runtime_config(pipe, {"associate_suspicious_seconds": 5})        # out of range: ignored
    assert stage.associates.suspicious_seconds == 60


# ——— an armed person is a criminal ———

def _arm(stage, now, tid=7):
    for i in range(4):                                       # confirmed on the 4th of 6 frames
        stage.process(ctx(now + i, tracks=[Track(tid)], weapon_detections=[_weapon()], poses=_hand_at(160, 200)))


def test_armed_person_is_flagged_criminal_in_the_alert(stage):
    _arm(stage, time.time())
    (a,) = [a for a in sent(stage) if a["alert_type"] == "WEAPON_DETECTED"]
    assert "ARMED CRIMINAL" in a["message"] and a["target_label"] == "Armed criminal"


def test_armed_person_stays_a_criminal_after_the_weapon_is_hidden(stage):
    stage.cross_camera = RecordingCrossCamera()
    now = time.time()
    _arm(stage, now)
    stage.capturer.capture.reset_mock()
    out = None
    for i in range(4, 10):                                   # weapon put away: no detections
        out = stage.process(ctx(now + i, tracks=[Track(7)]))
    assert 7 in out.armed_criminals and not out.confirmed_weapons
    assert stage.cross_camera.calls[-1][0] == ["armed:gate_1:7"]          # still followed
    assert stage.capturer.capture.call_args.kwargs["alert_type"] == "WEAPON_DETECTED"
    assert out.live_flags == [{"type": "WEAPON_DETECTED", "label": "Armed criminal", "origin": ""}]


def test_armed_status_ends_when_the_person_is_gone(stage):
    now = time.time()
    _arm(stage, now)
    stage.process(ctx(now + 5, tracks=[]))
    out = stage.process(ctx(now + 5 + stage.armed_forget_seconds + 1, tracks=[]))
    assert out.armed_criminals == {} and stage.armed == {}


def test_weapon_nobody_holds_flags_no_criminal(stage):
    now = time.time()
    for i in range(6):
        stage.process(ctx(now + i, weapon_detections=[_weapon((500, 300, 530, 340), 0.9)]))
    assert stage.armed == {}
    assert all("ARMED CRIMINAL" not in a["message"] for a in sent(stage))


def test_possible_fight_raises_one_alert_for_the_pair(stage):
    now = time.time()
    stage.process(ctx(now, tracks=[Track("3"), Track("5", (220, 50, 320, 350))], fight_tracks={"3", "5"}))
    stage.process(ctx(now + 1, tracks=[Track("3"), Track("5", (220, 50, 320, 350))], fight_tracks={"3", "5"}))
    fights = [a for a in sent(stage) if a["alert_type"] == "FIGHT_SUSPECTED"]
    assert len(fights) == 1                                   # one per camera per dedupe window
    assert fights[0]["severity"] == "high" and fights[0]["track_id"] == 3
    assert "2 people" in fights[0]["message"]


BLUE, RED_SHIRT = (255, 0, 0), (0, 0, 255)


def test_armed_status_does_not_follow_the_track_id_to_another_person(stage):
    """Tracker ID switch (2026-12-05, track 23): the armed man stepped back and another walked up
    to the camera under the same track id. He must not become "CRIMINAL ARMED"."""
    now = time.time()
    for i in range(4):
        stage.process(ctx(now + i, frame=_painted(BLUE), tracks=[Track(7)], weapon_detections=[_weapon()],
                          poses=_hand_at(160, 200)))
    assert 7 in stage.armed
    out = stage.process(ctx(now + 5, frame=_painted(RED_SHIRT), tracks=[Track(7)]))
    assert 7 in out.armed_criminals                          # one odd look is not enough
    out = stage.process(ctx(now + 6, frame=_painted(RED_SHIRT), tracks=[Track(7)]))
    assert out.armed_criminals == {} and 7 not in stage.armed


def test_the_armed_person_themself_stays_armed_with_the_weapon_hidden(stage):
    now = time.time()
    for i in range(4):
        stage.process(ctx(now + i, frame=_painted(BLUE), tracks=[Track(7)], weapon_detections=[_weapon()],
                          poses=_hand_at(160, 200)))
    for i in range(4, 30):
        out = stage.process(ctx(now + i, frame=_painted(BLUE), tracks=[Track(7)]))
    assert 7 in out.armed_criminals


def test_without_the_appearance_model_armed_status_is_short(stage):
    stage.armed_embed = lambda crop: None
    now = time.time()
    _arm(stage, now)
    assert 7 in stage.process(ctx(now + 5, tracks=[Track(7)])).armed_criminals
    assert stage.process(ctx(now + 3 + output_mod.ARMED_HOLD_WITHOUT_REID + 1, tracks=[Track(7)])).armed_criminals == {}


def test_armed_look_is_learned_only_while_the_weapon_is_seen(stage):
    stage.cross_camera = RecordingCrossCamera()
    now = time.time()
    _arm(stage, now)
    assert stage.cross_camera.learn == {"armed:gate_1:7"}
    stage.process(ctx(now + 5, tracks=[Track(7)]))                   # weapon hidden: followed, not learned
    assert stage.cross_camera.calls[-1][0] == ["armed:gate_1:7"] and stage.cross_camera.learn == set()
