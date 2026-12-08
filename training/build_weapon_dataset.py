#!/usr/bin/env python3
"""Build the weapon training set: 3 classes, own-camera frames, negatives, and a split that cannot leak.

    python -m training.build_weapon_dataset                       # → datasets/weapons_v2
    python -m training.train_detector --data datasets/weapons_v2 \
        --config training/configs/weapon_v2.yaml --install models/weapon_yolo_v2.pt
    # then compare on the held-out test split before switching config.yaml weapon_model

Sources (each optional, missing ones are skipped):
  real        datasets/weapons             labelled photos, 10 BD classes → blade / firearm / blunt,
                                           their own train / val / test split kept
  own         datasets/weapons_own/<s>/    scripts/capture_weapon_frames.py sessions. A WHOLE session
                                           goes to one split (consecutive frames are near-identical:
                                           split frame by frame, the test score is memory again).
                                           Sessions still listing needs_check.txt are skipped.
  negatives   datasets/weapons_neg         its empty-label images (own webcam stills, office scenes);
                                           COCO photos (000000*) only with --coco-negatives (COCO has
                                           unlabelled kitchen knives: they would teach "a knife is not a weapon")
  synthetic   datasets/weapons_cctv        with --synthetic: composites at CCTV distance (already 3-class;
                                           its real_* copies are skipped, they come from `real`)

Experiments (training/experiments.py) build variants of this set with --sources, e.g. E2 uses
`--sources real,synthetic`. Synthetic frames never go to the test split: the test score is always on
real photos and real footage. `--split-file splits.yaml` pins chosen sessions to a split
(`night_cam2_s07: test`), so the test set can be a different camera / day than training.

Why 3 classes: ~13 photos per BD class cannot teach ramda vs chapati; the alert needs the kind
(blade / firearm / blunt), not the local name.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLASSES = ["blade", "firearm", "blunt"]
KIND_ID = {k: i for i, k in enumerate(CLASSES)}
SPLITS = ("train", "val", "test")
IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def kind_of(name: str):
    from training.weapon_classes import kind_of as _kind
    return _kind(name)


def read_names(data_yaml: Path) -> dict:
    import yaml
    names = (yaml.safe_load(data_yaml.read_text()) or {}).get("names") or {}
    return dict(enumerate(names)) if isinstance(names, list) else {int(k): v for k, v in names.items()}


def remap(label: Path, mapping: dict) -> list:
    """YOLO lines with class ids mapped (lines of unmapped classes dropped)."""
    out = []
    if label.is_file():
        for line in label.read_text().splitlines():
            parts = line.split()
            if len(parts) == 5 and mapping.get(int(float(parts[0]))) is not None:
                out.append(" ".join([str(mapping[int(float(parts[0]))]), *parts[1:]]))
    return out


def images(folder: Path) -> list:
    return sorted(p for p in folder.iterdir() if p.suffix.lower() in IMG_EXT) if folder.is_dir() else []


def load_split_file(path: str) -> dict:
    """{session: split} from a YAML file; every value must be train / val / test."""
    if not path:
        return {}
    import yaml
    pins = yaml.safe_load(Path(path).read_text()) or {}
    bad = {k: v for k, v in pins.items() if v not in SPLITS}
    if bad:
        raise SystemExit(f"{path}: split must be one of {SPLITS}, got {bad}")
    return {str(k): v for k, v in pins.items()}


def session_split(name: str, index: int, total: int) -> str:
    """Whole sessions to one split. With 3+ sessions at least one each goes to val and test;
    with fewer everything trains (and the summary says no own-camera hold-out exists)."""
    if total < 3:
        return "train"
    order = index % 7
    return "test" if order == 6 or index == total - 1 else "val" if order == 5 or index == total - 2 else "train"


class Writer:
    def __init__(self, out: Path):
        self.out = out
        self.count = Counter()
        self.boxes = Counter()
        self.seen = set()
        for s in SPLITS:
            (out / "images" / s).mkdir(parents=True, exist_ok=True)
            (out / "labels" / s).mkdir(parents=True, exist_ok=True)

    def add(self, src: Path, split: str, lines: list, tag: str, prefix: str) -> bool:
        digest = hashlib.sha1(src.read_bytes()).hexdigest()
        if digest in self.seen:                         # the same picture from two sources: once
            return False
        self.seen.add(digest)
        name = f"{prefix}__{src.stem}"
        shutil.copyfile(src, self.out / "images" / split / f"{name}{src.suffix.lower()}")
        (self.out / "labels" / split / f"{name}.txt").write_text("\n".join(lines) + ("\n" if lines else ""))
        self.count[(tag, split)] += 1
        for line in lines:
            self.boxes[(CLASSES[int(line.split()[0])], split)] += 1
        return True


def build(args) -> dict:
    out = Path(args.out)
    if out.exists():
        if not args.overwrite:
            raise SystemExit(f"{out} exists: pass --overwrite to rebuild it")
        shutil.rmtree(out)
    w = Writer(out)
    notes = []
    sources = {s.strip() for s in (getattr(args, "sources", "") or "real,own,negatives,synthetic").split(",") if s.strip()}
    unknown = sources - {"real", "own", "negatives", "synthetic"}
    if unknown:
        raise SystemExit(f"unknown --sources {sorted(unknown)}")
    pins = load_split_file(getattr(args, "split_file", ""))

    real = Path(args.real)
    if "real" in sources and (real / "data.yaml").is_file():
        mapping = {i: kind_of(n) for i, n in read_names(real / "data.yaml").items()}
        for s in SPLITS:
            for img in images(real / "images" / s):
                w.add(img, s, remap(real / "labels" / s / f"{img.stem}.txt", mapping), "real", "real")
    elif "real" in sources:
        notes.append(f"no real photos at {real}")

    own = Path(args.own)
    sessions = sorted(d for d in own.iterdir() if d.is_dir()) if own.is_dir() and "own" in sources else []
    ready = [d for d in sessions if not (d / "needs_check.txt").exists() or args.include_unchecked]
    for d in sessions:
        if d not in ready:
            notes.append(f"skipped {d.name}: boxes not checked yet (needs_check.txt)")
    ready.sort(key=lambda d: hashlib.sha1(d.name.encode()).hexdigest())
    identity = {i: i for i in range(len(CLASSES))}
    unpinned = [d for d in ready if d.name not in pins]
    split_of = {d.name: pins[d.name] for d in ready if d.name in pins}
    split_of.update({d.name: session_split(d.name, i, len(unpinned)) for i, d in enumerate(unpinned)})
    meta = {}
    for d in ready:
        s = split_of[d.name]
        if (d / "session.json").is_file():
            try:
                meta[d.name] = {**json.loads((d / "session.json").read_text()), "split": s}
            except ValueError:
                meta[d.name] = {"split": s}
        for img in images(d / "images"):
            w.add(img, s, remap(d / "labels" / f"{img.stem}.txt", identity), "own", f"own_{d.name}")
    if "own" in sources and len(ready) < 3 and not pins:
        notes.append(f"{len(ready)} checked own-camera session(s): all train, so the test split has no own-camera "
                     "frames; record 3+ sessions (different weapons / people / light) for a real hold-out")

    neg = Path(args.negatives)
    for s in SPLITS if "negatives" in sources else ():
        for img in images(neg / "images" / s):
            lbl = neg / "labels" / s / f"{img.stem}.txt"
            if lbl.is_file() and lbl.read_text().strip():
                continue                                 # weapons: they come from `real`
            if img.stem.startswith("000000") and not args.coco_negatives:
                continue
            w.add(img, s, [], "negative", "neg")

    if args.synthetic and "synthetic" in sources:
        syn = Path(args.synthetic)
        for s in ("train", "val"):                      # never test: the score must be on real images
            for img in images(syn / "images" / s):
                if img.stem.startswith("real_"):
                    continue
                w.add(img, s, remap(syn / "labels" / s / f"{img.stem}.txt", identity), "synthetic", "syn")

    (out / "data.yaml").write_text(
        "# training/build_weapon_dataset.py: real photos + own-camera sessions + negatives (+ synthetic)\n"
        "path: .\ntrain: images/train\nval: images/val\ntest: images/test\n"
        f"nc: {len(CLASSES)}\nnames:\n" + "".join(f"  {i}: {n}\n" for i, n in enumerate(CLASSES)))
    from training.train_detector import split_leaks
    leaks = split_leaks(out)
    stats = {
        "images": {f"{t}/{s}": n for (t, s), n in sorted(w.count.items())},
        "boxes": {f"{c}/{s}": n for (c, s), n in sorted(w.boxes.items())},
        "own_sessions": {d.name: split_of[d.name] for d in ready},
        "session_meta": meta,
        "sources": sorted(sources),
        "leaks": leaks, "notes": notes,
    }
    (out / "stats.json").write_text(json.dumps(stats, indent=2))
    return stats


def main(argv=None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=str(ROOT / "datasets" / "weapons_v2"))
    ap.add_argument("--real", default=str(ROOT / "datasets" / "weapons"))
    ap.add_argument("--own", default=str(ROOT / "datasets" / "weapons_own"))
    ap.add_argument("--negatives", default=str(ROOT / "datasets" / "weapons_neg"))
    ap.add_argument("--synthetic", default="", help="e.g. datasets/weapons_cctv (off by default)")
    ap.add_argument("--sources", default="real,own,negatives,synthetic",
                    help="comma list of real, own, negatives, synthetic (synthetic also needs --synthetic)")
    ap.add_argument("--split-file", default="", help="YAML {session: train|val|test} pinning sessions to a split")
    ap.add_argument("--coco-negatives", action="store_true")
    ap.add_argument("--include-unchecked", action="store_true", help="use pre-labelled sessions nobody checked")
    ap.add_argument("--overwrite", action="store_true")
    stats = build(ap.parse_args(argv))
    print(json.dumps(stats, indent=2))
    return stats


if __name__ == "__main__":
    main()
