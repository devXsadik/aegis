#!/usr/bin/env python3
"""Staged CCTV footage → labelled weapon sessions (datasets/weapons_own/<session>/).

One session = one recording: one camera, one place, one light, the same people and props. Whole
sessions go to one split in build_weapon_dataset.py, so the test score is on footage the model has
never seen (frames of one clip are near-identical; split frame by frame, the score is memory).

    # 1. cut a recording into frames (every 0.5 s, near-duplicate frames dropped), with its metadata
    python -m training.weapon_sessions extract phone_clips/s01.mp4 --session s01_day_cam1_ramda \\
        --label positive --camera cam1 --light day --distance 6 --props ramda,churi --people 2
    python -m training.weapon_sessions extract clips/s02_empty.mp4 --session s02_day_cam1_neg --label negative

    # 2. label the images in CVAT / Roboflow / Label Studio with classes blade, firearm, blunt
    #    (local names such as ramda, pistol, rod are mapped), export "YOLO 1.1" (CVAT) or "YOLOv8"
    #    (Roboflow), then bring the boxes back:
    python -m training.weapon_sessions import-labels datasets/weapons_own/s01_day_cam1_ramda export.zip

    # 3. see what is ready, how many boxes, which split each session went to
    python -m training.weapon_sessions summary

Positive sessions keep `needs_check.txt` until every frame has a label file (an empty file means
"checked, no weapon in this frame"); build_weapon_dataset.py skips them until then.
"""

from __future__ import annotations

import argparse
import json
import re
import tempfile
import zipfile
from collections import Counter
from pathlib import Path

from training.weapon_classes import CLASSES, kind_of  # noqa: F401 (kind_of: re-exported)

ROOT = Path(__file__).resolve().parents[1]
OWN = ROOT / "datasets" / "weapons_own"
IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}

# ——— 1. extract ———

def _small_grey(frame):
    import cv2
    g = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    return cv2.resize(g, (64, 36), interpolation=cv2.INTER_AREA).astype("float32")


def extract(video: str, session: str, every_s: float = 0.5, min_change: float = 2.0, label: str = "positive",
            out_root: Path = OWN, meta: dict = None, max_frames: int = 0) -> dict:
    """Frames every `every_s` seconds; a frame that differs from the last kept one by less than
    `min_change` (mean grey level difference, 0-255) is dropped: a still scene adds nothing."""
    import cv2
    if label not in ("positive", "negative"):
        raise SystemExit("--label must be positive or negative")
    base = Path(out_root) / session
    if (base / "images").exists() and any((base / "images").iterdir()):
        raise SystemExit(f"{base} already has frames: pick another --session name")
    (base / "images").mkdir(parents=True, exist_ok=True)
    (base / "labels").mkdir(parents=True, exist_ok=True)
    cap = cv2.VideoCapture(str(video))
    if not cap.isOpened():
        raise SystemExit(f"cannot open {video}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    step = max(1, int(round(fps * every_s)))
    idx = kept = 0
    last = None
    size = None
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        if idx % step == 0:
            g = _small_grey(frame)
            if last is None or float(abs(g - last).mean()) >= min_change:
                name = f"{session}_{idx:06d}"
                cv2.imwrite(str(base / "images" / f"{name}.jpg"), frame, [cv2.IMWRITE_JPEG_QUALITY, 92])
                if label == "negative":
                    (base / "labels" / f"{name}.txt").write_text("")
                last = g
                kept += 1
                size = frame.shape[1], frame.shape[0]
                if max_frames and kept >= max_frames:
                    break
        idx += 1
    cap.release()
    info = {"session": session, "label": label, "frames": kept, "source_video": Path(video).name,
            "video_fps": fps, "every_s": every_s, "frame_size": size, **(meta or {})}
    if label == "positive" and kept:
        (base / "needs_check.txt").write_text(
            "Label every frame (blade / firearm / blunt), then run import-labels. Frames without a\n"
            "weapon get an empty label file. This file is removed when every frame has a label.\n")
    (base / "session.json").write_text(json.dumps(info, indent=2))
    return info


# ——— 2. import labels ———

def _read_names(root: Path) -> dict:
    """Class names of a YOLO export: obj.names (CVAT YOLO 1.1), data.yaml (Roboflow / Ultralytics),
    classes.txt (Label Studio / labelImg)."""
    for f in root.rglob("obj.names"):
        return dict(enumerate(n.strip() for n in f.read_text().splitlines() if n.strip()))
    for f in root.rglob("data.yaml"):
        import yaml
        names = (yaml.safe_load(f.read_text()) or {}).get("names") or {}
        return dict(enumerate(names)) if isinstance(names, list) else {int(k): v for k, v in names.items()}
    for f in root.rglob("classes.txt"):
        return dict(enumerate(n.strip() for n in f.read_text().splitlines() if n.strip()))
    raise SystemExit(f"no obj.names / data.yaml / classes.txt in {root}: export in YOLO format")


def _stem_key(stem: str) -> str:
    # Roboflow renames "s01_000123.jpg" to "s01_000123_jpg.rf.<hash>.jpg"
    return re.sub(r"_(jpg|jpeg|png)\.rf\.[0-9a-f]+$", "", stem)


def import_labels(session_dir: str, export: str) -> dict:
    session = Path(session_dir)
    imgs = {p.stem: p for p in (session / "images").iterdir() if p.suffix.lower() in IMG_EXT}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(export)
        if root.is_file():
            with zipfile.ZipFile(root) as z:
                z.extractall(tmp)
            root = Path(tmp)
        names = _read_names(root)
        mapping = {i: kind_of(n) for i, n in names.items()}
        unknown = sorted(n for i, n in names.items() if mapping[i] is None)
        written, boxes, dropped = 0, Counter(), Counter()
        for txt in root.rglob("*.txt"):
            if txt.name in ("classes.txt", "train.txt", "valid.txt", "test.txt"):
                continue
            stem = _stem_key(txt.stem)
            if stem not in imgs:
                continue
            lines = []
            for line in txt.read_text().splitlines():
                p = line.split()
                if len(p) != 5:
                    continue
                k = mapping.get(int(float(p[0])))
                if k is None:
                    dropped[names.get(int(float(p[0])), p[0])] += 1
                    continue
                lines.append(" ".join([str(k), *p[1:]]))
                boxes[CLASSES[k]] += 1
            (session / "labels" / f"{stem}.txt").write_text("\n".join(lines) + ("\n" if lines else ""))
            written += 1
    missing = [s for s in imgs if not (session / "labels" / f"{s}.txt").is_file()]
    if not missing and (session / "needs_check.txt").exists():
        (session / "needs_check.txt").unlink()
    out = {"session": session.name, "label_files": written, "boxes": dict(boxes), "frames": len(imgs),
           "frames_without_label": len(missing), "classes_ignored": unknown, "boxes_ignored": dict(dropped),
           "ready": not missing}
    meta_path = session / "session.json"
    meta = json.loads(meta_path.read_text()) if meta_path.is_file() else {"session": session.name}
    meta["labels"] = {"boxes": dict(boxes), "imported_from": Path(export).name}
    meta_path.write_text(json.dumps(meta, indent=2))
    return out


# ——— 3. summary ———

def summary(root: Path = OWN) -> list:
    rows = []
    for d in sorted(p for p in Path(root).iterdir() if p.is_dir()) if Path(root).is_dir() else []:
        meta = json.loads((d / "session.json").read_text()) if (d / "session.json").is_file() else {}
        boxes = Counter()
        frames = [p for p in (d / "images").iterdir() if p.suffix.lower() in IMG_EXT] if (d / "images").is_dir() else []
        for lbl in (d / "labels").glob("*.txt") if (d / "labels").is_dir() else []:
            for line in lbl.read_text().splitlines():
                if line.split():
                    boxes[CLASSES[int(line.split()[0])]] += 1
        rows.append({"session": d.name, "label": meta.get("label", "?"), "frames": len(frames),
                     "camera": meta.get("camera"), "light": meta.get("light"), "distance_m": meta.get("distance_m"),
                     "boxes": dict(boxes), "ready": not (d / "needs_check.txt").exists()})
    return rows


def _meta_from(args) -> dict:
    meta = {}
    for k in ("camera", "light", "place", "notes"):
        if getattr(args, k, None):
            meta[k] = getattr(args, k)
    if args.distance is not None:
        meta["distance_m"] = args.distance
    if args.people is not None:
        meta["people"] = args.people
    if args.props:
        meta["props"] = [p.strip() for p in args.props.split(",") if p.strip()]
    return meta


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("extract", help="video → frames of one session")
    e.add_argument("video")
    e.add_argument("--session", required=True, help="e.g. s01_day_cam1_ramda (letters, digits, _)")
    e.add_argument("--label", default="positive", choices=["positive", "negative"])
    e.add_argument("--every", type=float, default=0.5, help="seconds between frames")
    e.add_argument("--min-change", type=float, default=2.0, help="drop frames this similar to the last kept one")
    e.add_argument("--max-frames", type=int, default=0)
    e.add_argument("--out", default=str(OWN))
    for k in ("camera", "light", "place", "notes", "props"):
        e.add_argument(f"--{k}", default="")
    e.add_argument("--distance", type=float, default=None, help="camera → person distance in metres")
    e.add_argument("--people", type=int, default=None)
    i = sub.add_parser("import-labels", help="YOLO export (zip or folder) → session labels")
    i.add_argument("session_dir")
    i.add_argument("export")
    s = sub.add_parser("summary", help="table of sessions")
    s.add_argument("--root", default=str(OWN))
    args = ap.parse_args(argv)
    if args.cmd == "extract":
        if not re.fullmatch(r"[A-Za-z0-9_]+", args.session):
            raise SystemExit("--session: letters, digits and _ only")
        out = extract(args.video, args.session, args.every, args.min_change, args.label, Path(args.out),
                      _meta_from(args), args.max_frames)
    elif args.cmd == "import-labels":
        out = import_labels(args.session_dir, args.export)
    else:
        out = summary(Path(args.root))
        for r in out:
            print(f"{r['session']:32s} {r['label']:8s} {r['frames']:5d} frames  {str(r['camera']):8s} "
                  f"{str(r['light']):6s} {str(r['distance_m']):>5s} m  {json.dumps(r['boxes'])}  "
                  f"{'ready' if r['ready'] else 'NEEDS LABELS'}")
        return out
    print(json.dumps(out, indent=2))
    return out


if __name__ == "__main__":
    main()

