#!/usr/bin/env python3
"""Does the bystander blur actually anonymise? Match blurred faces against their own clear photos.

For every identity folder (2+ photos), one photo is enrolled; every other photo is matched against
the whole gallery clear, then pixelated (utils/privacy.pixelate, the stream's setting) and also
Gaussian-blurred for comparison. A privacy blur works when the blurred face is no longer matched
to its own identity (re-identification rate near chance) — while the person detector still finds
the body (checked with --people: share of person boxes kept after blurring).

    python scripts/eval_privacy_blur.py --faces data/eval/face_tracks/enrol --embedder sface
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.recognition import embedder as emb  # noqa: E402
from utils.privacy import face_boxes, pixelate  # noqa: E402

SUFFIXES = {".jpg", ".jpeg", ".png"}


def gaussian(img, box):
    import cv2
    x1, y1, x2, y2 = (int(v) for v in box)
    roi = img[y1:y2, x1:x2]
    if roi.size:
        k = max(3, (x2 - x1) // 4 * 2 + 1)
        img[y1:y2, x1:x2] = cv2.GaussianBlur(roi, (k, k), 0)


def main(argv=None) -> dict:
    import cv2
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--faces", required=True, help="<person>/*.jpg, 2+ photos each")
    ap.add_argument("--embedder", default="sface")
    ap.add_argument("--threshold", type=float, default=0.36, help="cosine match threshold")
    ap.add_argument("--people", action="store_true", help="also check the person detector on blurred images")
    args = ap.parse_args(argv)
    model = emb.by_name(args.embedder)
    people = None
    if args.people:
        from ultralytics import YOLO
        people = YOLO(str(ROOT / "models" / "yolov8s.pt"))
    g, names, probes = [], [], []
    for person in sorted(p for p in Path(args.faces).iterdir() if p.is_dir()):
        imgs = sorted(p for p in person.iterdir() if p.suffix.lower() in SUFFIXES)
        if len(imgs) < 2:
            continue
        v = model.embed(cv2.imread(str(imgs[0])))
        if v is None:
            continue
        g.append(v)
        names.append(person.name)
        probes += [(person.name, p) for p in imgs[1:]]
    if not g:
        raise SystemExit("no enrolled faces")
    G = np.stack(g)
    counts = {k: {"same": 0, "found": 0} for k in ("clear", "pixelated", "gaussian")}
    persons = {"clear": 0, "pixelated": 0}
    n = 0
    for name, path in probes:
        img = cv2.imread(str(path))
        faces = face_boxes(img) if img is not None else []
        if not faces:
            continue
        n += 1
        big = max(faces, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
        for kind in counts:
            im = img.copy()
            if kind == "pixelated":
                pixelate(im, big)
            elif kind == "gaussian":
                gaussian(im, big)
            v = model.embed(im)
            if v is None:
                continue
            counts[kind]["found"] += 1
            sims = G @ v
            i = int(sims.argmax())
            counts[kind]["same"] += int(sims[i] >= args.threshold and names[i] == name)
            if people is not None and kind in persons:
                persons[kind] += int(len(people(im, conf=0.4, classes=[0], verbose=False)[0].boxes) > 0)
    res = {"probes": n, "embedder": model.name, "chance": 1 / len(names),
           **{k: {"reidentified": c["same"] / max(1, n), "face_still_detected": c["found"] / max(1, n)} for k, c in counts.items()}}
    if people is not None:
        res["person_detected"] = {k: v / max(1, n) for k, v in persons.items()}
    print(json.dumps(res, indent=2))
    return res


if __name__ == "__main__":
    main()
