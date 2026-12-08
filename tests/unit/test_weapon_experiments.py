"""Weapon detector experiment tooling: metrics, sessions, dataset card, video confirmation sweep,
experiment registry and the custom model YAMLs."""
import argparse
import json
import zipfile
from pathlib import Path

import cv2
import numpy as np
import pytest

from training import build_weapon_dataset as bwd
from training import dataset_card, eval_video, experiments, weapon_sessions
from training import detection_metrics as dm
from training.train_detector import parse_overrides
from training.weapon_classes import CLASSES, WEAPON_KIND, kind_of


# ——— metrics ———

def test_perfect_predictions_score_one():
    gts = {"a": [("blade", 10, 10, 30, 20)], "b": [("firearm", 50, 50, 90, 80)], "n": []}
    preds = {"a": [("blade", 0.9, 10, 10, 30, 20)], "b": [("firearm", 0.8, 50, 50, 90, 80)]}
    r = dm.evaluate(gts, preds, CLASSES)
    assert r["mAP50"] == pytest.approx(1.0) and r["mAP50_95"] == pytest.approx(1.0)
    assert r["per_class"]["blunt"]["AP50"] is None            # no instances: left out of the mean
    assert r["at_conf"]["false_alarm_image_rate"] == 0.0


def test_a_confident_false_positive_and_a_miss_lower_ap():
    gts = {"a": [("blade", 0, 0, 10, 10)], "b": [("blade", 0, 0, 10, 10)]}
    preds = {"a": [("blade", 0.9, 50, 50, 60, 60), ("blade", 0.5, 0, 0, 10, 10)]}     # FP ranked first, b missed
    ap = dm.class_ap(gts, preds, "blade", 0.5)
    # PR points: (r=0, p=0), (r=.5, p=.5); envelope 0.5 up to recall .5, 0 after
    assert ap == pytest.approx(51 / 101 * 0.5, abs=1e-6)


def test_wrong_kind_is_a_miss_for_map_but_found_for_any_weapon_ap():
    gts = {"a": [("blade", 0, 0, 20, 20)]}
    preds = {"a": [("blunt", 0.9, 0, 0, 20, 20)]}
    r = dm.evaluate(gts, preds, CLASSES)
    assert r["mAP50"] == 0.0 and r["agnostic_AP50"] == pytest.approx(1.0)


def test_size_bins_and_recall_by_size():
    assert dm.size_bin((0, 0, 10, 10)) == "tiny <16px"
    assert dm.size_bin((0, 0, 20, 20)) == "small 16-32px"
    assert dm.size_bin((0, 0, 100, 100)) == "large >=64px"
    gts = {"a": [("blade", 0, 0, 10, 10), ("blade", 100, 100, 140, 140)]}
    preds = {"a": [("firearm", 0.9, 100, 100, 140, 140), ("blade", 0.2, 0, 0, 10, 10)]}
    r = dm.recall_by_size(gts, preds, conf=0.4)
    assert r["tiny <16px"]["recall"] == 0.0                   # its box is below the threshold
    assert r["medium 32-64px"]["recall"] == 1.0               # any kind counts for the alert


def test_false_alarm_image_rate_counts_weapon_free_images_with_a_box():
    gts = {"n1": [], "n2": [], "w": [("blade", 0, 0, 10, 10)]}
    preds = {"n1": [("blade", 0.7, 5, 5, 9, 9)], "n2": [("blade", 0.1, 5, 5, 9, 9)]}
    r = dm.operating_point(gts, preds, conf=0.4)
    assert r["false_alarm_image_rate"] == 0.5 and r["recall"] == 0.0 and r["false_positives"] == 1


def test_nms_keeps_one_box_per_object_and_class():
    boxes = [("blade", 0.9, 0, 0, 10, 10), ("blade", 0.8, 1, 1, 10, 10), ("firearm", 0.7, 0, 0, 10, 10)]
    assert dm.nms(boxes) == [boxes[0], boxes[2]]


# ——— class names ———

def test_training_class_map_agrees_with_the_alerts():
    from utils.alerts.notification_hub import WEAPON_KIND as HUB
    for name, kind in HUB.items():
        assert WEAPON_KIND[name] == kind
    assert [kind_of(n) for n in ("Ramda", "hand gun", "Iron-Rod", "person")] == [0, None, 2, None]
    assert kind_of("handgun") == 1


# ——— sessions ———

def _video(path: Path, frames):
    vw = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 10, (64, 48))
    for f in frames:
        vw.write(f)
    vw.release()


def test_extract_drops_still_frames_and_records_metadata(tmp_path):
    still = [np.full((48, 64, 3), 100, np.uint8)] * 20
    moving = [np.full((48, 64, 3), 10 * i, np.uint8) for i in range(20)]
    _video(tmp_path / "v.mp4", still + moving)
    info = weapon_sessions.extract(str(tmp_path / "v.mp4"), "s1", every_s=0.2, out_root=tmp_path / "own",
                                   meta={"camera": "cam1", "distance_m": 6.0})
    assert 5 <= info["frames"] <= 12                  # the still half gives one frame, the moving half all
    assert info["camera"] == "cam1"
    assert (tmp_path / "own" / "s1" / "needs_check.txt").exists()
    neg = weapon_sessions.extract(str(tmp_path / "v.mp4"), "n1", label="negative", out_root=tmp_path / "own")
    assert len(list((tmp_path / "own" / "n1" / "labels").glob("*.txt"))) == neg["frames"]
    assert not (tmp_path / "own" / "n1" / "needs_check.txt").exists()


def _session(root: Path, name: str, n: int = 3):
    d = root / name
    (d / "images").mkdir(parents=True)
    (d / "labels").mkdir()
    for i in range(n):
        cv2.imwrite(str(d / "images" / f"{name}_{i:06d}.jpg"), np.full((32, 32, 3), i * 40 + len(name), np.uint8))
    (d / "needs_check.txt").write_text("x")
    return d


def test_import_cvat_export_maps_names_and_marks_the_session_ready(tmp_path):
    d = _session(tmp_path / "own", "s1")
    z = tmp_path / "cvat.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("obj.names", "ramda\nperson\npistol\n")
        for i in range(3):
            f.writestr(f"obj_train_data/s1_{i:06d}.txt", "0 0.5 0.5 0.1 0.1\n1 0.2 0.2 0.3 0.6\n2 0.4 0.4 0.1 0.1\n")
    out = weapon_sessions.import_labels(str(d), str(z))
    assert out["ready"] and out["boxes"] == {"blade": 3, "firearm": 3} and out["classes_ignored"] == ["person"]
    assert (d / "labels" / "s1_000000.txt").read_text().splitlines() == ["0 0.5 0.5 0.1 0.1", "1 0.4 0.4 0.1 0.1"]
    assert not (d / "needs_check.txt").exists()


def test_import_roboflow_names_and_partial_labels_keep_needs_check(tmp_path):
    d = _session(tmp_path / "own", "s2")
    exp = tmp_path / "rf"
    (exp / "train" / "labels").mkdir(parents=True)
    (exp / "data.yaml").write_text("names: [knife, rod]\n")
    (exp / "train" / "labels" / "s2_000001_jpg.rf.0123abcd.txt").write_text("1 0.5 0.5 0.2 0.2\n")
    out = weapon_sessions.import_labels(str(d), str(exp))
    assert out["boxes"] == {"blunt": 1} and out["frames_without_label"] == 2 and not out["ready"]
    assert (d / "needs_check.txt").exists()


# ——— dataset build + card ———

def _real(root: Path):
    (root).mkdir(parents=True)
    (root / "data.yaml").write_text("names:\n  0: ramda\n  1: pistol\n")
    for s, seed in (("train", 1), ("val", 2), ("test", 3)):
        (root / "images" / s).mkdir(parents=True)
        (root / "labels" / s).mkdir(parents=True)
        cv2.imwrite(str(root / "images" / s / f"r{s}.jpg"), np.full((100, 200, 3), seed, np.uint8))
        (root / "labels" / s / f"r{s}.txt").write_text("0 0.5 0.5 0.1 0.1\n")


def _ready_session(root: Path, name: str, shade: int, label: str = "positive"):
    d = root / name
    (d / "images").mkdir(parents=True)
    (d / "labels").mkdir()
    for i in range(2):
        cv2.imwrite(str(d / "images" / f"{name}_{i}.jpg"), np.full((40, 40, 3), shade + i, np.uint8))
        (d / "labels" / f"{name}_{i}.txt").write_text("1 0.5 0.5 0.2 0.2\n")
    (d / "session.json").write_text(json.dumps({"label": label, "camera": "cam2", "light": "night", "distance_m": 8}))


def _ns(tmp_path, **kw):
    base = dict(out=str(tmp_path / "out"), real=str(tmp_path / "real"), own=str(tmp_path / "own"),
                negatives=str(tmp_path / "neg"), synthetic=str(tmp_path / "syn"), coco_negatives=False,
                include_unchecked=False, overwrite=True, sources="real,own,negatives,synthetic", split_file="")
    base.update(kw)
    return argparse.Namespace(**base)


def test_sources_split_file_and_synthetic_never_in_test(tmp_path):
    _real(tmp_path / "real")
    for i, n in enumerate(["a", "b", "c", "d"]):
        _ready_session(tmp_path / "own", n, 50 + 20 * i)
    syn = tmp_path / "syn"
    for s in ("train", "val", "test"):
        (syn / "images" / s).mkdir(parents=True)
        (syn / "labels" / s).mkdir(parents=True)
        cv2.imwrite(str(syn / "images" / s / f"syn_{s}.jpg"), np.full((30, 30, 3), 220 + len(s), np.uint8))
        (syn / "labels" / s / f"syn_{s}.txt").write_text("0 0.5 0.5 0.1 0.1\n")
    (tmp_path / "pins.yaml").write_text("a: test\n")
    stats = bwd.build(_ns(tmp_path, split_file=str(tmp_path / "pins.yaml")))
    assert stats["own_sessions"]["a"] == "test"
    assert stats["session_meta"]["a"]["camera"] == "cam2"
    out = tmp_path / "out"
    assert not list((out / "images" / "test").glob("syn__*")) and list((out / "images" / "train").glob("syn__*"))

    only = bwd.build(_ns(tmp_path, sources="real,synthetic"))
    assert not only["own_sessions"] and not list((out / "images").rglob("own_*"))
    with pytest.raises(SystemExit):
        bwd.build(_ns(tmp_path, sources="real,bogus"))
    (tmp_path / "bad.yaml").write_text("a: holdout\n")
    with pytest.raises(SystemExit):
        bwd.build(_ns(tmp_path, split_file=str(tmp_path / "bad.yaml")))


def test_dataset_card_counts_sizes_and_sessions(tmp_path):
    _real(tmp_path / "real")
    for i, n in enumerate(["a", "b", "c"]):
        _ready_session(tmp_path / "own", n, 60 + 30 * i)
    bwd.build(_ns(tmp_path, sources="real,own"))
    card = dataset_card.main([str(tmp_path / "out")])
    assert card["boxes"]["blade/train"] == 1
    assert sum(v for k, v in card["boxes"].items() if k.startswith("firearm/")) == 6
    assert card["size_bins"]["blade"] == {"tiny <16px": 3}               # 20 x 10 px → sqrt(area) 14 px
    md = (tmp_path / "out" / "DATASET_CARD.md").read_text()
    assert "| own |" in md and "cam2" in md and "Leak check: none" in md


# ——— video confirmation ———

def _frames(hits, fps=5):
    return [{"t": i / fps, "scores": [0.8] if h else []} for i, h in enumerate(hits)]


def test_simulate_needs_n_of_w_and_respects_cooldown():
    flicker = _frames([1, 0, 0, 0, 0, 0] * 10)                 # one hit every 6 frames
    assert eval_video.simulate(flicker, 0.5, 1, 1) != []        # 1/1 fires on noise
    assert eval_video.simulate(flicker, 0.5, 2, 3) == []        # 2/3 does not
    steady = _frames([1] * 400)                                  # 80 s of weapon
    alarms = eval_video.simulate(steady, 0.5, 4, 6, cooldown_s=30)
    assert alarms[0] == pytest.approx(0.6) and len(alarms) == 3          # t=0.6, then every 30 s
    assert eval_video.simulate(steady, 0.9, 1, 1) == []         # below conf


def test_score_rule_reports_false_alarms_per_hour_and_delay():
    clips = {
        "negative/n": {"frames": _frames([1, 0, 0] * 600), "duration": 360.0, "intervals": []},
        "positive/p": {"frames": _frames([0] * 25 + [1] * 50), "duration": 15.0, "intervals": [(5.0, 15.0)]},
    }
    loose = eval_video.score_rule(clips, 0.5, 1, 1, cooldown_s=30)
    strict = eval_video.score_rule(clips, 0.5, 4, 6, cooldown_s=30)
    assert loose["false_alarms_per_hour"] == pytest.approx(12 / 0.1)       # 12 alarms in 6 min
    assert strict["false_alarms_per_hour"] == 0.0
    assert strict["event_recall"] == 1.0 and strict["median_time_to_alert_s"] == pytest.approx(0.6)


# ——— runner ———

def test_overrides_are_typed():
    assert parse_overrides(["imgsz=960", "arch=yolov8s-p2-weapon.yaml", "mixup=0.1", "freeze=null"]) == {
        "imgsz": 960, "arch": "yolov8s-p2-weapon.yaml", "mixup": 0.1, "freeze": None}
    with pytest.raises(SystemExit):
        parse_overrides(["imgsz"])


def test_experiment_registry_is_complete_and_dry_runs(capsys):
    cfg = experiments.load()
    assert set(experiments.ORDER) == set(cfg["experiments"])
    for eid, e in cfg["experiments"].items():
        assert e["title"] and e["kind"] in ("zero_shot", "train", "inference", "video")
        if e["kind"] == "train":
            assert Path(experiments._abs(e["config"])).is_file()
    assert experiments.dataset_of(cfg, "E4") == experiments.dataset_of(cfg, "E3")
    assert cfg["experiments"]["E1"]["data"] == "datasets/weapons"
    experiments.main(["run", "all", "--dry-run", "--seeds", "13"])
    out = capsys.readouterr().out
    assert "--set arch=yolov8s-p2-weapon.yaml" in out and "[E6] seed 13: E4 model, mode tiles" in out


def test_custom_model_yamls_build():
    pytest.importorskip("ultralytics")
    from ultralytics import YOLO
    from training.models import arch_path, register_custom_modules
    register_custom_modules()
    p2 = YOLO(arch_path("yolov8s-p2-weapon.yaml")).model
    assert p2.model[-1].f == [18, 21, 24, 27] and p2.model[-1].nc == 3
    assert list(p2.model[-1].stride) == [4, 8, 16, 32]
    cbam = YOLO(arch_path("yolov8s-p2-cbam-weapon.yaml")).model
    assert [type(m).__name__ for m in cbam.model[28:32]] == ["CBAM"] * 4
    assert cbam.model[-1].f == [28, 29, 30, 31]
