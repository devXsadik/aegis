"""Incident titles drop the SMS details of the alert message (GPS, Maps link, camera, enrolment id)."""
from backend.services.incident_service import incident_title


def test_watchlist_message_becomes_a_short_title():
    msg = ("WATCHLIST MATCH (unverified): Hanjala Habib Sadik (P-961846FC) at Local (Camera: laptop) — GPS: 23.81030, "
           "90.41250 | Map: https://www.google.com/maps?q=23.8103,90.4125 | GPS: 23.81030, 90.41250")
    assert incident_title(msg, "Local") == "Watchlist match (unverified): Hanjala Habib Sadik"


def test_other_messages():
    assert incident_title("Suspicious: erratic_movement at Local | GPS: 23.81030, 90.41250", "Local") == "Suspicious: erratic movement"
    assert incident_title("WEAPON DETECTED: blade (churi) (in hand) at Lobby", "Gate") == "Weapon detected: blade (churi) (in hand) at Lobby"
    assert incident_title("Robbery reported at Gulshan-2 market") == "Robbery reported at Gulshan-2 market"
    assert incident_title(None) == "" and incident_title("   ") == ""
