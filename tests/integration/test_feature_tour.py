"""scripts/seed_feature_tour.py keeps working: paths on the map, one incident per subject,
associates held for review, nothing left behind by --reset."""
from backend.db.database import SessionLocal, init_db
from backend.models.alert import Alert
from backend.models.camera import Camera
from backend.services.tracking import recent_paths


def test_tour_seeds_every_path_and_resets_cleanly(monkeypatch):
    from scripts import seed_feature_tour as tour
    for k in ("ALERTS_ENABLED", "WEB_PUSH_ENABLED", "ALERT_DEDUPE_SECONDS"):
        monkeypatch.setenv(k, "x")
    tour.quiet_outside_channels(env=__import__("os").environ)     # monkeypatch restores them afterwards
    init_db()
    db = SessionLocal()
    try:
        tour.reset(db)
        tour.seed_base(db, "tour-test-password")
        story = tour.seed_story(db)
        tour.seed_background(db)
        paths = {p["label"]: p for p in recent_paths(db, hours=2) if p["trail"] and p["trail"][0]["camera_id"].startswith("tour_")}
        assert [s["camera_id"] for s in paths["Rakib Hasan"]["trail"]] == \
            ["tour_gate", "tour_lobby", "tour_corridor", "tour_parking"]
        assert paths["Rakib Hasan"]["incident_id"] == story["subject"]["incident_id"]
        assert [s["camera_id"] for s in paths["Associate of Rakib Hasan"]["trail"]] == ["tour_corridor", "tour_exit_east"]
        assert len(paths["Armed person (churi)"]["trail"]) == 2
        assert len(paths["ঢাকা মেট্রো-ঘ ১৫-৭৭৩১"]["trail"]) == 3
        assert db.get(Alert, story["associate"]["alert_id"]).review_status == "pending"
        assert tour.reset(db) > 0
        assert db.query(Camera).filter(Camera.camera_id.like("tour_%")).count() == 0
        assert db.query(Alert).filter(Alert.camera_id.like("tour_%")).count() == 0
    finally:
        db.close()
