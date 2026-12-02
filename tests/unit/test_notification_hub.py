"""Tests for automated notification hub."""

import time
from unittest.mock import patch, MagicMock
from utils.alerts import NotificationHub


class TestNotificationHub:
    def test_criminal_throttle_per_track(self):
        hub = NotificationHub(alarm_interval=5.0)
        alarm = MagicMock()
        hub.alarm_callback = alarm

        with patch("utils.alerts.notification_hub.dispatch_alert") as mock_dispatch:
            now = time.time()
            hub.criminal_detected("CRIMINAL_001", "Gate", "gate_1", 1, now)
            hub.criminal_detected("CRIMINAL_001", "Gate", "gate_1", 1, now + 1)

            assert mock_dispatch.call_count == 1
            assert alarm.call_count == 1

    def test_different_cameras_both_fire(self):
        hub = NotificationHub(alarm_interval=5.0)
        with patch("utils.alerts.notification_hub.dispatch_alert") as mock_dispatch:
            now = time.time()
            hub.criminal_detected("A", "Gate", "cam_1", 1, now)
            hub.criminal_detected("A", "Lobby", "cam_2", 2, now + 0.1)
            assert mock_dispatch.call_count == 2

    def test_dispatch_payload(self):
        hub = NotificationHub()
        with patch("utils.alerts.notification_hub.dispatch_alert") as mock_dispatch:
            hub.criminal_detected("CRIMINAL_001_Sadik", "Main Gate", "gate_1", 5, time.time())
            mock_dispatch.assert_called_once()
            kwargs = mock_dispatch.call_args[1]
            assert kwargs["alert_type"] == "CRIMINAL_DETECTED"
            assert kwargs["severity"] == "critical"
            assert kwargs["camera_id"] == "gate_1"
            assert kwargs["person_name"] == "CRIMINAL_001_Sadik"

    def test_weapon_message_says_whether_it_was_in_hand(self):
        with patch("utils.alerts.notification_hub.dispatch_alert") as mock_dispatch:
            for held, cam in ((True, "a"), (False, "b"), (None, "c")):
                NotificationHub().weapon_detected("Gate", cam, 1, time.time(), held=held)
            msgs = [c[1]["message"] for c in mock_dispatch.call_args_list]
            assert "(in hand)" in msgs[0]
            assert "not in hand" in msgs[1]
            assert "hand" not in msgs[2]


def test_weapon_alert_with_string_track_id_from_tracker():
    """Trackers hand out string ids ("7"). Comparing one with 0 raised TypeError inside the output
    stage, so a confirmed weapon never reached the dashboard and the frame's inference failed."""
    from utils.alerts.notification_hub import track_number
    hub = NotificationHub()
    with patch("utils.alerts.notification_hub.dispatch_alert") as mock_dispatch:
        hub.weapon_detected("Local", "laptop", "7", time.time(), weapon_class="churi", held=True)
        kwargs = mock_dispatch.call_args[1]
        assert kwargs["alert_type"] == "WEAPON_DETECTED" and kwargs["target_key"] == "armed:laptop:7"
        hub.weapon_detected("Gate", "cam_9", "-1", time.time())
        assert mock_dispatch.call_args[1]["target_key"] is None
    assert [track_number(x) for x in ("3", 3, -1, None, "x")] == [3, 3, None, None, None]
