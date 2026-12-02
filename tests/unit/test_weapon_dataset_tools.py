"""scripts/capture_weapon_frames.py + training/build_weapon_dataset.py: own-camera frames into a
3-class set whose split cannot leak (a whole session in one split)."""
import argparse
import importlib.util
import json
from pathlib import Path

import cv2
import numpy as np

from training import build_weapon_dataset as bwd

ROOT = Path(__file__).resolve().parents[2]


def _capture_module():
    spec = importlib.util.spec_from_file_location("capture_weapon_frames", ROOT / "scripts" / "capture_weapon_frames.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _img(path: Path, seed: int):
    path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(path), np.full((32, 32, 3), seed % 255, np.uint8))


def test_capture_helpers_map_classes_and_write_yolo_boxes():
    cap = _capture_module()
    assert [cap.class_of(n) for n in ("churi", "knife", "pistol", "rod", "phone")] == [0, 0, 1, 2, None]
    assert cap.yolo_line(1, (10, 20, 30, 60), 100, 200) == "1 0.200000 0.200000 0.200000 0.200000"
    assert cap.yolo_line(0, (90, 190, 120, 230), 100, 200).split()[3] == "0.100000"     # clipped to the frame


def test_sessions_never_straddle_splits():
    names = [f"s{i}" for i in range(8)]
    splits = [bwd.session_split(n, i, len(names)) for i, n in enumerate(names)]
    assert splits.count("test") >= 1 and splits.count("val") >= 1 and splits.count("train") >= 4
    assert [bwd.session_split("a", i, 2) for i in range(2)] == ["train", "train"]       # too few: all train


def test_build_merges_sources_into_three_classes(tmp_path):
    real = tmp_path / "real"
    (real / "data.yaml").parent.mkdir(parents=True)
    (real / "data.yaml").write_text("names:\n  0: ramda\n  1: pistol\n  2: rod\n")
    for s, (cls, seed) in {"train": (0, 1), "val": (1, 2), "test": (2, 3)}.items():
        _img(real / "images" / s / f"w{s}.jpg", seed)
        (real / "labels" / s).mkdir(parents=True)
        (real / "labels" / s / f"w{s}.txt").write_text(f"{cls} 0.5 0.5 0.2 0.2\n")
    own = tmp_path / "own"
    for i in range(4):
        d = own / f"sess{i}"
        for k in range(3):
            _img(d / "images" / f"sess{i}_{k}.jpg", 10 + i * 10 + k)
            (d / "labels").mkdir(parents=True, exist_ok=True)
            (d / "labels" / f"sess{i}_{k}.txt").write_text("0 0.5 0.5 0.1 0.3\n")
    (own / "sess3" / "needs_check.txt").write_text("sess3_0\n")         # unchecked: left out
    neg = tmp_path / "neg"
    _img(neg / "images" / "train" / "cap1.jpg", 200)
    _img(neg / "images" / "train" / "000000000009.jpg", 201)             # COCO: only with --coco-negatives
    (neg / "labels" / "train").mkdir(parents=True)
    (neg / "labels" / "train" / "cap1.txt").write_text("")
    _img(neg / "images" / "test" / "dup.jpg", 1)                         # same bytes as real/train: once

    stats = bwd.build(argparse.Namespace(out=str(tmp_path / "out"), real=str(real), own=str(own), negatives=str(neg),
                                         synthetic="", coco_negatives=False, include_unchecked=False, overwrite=False))
    out = tmp_path / "out"
    assert (out / "labels" / "val" / "real__wval.txt").read_text().split()[0] == "1"       # pistol → firearm
    assert (out / "labels" / "test" / "real__wtest.txt").read_text().split()[0] == "2"     # rod → blunt
    assert "sess3" not in stats["own_sessions"] and any("sess3" in n for n in stats["notes"])
    for name, split in stats["own_sessions"].items():               # every frame of a session in its one split
        assert len(list((out / "images" / split).glob(f"own_{name}__*"))) == 3
    assert stats["images"].get("negative/train") == 1 and not list(out.rglob("neg__000000000009*"))
    assert not list(out.rglob("neg__dup*"))
    assert all(v["also_in_train"] == 0 for v in stats["leaks"].values())
    assert "names:\n  0: blade\n  1: firearm\n  2: blunt" in (out / "data.yaml").read_text()
    assert json.loads((out / "stats.json").read_text())["own_sessions"] == stats["own_sessions"]
