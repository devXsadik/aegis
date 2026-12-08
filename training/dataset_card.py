#!/usr/bin/env python3
"""Dataset card for a YOLO weapon dataset: counts, object sizes, sources, sessions, splits.

    python -m training.dataset_card datasets/weapons_v2          # → datasets/weapons_v2/DATASET_CARD.md
                                                                  #   + card.json + size_histogram.png

The numbers go straight into the report's Dataset section (count table, size histogram, split
table). Fields only a person can fill (consent, licence, who filmed) are marked TODO.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

from training.detection_metrics import SIZE_BINS

IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
SPLITS = ("train", "val", "test")


def _names(root: Path) -> dict:
    import yaml
    names = (yaml.safe_load((root / "data.yaml").read_text()) or {}).get("names") or {}
    return dict(enumerate(names)) if isinstance(names, list) else {int(k): v for k, v in names.items()}


def _source(stem: str) -> str:
    """build_weapon_dataset.py prefixes: real__, own_<session>__, neg__, syn__."""
    head = stem.split("__", 1)[0]
    return "own" if head.startswith("own_") else head if "__" in stem else "unknown"


def _image_size(path: Path):
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.size
    except Exception:
        import cv2
        img = cv2.imread(str(path))
        return (img.shape[1], img.shape[0]) if img is not None else (0, 0)


def collect(root: Path) -> dict:
    names = _names(root)
    images = Counter()                  # (source, split)
    empty = Counter()                   # split → weapon-free images
    boxes = Counter()                   # (class, split)
    sizes = defaultdict(Counter)        # class → size bin → n
    side = []                           # sqrt(area) px, all boxes
    sessions = Counter()
    for split in SPLITS:
        d = root / "images" / split
        if not d.is_dir():
            continue
        for img in sorted(p for p in d.iterdir() if p.suffix.lower() in IMG_EXT):
            src = _source(img.stem)
            images[(src, split)] += 1
            if src == "own":
                sessions[img.stem.split("__", 1)[0][4:]] += 1
            lbl = root / "labels" / split / f"{img.stem}.txt"
            lines = [line.split() for line in lbl.read_text().splitlines() if line.split()] if lbl.is_file() else []
            if not lines:
                empty[split] += 1
                continue
            w, h = _image_size(img)
            for p in lines:
                c = names.get(int(float(p[0])), p[0])
                boxes[(c, split)] += 1
                s = (float(p[3]) * w * float(p[4]) * h) ** 0.5
                side.append(s)
                for name, lo, hi in SIZE_BINS:
                    if lo <= s < hi:
                        sizes[c][name] += 1
                        break
    stats = {}
    if (root / "stats.json").is_file():
        stats = json.loads((root / "stats.json").read_text())
    return {
        "root": str(root), "classes": [names[k] for k in sorted(names)],
        "images": {f"{s}/{sp}": n for (s, sp), n in sorted(images.items())},
        "weapon_free_images": dict(empty),
        "boxes": {f"{c}/{sp}": n for (c, sp), n in sorted(boxes.items())},
        "size_bins": {c: dict(v) for c, v in sizes.items()},
        "box_side_px": side,
        "own_session_frames": dict(sessions),
        "session_meta": stats.get("session_meta", {}),
        "own_sessions_split": stats.get("own_sessions", {}),
        "leaks": stats.get("leaks", {}),
    }


def _table(rows, header) -> str:
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def render(card: dict) -> str:
    classes = card["classes"]
    sources = sorted({k.split("/")[0] for k in card["images"]})
    img_rows = [[s, *[card["images"].get(f"{s}/{sp}", 0) for sp in SPLITS],
                 sum(card["images"].get(f"{s}/{sp}", 0) for sp in SPLITS)] for s in sources]
    img_rows.append(["weapon-free (any source)", *[card["weapon_free_images"].get(sp, 0) for sp in SPLITS],
                     sum(card["weapon_free_images"].values())])
    box_rows = [[c, *[card["boxes"].get(f"{c}/{sp}", 0) for sp in SPLITS],
                 sum(card["boxes"].get(f"{c}/{sp}", 0) for sp in SPLITS)] for c in classes]
    bins = [b[0] for b in SIZE_BINS]
    size_rows = [[c, *[card["size_bins"].get(c, {}).get(b, 0) for b in bins]] for c in classes]
    side = sorted(card["box_side_px"])
    median = side[len(side) // 2] if side else None
    sess_rows = []
    for name, split in sorted(card["own_sessions_split"].items(), key=lambda kv: (kv[1], kv[0])):
        m = card["session_meta"].get(name, {})
        sess_rows.append([name, split, m.get("label", ""), card["own_session_frames"].get(name, m.get("frames", "")),
                          m.get("camera", ""), m.get("light", ""), m.get("distance_m", ""),
                          ", ".join(m.get("props", []) or [])])
    leaks = card.get("leaks") or {}
    leak_line = ("none: no val/test image is also in train (same name or same bytes)"
                 if not any(v.get("also_in_train") for v in leaks.values()) else f"**LEAK** {json.dumps(leaks)}")
    parts = [
        f"# Dataset card: {Path(card['root']).name}",
        "",
        "Generated by `python -m training.dataset_card`. Numbers are counted from the files; fields marked "
        "TODO need a person.",
        "",
        "## Purpose",
        "Detect weapons carried by people on CCTV in Bangladesh, including local (deshi) blades such as "
        "ramda, chapati and boti that public weapon datasets do not contain, at the size they appear on "
        "a camera (15-40 px). Classes: " + ", ".join(f"`{c}`" for c in classes) + ".",
        "",
        "## Composition",
        "Images per source and split:",
        "",
        _table(img_rows, ["source", *SPLITS, "total"]),
        "",
        "Sources: `real` = labelled photos (BD_Deshi_Weapon_Dataset_v1, TODO: who made it, licence); "
        "`own` = frames of our staged CCTV sessions; `neg` = weapon-free images (hard negatives: phones, "
        "umbrellas, bottles, empty hands); `syn` = synthetic composites from `training/synth_weapons.py` "
        "(train / val only, never test).",
        "",
        "Boxes per class and split:",
        "",
        _table(box_rows, ["class", *SPLITS, "total"]),
        "",
        "## Object size",
        "Size = sqrt(box area) in pixels of the original image. Median: "
        f"{median:.0f} px over {len(side)} boxes." if side else "No boxes yet.",
        "",
        _table(size_rows, ["class", *bins]),
        "",
        "![size histogram](size_histogram.png)",
        "",
        "## Collection (own sessions)",
        "One session = one recording (one camera, place, light; the same people and props). A whole "
        "session is in one split, so test frames come from recordings the model never saw.",
        "",
        _table(sess_rows, ["session", "split", "label", "frames", "camera", "light", "distance m", "props"])
        if sess_rows else "_No own sessions yet._",
        "",
        "TODO: dates, places, cameras (model, resolution, mounting height), number of participants.",
        "",
        "## Labelling",
        "Boxes drawn around the visible weapon only (not the hand), in CVAT / Roboflow, then imported with "
        "`training/weapon_sessions.py import-labels`. Every frame of a positive session is checked; frames "
        "where the weapon is fully hidden get an empty label. TODO: who labelled, how disagreements were "
        "resolved, a second-labeller check on N frames.",
        "",
        "## Splits and leakage",
        f"Leak check: {leak_line}.",
        "",
        "## Ethics",
        "TODO: all weapons are props or held by the team under supervision; every person filmed gave "
        "written consent for research use and publication; faces may be blurred for the public release.",
        "",
        "## Licence and citation",
        "TODO: e.g. CC BY 4.0 for own frames; the BD_Deshi photos keep their original licence.",
        "",
    ]
    return "\n".join(parts)


def histogram(card: dict, path: Path) -> bool:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return False
    side = card["box_side_px"]
    if not side:
        return False
    fig, ax = plt.subplots(figsize=(6, 3.2), dpi=150)
    ax.hist(side, bins=[0, 8, 16, 24, 32, 48, 64, 96, 128, 192, 256, 384, 512, max(513, max(side) + 1)],
            color="#3b6ea8", edgecolor="white")
    ax.set_xscale("log")
    for _, lo, _ in SIZE_BINS[1:]:
        ax.axvline(lo, color="#999", lw=0.8, ls="--")
    ax.set_xlabel("weapon box size, sqrt(area) in px (log scale)")
    ax.set_ylabel("boxes")
    ax.set_title("Object size distribution")
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return True


def main(argv=None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("dataset")
    args = ap.parse_args(argv)
    root = Path(args.dataset)
    card = collect(root)
    (root / "DATASET_CARD.md").write_text(render(card))
    histogram(card, root / "size_histogram.png")
    slim = {k: v for k, v in card.items() if k != "box_side_px"}
    (root / "card.json").write_text(json.dumps(slim, indent=2))
    print(f"Wrote {root / 'DATASET_CARD.md'}")
    return card


if __name__ == "__main__":
    main()
