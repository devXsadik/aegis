"""Unit tests for the contribution modules: plate reader, fight classifier pieces, face track
aggregation, tracking / calibration metrics, privacy blur, dataset converters. No model files,
no data/ or models/ folders: everything is built in the test."""

import json
import random
from pathlib import Path

import numpy as np
import pytest

cv2 = pytest.importorskip("cv2")


# ——— plate reader (P2) ———

def _onehot(n, i, hi=8.0):
    x = np.zeros((1, n), np.float32)
    x[0, i] = hi
    return x


def _digit_logits(digits, T=48):
    """CTC logits spelling `digits` with blanks between (and doubled frames, which must collapse)."""
    z = np.zeros((1, T, 11), np.float32)
    z[0, :, 0] = 8.0
    t = 2
    for d in digits:
        for _ in range(2):
            z[0, t] = 0
            z[0, t, int(d) + 1] = 8.0
            t += 1
        t += 2
    return z


def test_plate_decode_builds_canonical_text():
    from core.analysis.plate_reader import decode, default_vocab
    v = default_vocab()
    out = [_onehot(len(v["cities"]), v["cities"].index("DHAKA")), _onehot(2, 1),
           _onehot(len(v["classes"]), v["classes"].index("GA")), _digit_logits("123456")]
    text, conf, parts = decode(out, v)
    assert text == "DHAKA-METRO-GA-12-3456"
    assert conf > 0.9 and parts["digits"] == "123456"


def test_plate_decode_refuses_incomplete_numbers():
    from core.analysis.plate_reader import decode, default_vocab
    v = default_vocab()
    out = [_onehot(len(v["cities"]), 0), _onehot(2, 0), _onehot(len(v["classes"]), 0), _digit_logits("12345")]
    text, conf, _ = decode(out, v)
    assert text is None and conf == 0.0


def test_ctc_greedy_keeps_repeated_digit_split_by_blank():
    from core.analysis.plate_reader import ctc_greedy
    digits, _ = ctc_greedy(_digit_logits("112233")[0])
    assert digits == "112233"


def test_platenet_text_passes_the_plate_filters():
    from core.analysis.anpr import normalize_plate, plausible_plate
    from core.analysis.bd_plate import parse
    norm = normalize_plate("CHATTOGRAM-METRO-KHA-11-2233")
    assert plausible_plate(norm)
    assert parse(norm).canonical == "CHATTOGRAM-METRO-KHA-11-2233"


def test_recognizer_uses_platenet_before_easyocr():
    from core.analysis.anpr import LicensePlateRecognizer

    class Det:
        def detect(self, roi):
            return [((10, 10, 90, 50), 0.9)]

    class Reader:
        min_conf = 0.5

        def read(self, crop):
            return "DHAKA-METRO-GA-12-3456", 0.8

    r = LicensePlateRecognizer(plate_detector=Det(), plate_reader=Reader())
    r._reader = object()            # EasyOCR must not be touched
    plates = r.detect_plates(np.zeros((100, 120, 3), np.uint8))
    assert plates[0]["plate_number"] == "DHAKAMETROGA123456" and plates[0]["reader"] == "platenet"


def test_synthetic_plate_fields_and_lines():
    from core.analysis.bd_plate import parse
    from training.synth_plates import canonical, plate_lines, random_plate
    rng = random.Random(3)
    for _ in range(50):
        p = random_plate(rng)
        top, bottom = plate_lines(p)
        assert parse(f"{top} {bottom}").canonical == canonical(p)


def test_synthetic_plate_render_and_degrade_shapes():
    pytest.importorskip("PIL")
    from training.synth_plates import degrade, find_fonts, random_plate, render
    fonts = find_fonts()
    if not fonts:
        pytest.skip("no Bangla font on this machine")
    rng = random.Random(1)
    img = render(random_plate(rng), fonts[0], rng)
    assert img.shape[:2] == (200, 440)
    out = degrade(img, rng)
    assert out.ndim == 3 and 20 <= out.shape[0] <= 80


def test_plate_rows_parse_free_text_labels(tmp_path):
    from core.analysis.plate_reader import default_vocab
    from training.train_plate_ocr import read_rows
    (tmp_path / "labels.csv").write_text("file,text\na.png,ঢাকা মেট্রো-গ ১২-৩৪৫৬\nb.png,no plate\n", encoding="utf-8")
    rows = read_rows(tmp_path, default_vocab())
    assert len(rows) == 1 and rows[0]["text"] == "DHAKA-METRO-GA-12-3456" and rows[0]["digits"] == "123456"


def test_platenet_trains_and_exports(tmp_path):
    torch = pytest.importorskip("torch")
    pytest.importorskip("onnxruntime")
    from core.analysis.plate_reader import PlateNetReader, default_vocab
    from training.train_plate_ocr import build_model, export_onnx, loss_fn
    v = default_vocab()
    m = build_model(len(v["cities"]), len(v["classes"]))
    x = torch.rand(2, 1, 96, 192)
    out = m(x)
    assert out[3].shape == (2, 48, 11)
    loss = loss_fn(out, torch.tensor([0, -100]), torch.tensor([1, 0]), torch.tensor([3, 4]),
                   torch.tensor([[2, 3, 4, 5, 6, 7], [1, 1, 2, 2, 3, 3]]))
    loss.backward()
    diff = export_onnx(m, tmp_path / "plate_reader.onnx", v)
    assert diff < 1e-3
    text, conf = PlateNetReader(tmp_path / "plate_reader.onnx").read(np.zeros((40, 90, 3), np.uint8))
    assert conf >= 0.0                        # untrained: any answer, but it runs end to end


def test_levenshtein_and_cer():
    from training.train_plate_ocr import cer, levenshtein
    assert levenshtein("kitten", "sitting") == 3
    assert cer(None, "ABCD") == 1.0 and cer("ABCD", "ABCD") == 0.0


# ——— fight (A1, A2) ———

def test_make_clip_matches_recognizer_clip():
    from core.analysis.action import ActionRecognizer, make_clip
    body = np.stack([np.full(17, 100.0), np.linspace(100, 220, 17), np.full(17, 0.9)], 1).astype(np.float32)
    hist = [(t * 0.1, {1: body + [t, 0, 0], 2: body + [60, 0, 0]}) for t in range(30)]
    r = ActionRecognizer(model_path=Path("/nonexistent.onnx"))
    r._history.extend(hist)
    a = r._clip(1, (480, 640))
    b = make_clip(hist, 1, (480, 640))
    assert a.shape == (1, 2, 100, 17, 3) and np.array_equal(a, b)
    assert b[0, 1].any()                       # the nearby person fills the second slot


def test_fight_labels_and_splits():
    from training.train_fight import label_of, split_of
    assert label_of(Path("RWF-2000/train/Fight/a.avi")) == 1
    assert label_of(Path("RWF-2000/train/NonFight/a.avi")) == 0
    assert label_of(Path("SCFD/noFight/x.mp4")) == 0
    assert label_of(Path("other/x.mp4")) is None
    assert split_of(Path("RWF-2000/val/Fight/a.avi"), 0.2) == "val"
    assert split_of(Path("x/y.mp4"), 0.2) == split_of(Path("x/y.mp4"), 0.2)


def test_fight_augment_keeps_shape_and_absent_people():
    from training.train_fight import augment
    x = np.zeros((2, 100, 17, 3), np.float32)
    x[0, :, :, :2] = np.random.default_rng(0).uniform(-0.5, 0.5, (100, 17, 2))
    x[0, :, :, 2] = 0.9
    y = augment(x, np.random.default_rng(1))
    assert y.shape == x.shape and not y[1].any()


def test_fight_windows_build_clips():
    from training.train_fight import windows
    frames = [(t * 0.1, {1: np.full((17, 3), 100.0 + t, np.float32), 2: np.full((17, 3), 130.0, np.float32)}, {})
              for t in range(60)]
    clips = windows({"frames": frames, "shape": (480, 640)}, need_partner=True)
    assert clips and clips[0].shape == (2, 100, 17, 3)


def test_binary_metrics_and_votes():
    from training.train_fight import binary_metrics, video_scores
    m = binary_metrics([1, 1, 0, 0], [1, 0, 0, 1], [0.9, 0.4, 0.1, 0.6])
    assert m["precision"] == 0.5 and m["recall"] == 0.5 and 0 <= m["auc"] <= 1
    vs = video_scores(np.array([0.9, 0.8, 0.2, 0.75]), np.array([0, 0, 1, 1]), conf=0.7, votes=2)
    assert vs[0][1] == 1 and vs[1][1] == 0


def test_fight_config_falls_back_to_heuristic_without_model(tmp_path):
    from core.analysis.fight import FightDetector
    det = FightDetector.from_config({"enabled": True, "method": "stgcn", "model": str(tmp_path / "none.onnx")})
    assert type(det) is FightDetector
    assert FightDetector.from_config({"enabled": False}) is None


# ——— face tracks (F1) ———

def test_track_aggregator_names_track_from_best_faces():
    from core.recognition.track_aggregate import TrackAggregator, face_quality
    rng = np.random.default_rng(0)
    alice, bob = rng.normal(size=128), rng.normal(size=128)
    gallery = np.stack([alice / np.linalg.norm(alice), bob / np.linalg.norm(bob)])
    agg = TrackAggregator(top_k=3, threshold=0.5)
    for _ in range(4):                                  # blurry reads: mostly noise, low quality
        agg.add("t", rng.normal(size=128), 0.06)
    assert agg.identify("t", gallery, ["alice", "bob"]) is None
    for _ in range(3):                                  # good reads push the noise out of the top-k
        agg.add("t", alice + rng.normal(scale=0.3, size=128), face_quality(90, 200, 5))
    assert agg.identify("t", gallery, ["alice", "bob"])[0] == "alice"
    agg.prune(set())
    assert agg.template("t") is None


def test_face_quality_bounds():
    from core.recognition.track_aggregate import face_quality
    assert face_quality(200, 500, 0) == 1.0
    assert face_quality(20, 500, 0) < face_quality(60, 500, 0)
    assert face_quality(80, 180, 90) == 0.0


def test_adaface_falls_back_to_sface_when_missing(monkeypatch, tmp_path):
    from core.recognition import embedder as E
    monkeypatch.setattr(E.AdaFaceEmbedder.__init__, "__defaults__", (tmp_path / "missing.onnx",))
    assert isinstance(E.by_name("adaface"), E.SFaceEmbedder)


# ——— tracking metrics (R2) ———

def test_mot_metrics_perfect_and_switch():
    from training.eval_tracking import mot_metrics
    gt = {f: {"a": (0, 0, 10, 10), "b": (50, 50, 60, 60)} for f in range(1, 5)}
    perfect = mot_metrics(gt, {f: {"1": (0, 0, 10, 10), "2": (50, 50, 60, 60)} for f in range(1, 5)})
    assert perfect["MOTA"] == 1.0 and perfect["IDF1"] == 1.0 and perfect["id_switches"] == 0
    swapped = {f: ({"1": (0, 0, 10, 10)} if f < 3 else {"3": (0, 0, 10, 10)}) | {"2": (50, 50, 60, 60)} for f in range(1, 5)}
    m = mot_metrics(gt, swapped)
    assert m["id_switches"] == 1 and m["IDF1"] < 1.0


def test_read_gt_mot_format(tmp_path):
    from training.eval_tracking import read_gt
    p = tmp_path / "gt.txt"
    p.write_text("1,7,10,20,30,40,1,1,1\n1,8,0,0,5,5,0,1,1\n")
    gt = read_gt(p)
    assert gt[1] == {"7": (10.0, 20.0, 40.0, 60.0)}


# ——— alert chain ———

def test_alert_chain_levels_cut_a_still_false_weapon():
    from training.eval_alert_chain import alarms
    # A weapon-looking box hanging on a wall (no person) every frame for 60 s at 5 fps.
    frames = [{"t": i / 5, "shape": [720, 1280], "tracks": {}, "poses": {},
               "weapons": [{"class_name": "blade", "score": 0.6, "bbox": [100, 100, 130, 160]}]} for i in range(300)]
    raw = alarms(frames, 0, 0.4, {}, cooldown_s=30)
    full = alarms(frames, 4, 0.4, {}, cooldown_s=30)
    assert len(raw) == 2                      # every 30 s
    assert full == []                         # unheld, under unheld_min_score 0.65: never counts


# ——— calibration ———

def test_temperature_fit_and_ece():
    from training.calibration import apply_temperature, ece, fit_temperature
    rng = np.random.default_rng(0)
    true_p = rng.uniform(0.05, 0.95, 4000)
    correct = rng.random(4000) < true_p
    overconfident = apply_temperature(true_p, 0.5)      # sharpened scores
    T = fit_temperature(overconfident, correct)
    assert 1.5 < T < 2.6
    assert ece(apply_temperature(overconfident, T), correct)[0] < ece(overconfident, correct)[0]


def test_weapon_detector_temperature_round_trip():
    from core.detectors.weapon_detector import WeaponDetector
    d = WeaponDetector.__new__(WeaponDetector)
    d.conf_threshold, d.score_temperature = 0.4, 2.0
    raw = d._raw_threshold()
    assert abs(d._scale(raw) - 0.4) < 1e-6
    d.score_temperature = 1.0
    assert d._scale(0.37) == 0.37 and d._raw_threshold() == 0.4


# ——— privacy ———

def test_pixelate_and_keep_subjects():
    from utils.privacy import blur_bystanders, pixelate, subject_boxes
    img = np.random.default_rng(0).integers(0, 255, (100, 200, 3), dtype=np.uint8)
    before = img.copy()
    n = blur_bystanders(img, keep=[(0, 0, 100, 100)], faces=[(10, 10, 40, 40), (130, 20, 170, 60)])
    assert n == 1
    assert np.array_equal(img[10:40, 10:40], before[10:40, 10:40])          # the subject's face stays
    assert len(np.unique(img[14:66, 124:176].reshape(-1, 3), axis=0)) <= 36  # 6 x 6 mosaic
    pixelate(img, (0, 0, 1, 1))                                              # tiny box: no crash

    class T:
        def __init__(self, tid, box):
            self.track_id, self._b = tid, box

        def to_ltrb(self):
            return self._b

    class Ctx:
        tracks = [T("1", (0, 0, 10, 10)), T("2", (20, 20, 40, 40))]
        criminal_ids = {"2"}
        armed_criminals = {}
        tracked = {}
    assert subject_boxes(Ctx(), 0.5) == [(10.0, 10.0, 20.0, 20.0)]


def test_privacy_mode_env(monkeypatch):
    from utils.privacy import mode
    monkeypatch.setenv("PRIVACY_BLUR", "STREAM")
    assert mode() == "stream"
    monkeypatch.setenv("PRIVACY_BLUR", "bogus")
    assert mode() == "off"


# ——— datasets ———

def test_bd_vehicle_voc_conversion(tmp_path):
    from training.convert_bd_vehicles import CLASSES, convert
    src = tmp_path / "DhakaAI"
    src.mkdir()
    cv2.imwrite(str(src / "a.jpg"), np.zeros((100, 200, 3), np.uint8))
    (src / "a.xml").write_text(
        "<annotation><filename>a.jpg</filename><size><width>200</width><height>100</height></size>"
        "<object><name>three wheelers -CNG-</name><bndbox><xmin>10</xmin><ymin>10</ymin><xmax>50</xmax><ymax>60</ymax></bndbox></object>"
        "<object><name>wheelbarrow</name><bndbox><xmin>1</xmin><ymin>1</ymin><xmax>9</xmax><ymax>9</ymax></bndbox></object>"
        "</annotation>")
    res = convert([str(src)], tmp_path / "out")
    assert res["boxes_per_class"] == {"cng": 1} and res["skipped_classes"] == {"wheelbarrow": 1}
    label = next((tmp_path / "out" / "labels").rglob("*.txt")).read_text().split()
    assert int(label[0]) == CLASSES.index("cng") and abs(float(label[1]) - 0.15) < 1e-6


def test_lowlight_darkens_and_keeps_shape():
    from training.lowlight import brightness, darken
    img = np.full((60, 80, 3), 180, np.uint8)
    out = darken(img, random.Random(0))
    assert out.shape == img.shape and brightness(out) < brightness(img)


def test_distill_merge_keeps_gt_and_adds_new_teacher_boxes():
    from training.distill_detector import merge_labels
    gt = [(0, 0.5, 0.5, 0.2, 0.2)]
    teacher = [(0, 0.51, 0.5, 0.2, 0.2, 0.9),    # same object: not added twice
               (1, 0.1, 0.1, 0.05, 0.05, 0.8),   # new, confident: added
               (2, 0.8, 0.8, 0.05, 0.05, 0.3)]   # new, unsure: dropped
    out = merge_labels(gt, teacher, conf=0.6)
    assert out == [gt[0], (1, 0.1, 0.1, 0.05, 0.05)]


def test_reid_market_scan(tmp_path):
    from training.train_reid import scan
    for folder, names in (("bounding_box_train", ["0002_c1s1_0001_00.jpg", "0000_c1s1_0002_00.jpg"]),
                          ("query", ["0005_c2s1_0003_00.jpg"]), ("bounding_box_test", ["-1_c1s1_0004_00.jpg", "0005_c3s1_0005_00.jpg"])):
        (tmp_path / folder).mkdir()
        for n in names:
            (tmp_path / folder / n).write_bytes(b"")
    data = scan(tmp_path, "market")
    assert [(i, c) for _, i, c in data["train"]] == [("2", "1")]
    assert [(i, c) for _, i, c in data["query"]] == [("5", "2")]
    assert [(i, c) for _, i, c in data["gallery"]] == [("5", "3")]


def test_quantize_reader_iterates():
    from scripts.quantize_models import Reader
    r = Reader("x", [np.zeros(1), np.ones(1)])
    assert r.get_next()["x"][0] == 0 and r.get_next()["x"][0] == 1 and r.get_next() is None


def test_plate_eval_scores_canonical_forms():
    from training.eval_plates import canon, score
    assert canon("ঢাকা মেট্রো-গ ১২-৩৪৫৬") == canon("Dhaka Metro Ga 12-3456")
    s = score([canon("DHAKA METRO GA 12-3456"), None], [canon("DHAKA METRO GA 12-3456")] * 2)
    assert s["exact_plate"] == 0.5 and s["no_read"] == 0.5
    json.dumps(s)


def test_eval_detector_leaves_out_images_the_model_trained_on(tmp_path):
    from training.eval_detector import drop_seen, file_hashes
    train, test = tmp_path / "train", tmp_path / "test"
    train.mkdir(), test.mkdir()
    (train / "a.jpg").write_bytes(b"same picture")
    (test / "renamed.jpg").write_bytes(b"same picture")
    (test / "new.jpg").write_bytes(b"other picture")
    items = [(test / "renamed.jpg", []), (test / "new.jpg", [])]
    kept, dropped = drop_seen(items, file_hashes([train]))
    assert dropped == 1 and [p.name for p, _ in kept] == ["new.jpg"]
