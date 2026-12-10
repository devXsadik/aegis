"""EmbedMatcher: the ArcFace-family watchlist matcher used live with `face_matcher: embedder`."""

import numpy as np

from core.recognition import embed_matcher as mod
from core.recognition.embed_matcher import EmbedMatcher


class FakeEmbedder:
    name, dim = "fake-emb", 3

    def __init__(self, vecs):
        self.vecs = list(vecs)

    def available(self):
        return True

    def embed(self, bgr, row):
        v = np.asarray(self.vecs.pop(0), np.float32)
        return v / np.linalg.norm(v)


def _patch_face(monkeypatch, quality=0.8):
    row = np.array([10, 10, 60, 60] + [0] * 10 + [0.9], np.float32)
    monkeypatch.setattr(mod.face_detect, "yunet_rows", lambda bgr: np.array([row]))
    monkeypatch.setattr(mod.quality, "check", lambda crop, row: (True, 0.5, []))
    monkeypatch.setattr(mod, "face_quality", lambda px, sharp, yaw: quality)


GALLERY = ([np.array([1, 0, 0], np.float32), np.array([0, 1, 0], np.float32)], ["alice", "bob"])
ROI = np.zeros((120, 100, 3), np.uint8)


def test_names_a_close_face_and_rejects_a_stranger(monkeypatch):
    _patch_face(monkeypatch)
    loaded = []
    m = EmbedMatcher(FakeEmbedder([[1, 0.1, 0], [0.5, 0.5, 0.7]]),
                     lambda name: loaded.append(name) or GALLERY, threshold=0.5)
    hit = m.recognize_detail(ROI)
    assert hit["name"] == "alice" and hit["distance"] < 0.1 and loaded == ["fake-emb"]
    assert m.recognize_detail(ROI) is None                  # 0.5 to both: below threshold / no margin


def test_too_close_to_two_people_is_no_match(monkeypatch):
    _patch_face(monkeypatch)
    m = EmbedMatcher(FakeEmbedder([[1, 0.95, 0]]), lambda n: GALLERY, threshold=0.5, min_margin=0.05)
    assert m.recognize_detail(ROI) is None


def test_no_face_or_empty_gallery_is_none(monkeypatch):
    monkeypatch.setattr(mod.face_detect, "yunet_rows", lambda bgr: np.zeros((0, 15), np.float32))
    m = EmbedMatcher(FakeEmbedder([]), lambda n: GALLERY)
    assert m.recognize_detail(ROI) is None
    _patch_face(monkeypatch)
    m2 = EmbedMatcher(FakeEmbedder([[1, 0, 0]]), lambda n: ([], []))
    assert m2.recognize_detail(ROI) is None


def test_track_aggregation_pools_reads_per_track(monkeypatch):
    _patch_face(monkeypatch)
    # alone each read is too weak (cos ~0.45 to alice); pooled they agree on alice
    reads = [[1, 0.3, 2], [1, -0.3, 2], [1, 0.3, -2], [1, -0.3, -2]]
    gallery = GALLERY
    single = EmbedMatcher(FakeEmbedder(reads), lambda n: gallery, threshold=0.5)
    assert all(single.recognize_detail(ROI, source="t1") is None for _ in reads)
    pooled = EmbedMatcher(FakeEmbedder(reads), lambda n: gallery, threshold=0.5, aggregate=True)
    out = [pooled.recognize_detail(ROI, source="t1") for _ in reads]
    assert out[-1] is not None and out[-1]["name"] == "alice"
    pooled.forget(["t1"])
    assert pooled.aggregator.template("t1") is None


def test_confidence_scale_matches_dlib_matcher():
    m = EmbedMatcher(FakeEmbedder([]), lambda n: GALLERY, threshold=0.5)
    assert m.tolerance == 0.5
    assert m.confidence(0.0, m.tolerance) == 1.0 and m.confidence(0.5, m.tolerance) == 0.5


def test_factory_picks_embedder_only_when_asked_and_installed(monkeypatch):
    from core.app import factory
    from core.recognition import embedder

    class Store:
        load_face_encodings = staticmethod(lambda: ([], []))
        load_face_embeddings = staticmethod(lambda name: ([], []))

    monkeypatch.setattr(factory, "_SHARED", {})
    monkeypatch.setattr(embedder, "get", lambda: FakeEmbedder([]))
    assert isinstance(factory._face_matcher({"face_matcher": "embedder"}, 0.45, Store), EmbedMatcher)
    assert not isinstance(factory._face_matcher({}, 0.45, Store), EmbedMatcher)

    class Missing(FakeEmbedder):
        def available(self):
            return False
    monkeypatch.setattr(factory, "_SHARED", {})
    monkeypatch.setattr(embedder, "get", lambda: Missing([]))
    assert not isinstance(factory._face_matcher({"face_matcher": "embedder"}, 0.45, Store), EmbedMatcher)
