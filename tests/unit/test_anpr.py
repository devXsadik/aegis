"""ANPR: plate normalisation, plausibility filter, per-vehicle voting, stage wiring."""
from types import SimpleNamespace

import numpy as np

from core.analysis.anpr import (
    LicensePlateDatabase, LicensePlateRecognizer, PlateVoter, normalize_plate, plausible_plate,
)
from core.pipeline.base import FrameContext
from core.pipeline.stages.behavior import BehaviorStage


def test_normalize_strips_noise_and_maps_bengali_digits():
    assert normalize_plate(" dha-ka 12.3456 ") == "DHAKA123456"
    assert normalize_plate("ঢাকা মেট্রো-গ ১২-৩৪৫৬") == normalize_plate("ঢাকামেট্রোগ123456")
    assert normalize_plate(None) == ""


def test_plausible_plate_rejects_signage():
    assert plausible_plate("ABC1234")
    assert not plausible_plate("TOYOTA")            # no digit
    assert not plausible_plate("A1")                # too short
    assert not plausible_plate("A" * 12 + "1")      # too long


def test_recognizer_filters_low_confidence_and_implausible_reads():
    r = LicensePlateRecognizer()
    box = [(0, 0), (10, 0), (10, 5), (0, 5)]
    r._reader = SimpleNamespace(readtext=lambda roi: [
        (box, "abc-1234", 0.9), (box, "TOYOTA", 0.95), (box, "XYZ9999", 0.1)])
    assert [p["plate_number"] for p in r.detect_plates(None)] == ["ABC1234"]


def test_voter_needs_agreement_and_prunes():
    v = PlateVoter(window=5, min_votes=2)
    v.add("t1", "ABC1234")
    assert v.confirmed("t1") is None                # one read is not enough
    v.add("t1", "A8C1234")                          # OCR slip
    v.add("t1", None)                               # nothing read
    assert v.confirmed("t1") is None
    v.add("t1", "ABC1234")
    assert v.confirmed("t1") == "ABC1234"
    v.prune(set())
    assert v.confirmed("t1") is None


def test_watchlist_matches_regardless_of_formatting():
    db = LicensePlateDatabase(loader=lambda: {"abc 1234"})
    assert db.is_watchlisted("ABC-1234")
    assert not db.is_watchlisted("ABC1235")


class _FakeAnpr:
    def __init__(self, reads):
        self.reads, self.calls = list(reads), 0

    def detect_plates(self, roi):
        self.calls += 1
        text = self.reads.pop(0) if self.reads else None
        return [{"bbox": (10, 20, 60, 40), "plate_number": text, "confidence": 0.8}] if text else []


def _ctx(bbox=(100, 100, 300, 200), tid="7"):
    ctx = FrameContext(frame=np.zeros((480, 640, 3), dtype=np.uint8))
    ctx.vehicle_detections = [{"bbox": bbox, "score": 0.9, "class_id": 2, "class_name": "car"}]
    ctx.vehicle_tracks = [SimpleNamespace(track_id=tid, is_confirmed=lambda: True, to_ltrb=lambda: bbox)]
    return ctx


def _stage(anpr, watch=()):
    return BehaviorStage(anpr=anpr, plate_db=LicensePlateDatabase(loader=lambda: set(watch)), anpr_every_n=1)


def test_stage_publishes_plate_only_after_two_matching_reads_then_stops_ocr():
    anpr = _FakeAnpr(["ABC1234", "ABC1234"])
    stage = _stage(anpr, watch={"ABC1234"})
    first = stage.process(_ctx())
    assert first.plate_detections == [] and first.watchlisted_plates == []
    second = stage.process(_ctx())
    assert [p["plate_number"] for p in second.plate_detections] == ["ABC1234"]
    assert second.plate_detections[0]["bbox"] == (110, 120, 160, 140)
    assert len(second.watchlisted_plates) == 1
    moved = stage.process(_ctx(bbox=(200, 100, 400, 200)))                 # confirmed: no more OCR
    assert anpr.calls == 2
    assert moved.plate_detections[0]["bbox"] == (210, 120, 260, 140)       # box follows the vehicle


def test_stage_ignores_untracked_vehicles_and_forgets_departed_tracks():
    anpr = _FakeAnpr(["ABC1234"] * 4)
    stage = _stage(anpr)
    ctx = _ctx()
    ctx.vehicle_tracks = []
    assert stage.process(ctx).plate_detections == [] and anpr.calls == 0
    stage.process(_ctx())
    stage.process(_ctx())
    assert "7" in stage._plates
    stage.process(ctx)
    assert stage._plates == {}


# ——— fusion, two-line plates, fuzzy watchlist ———

from core.analysis.anpr import fuse_reads, two_line_candidates  # noqa: E402


def test_bangla_and_english_reads_of_one_plate_vote_together():
    v = PlateVoter(window=5, min_votes=2)
    v.add("t", "ঢাকা মেট্রো-গ ১২-৩৪৫৬")
    v.add("t", "DHAKA METRO GA 12-3456")
    assert v.confirmed("t") is not None


def test_ocr_slipping_on_a_different_digit_each_time_still_confirms():
    reads = ["DHAKA METRO GA 12-3456", "DHAKA METRO GA 12-3486", "DHAKA METRO GA 17-3456"]
    assert fuse_reads(reads) == ("DHAKA-METRO-GA-12-3456", 3)
    v = PlateVoter(window=5, min_votes=2, fuse_votes=3)
    for r in reads[:2]:
        v.add("t", r)
    assert v.confirmed("t") is None                 # two different reads: not yet
    v.add("t", reads[2])
    assert v.confirmed("t") == "DHAKA-METRO-GA-12-3456"
    v2 = PlateVoter(window=5, min_votes=2, fuse_votes=3)
    for r in ("ABC1234", "A8C1234", "ABC1Z34"):     # non-BD plates: same-length character vote
        v2.add("t", r)
    assert v2.confirmed("t") == "ABC1234"


def test_unrelated_reads_never_fuse_into_a_plate():
    v = PlateVoter(window=5, min_votes=2, fuse_votes=3)
    for r in ("DHAKA GA 11-1111", "DHAKA GA 22-2222", "DHAKA GA 33-3333"):
        v.add("t", r)
    assert v.confirmed("t") is None


def test_two_line_plate_is_joined_without_a_plate_detector():
    def box(x1, y1, x2, y2):
        return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    reads = [(box(40, 100, 160, 120), "DHAKA METRO GA", 0.7), (box(50, 124, 150, 146), "12-3456", 0.9),
             (box(0, 0, 80, 20), "TOYOTA", 0.95)]
    (cand,) = two_line_candidates(reads)
    assert normalize_plate(cand[0]) == "DHAKAMETROGA123456" and cand[2] == (40, 100, 160, 146)
    r = LicensePlateRecognizer()
    r._reader = SimpleNamespace(readtext=lambda roi: reads)
    plates = r.detect_plates(None)
    assert plates[0]["plate_number"] == "DHAKAMETROGA123456"           # the whole plate first
    assert all(p["plate_number"] != "123456" for p in plates)          # not the half again


def test_watchlist_match_exact_or_one_character_off():
    db = LicensePlateDatabase(loader=lambda: {"DHAKA-METRO-GA-12-3456"})
    assert db.match("ঢাকা মেট্রো-গ ১২-৩৪৫৬") == ("exact", "DHAKA-METRO-GA-12-3456")
    assert db.match("DHAKA METRO GA 12-3458") == ("fuzzy", "DHAKA-METRO-GA-12-3456")
    assert db.match("DHAKA METRO GA 99-9999") is None


def test_stage_flags_a_fuzzy_watchlist_read_as_possible():
    anpr = _FakeAnpr(["DHAKAMETROGA123458", "DHAKAMETROGA123458"])
    stage = _stage(anpr, watch={"DHAKA-METRO-GA-12-3456"})
    stage.process(_ctx())
    out = stage.process(_ctx())
    (w,) = out.watchlisted_plates
    assert w["match"] == "fuzzy" and w["listed"] == "DHAKA-METRO-GA-12-3456"


def test_a_whole_bangladeshi_plate_is_a_plausible_read():
    """Regression: full plates are 17-22 characters once normalised and were all dropped."""
    from core.analysis.bd_plate import canonical
    for text, want in (("ঢাকা মেট্রো-গ ১২-৩৪৫৬", "DHAKA-METRO-GA-12-3456"),
                       ("Dhaka Metro Ga 12-3456", "DHAKA-METRO-GA-12-3456"),
                       ("চট্টগ্রাম মেট্রো-খ ১১-২২৩৩", "CHATTOGRAM-METRO-KHA-11-2233")):
        n = normalize_plate(text)
        assert plausible_plate(n) and canonical(n) == want        # spaces gone, still the same plate
    assert not plausible_plate(normalize_plate("SALE 50% OFF TODAY 2024 CALL 0171234"))
    db = LicensePlateDatabase(loader=lambda: {"DHAKA-METRO-GA-12-3456"})
    assert db.is_watchlisted("DHAKAMETROGA123456")                 # English OCR read of a listed plate


def test_ocr_skips_far_vehicles_and_is_capped_per_frame():
    anpr = _FakeAnpr(["ABC1234"] * 10)
    stage = _stage(anpr)
    stage.anpr_min_vehicle_px = 80
    far = _ctx(bbox=(100, 100, 150, 130))                    # 50 px wide
    stage.process(far)
    assert anpr.calls == 0
    stage.anpr_max_reads = 1
    ctx = _ctx()
    ctx.vehicle_detections.append({"bbox": (400, 100, 600, 220), "score": 0.9, "class_id": 2, "class_name": "car"})
    ctx.vehicle_tracks.append(SimpleNamespace(track_id="8", is_confirmed=lambda: True, to_ltrb=lambda: (400, 100, 600, 220)))
    stage.process(ctx)
    assert anpr.calls == 1                                    # one read this frame: the bigger vehicle
    assert list(stage.plate_voter._reads) == ["8"]
