#!/usr/bin/env python3
"""Watchlist matching on whole tracks: per-frame voting vs quality-aware aggregation (F1),
and SFace vs ArcFace vs AdaFace (F2) — on the same consented volunteer clips.

Layout (faces of volunteers who signed the consent form; never commit it):

    data/eval/face_tracks/enrol/<person>/*.jpg          enrolment photos (the watchlist)
    data/eval/face_tracks/tracks/<person>__<dist>__<n>/*.jpg
                                                        one folder per walk-past, frames in time order
                                                        (person crops or face crops); <person> = "none"
                                                        for someone NOT enrolled (false-match test);
                                                        <dist> e.g. 2m / 4m / 6m for the breakdown

    python scripts/eval_face_tracks.py --embedders sface,adaface --thresholds 0.30,0.36,0.42

Per rule × embedder × threshold, overall and per distance:
    TAR        enrolled tracks named correctly
    wrong      enrolled tracks named as someone else
    FMR        not-enrolled tracks named as anyone (must stay ~0)
    frames     median frames until the name was given (time to identify = frames / fps)
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.recognition import embedder as emb  # noqa: E402
from core.recognition.quality import sharpness, yaw_from_landmarks  # noqa: E402
from core.recognition.track_aggregate import TrackAggregator, face_quality  # noqa: E402
from core.recognition.voting import IdentityVoter  # noqa: E402

SUFFIXES = {".jpg", ".jpeg", ".png"}


def images(folder: Path) -> List[Path]:
    return sorted(p for p in folder.iterdir() if p.suffix.lower() in SUFFIXES)


def read_face(model, path: Path):
    """(embedding, quality) for the largest face in the image, or (None, 0)."""
    import cv2
    img = cv2.imread(str(path))
    if img is None:
        return None, 0.0
    row = model.detect(img)
    if row is None:
        return None, 0.0
    v = model.embed(img, row)
    x, y, w, h = (int(max(0, c)) for c in row[:4])
    face = img[y:y + h, x:x + w]
    if v is None or face.size == 0:
        return None, 0.0
    sharp = sharpness(cv2.resize(cv2.cvtColor(face, cv2.COLOR_BGR2GRAY), (112, 112)))
    return v, face_quality(min(w, h), sharp, yaw_from_landmarks(row))


def match_one(v: np.ndarray, gallery: np.ndarray, names: List[str], threshold: float, margin: float) -> Optional[str]:
    sims = gallery @ v
    best: Dict[str, float] = {}
    for s, n in zip(sims, names):
        best[n] = max(best.get(n, -1.0), float(s))
    ranked = sorted(best.values(), reverse=True)
    name = max(best, key=best.get)
    second = ranked[1] if len(ranked) > 1 else -1.0
    return name if ranked[0] >= threshold and ranked[0] - second >= margin else None


def run_track(reads, gallery, names, threshold: float, margin: float) -> dict:
    """reads: [(embedding|None, quality)] in time order → {rule: (name|None, frames_needed|None)}."""
    voter = IdentityVoter(window=5, min_votes=2)
    agg = TrackAggregator(threshold=threshold, margin=margin)
    out = {"vote": (None, None), "aggregate": (None, None)}
    for i, (v, q) in enumerate(reads, 1):
        if out["vote"][0] is None:
            voter.add(0, match_one(v, gallery, names, threshold, margin) if v is not None else None)
            name = voter.confirmed(0)
            if name:
                out["vote"] = (name, i)
        if out["aggregate"][0] is None and v is not None:
            agg.add(0, v, q)
            got = agg.identify(0, gallery, names)
            if got:
                out["aggregate"] = (got[0], i)
    return out


def summarise(results: List[dict]) -> dict:
    enrolled = [r for r in results if r["truth"] != "none"]
    strangers = [r for r in results if r["truth"] == "none"]
    frames = [r["frames"] for r in enrolled if r["name"] == r["truth"]]
    return {"tracks": len(results),
            "TAR": sum(r["name"] == r["truth"] for r in enrolled) / max(1, len(enrolled)),
            "wrong": sum(r["name"] not in (None, r["truth"]) for r in enrolled) / max(1, len(enrolled)),
            "FMR": sum(r["name"] is not None for r in strangers) / max(1, len(strangers)) if strangers else None,
            "median_frames": float(np.median(frames)) if frames else None}


def main(argv=None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", default=str(ROOT / "data" / "eval" / "face_tracks"))
    ap.add_argument("--embedders", default="sface")
    ap.add_argument("--thresholds", default="0.30,0.36,0.42", help="cosine similarity")
    ap.add_argument("--margin", type=float, default=0.05)
    ap.add_argument("--out", default="runs/face_tracks.json")
    args = ap.parse_args(argv)
    root = Path(args.data)
    report = {}
    for ename in args.embedders.split(","):
        model = emb.by_name(ename)
        if not model.available():
            print(f"skip {ename}: model not installed")
            continue
        g, names = [], []
        for person in sorted(p for p in (root / "enrol").iterdir() if p.is_dir()):
            for img in images(person):
                v, _ = read_face(model, img)
                if v is not None:
                    g.append(v)
                    names.append(person.name)
        gallery = np.stack(g) if g else np.zeros((0, model.dim), np.float32)
        tracks = []
        for folder in sorted(p for p in (root / "tracks").iterdir() if p.is_dir()):
            parts = folder.name.split("__")
            tracks.append({"truth": parts[0], "dist": parts[1] if len(parts) > 2 else "all",
                           "reads": [read_face(model, p) for p in images(folder)]})
        for thr in [float(t) for t in args.thresholds.split(",")]:
            per_rule = defaultdict(list)
            for t in tracks:
                for rule, (name, frames) in run_track(t["reads"], gallery, names, thr, args.margin).items():
                    per_rule[rule].append({"truth": t["truth"], "dist": t["dist"], "name": name, "frames": frames})
            for rule, rows in per_rule.items():
                key = f"{model.name}|{rule}|thr={thr}"
                report[key] = {"all": summarise(rows)}
                for d in sorted({r["dist"] for r in rows}):
                    report[key][d] = summarise([r for r in rows if r["dist"] == d or r["truth"] == "none"])
                print(key, json.dumps(report[key]["all"]))
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(report, indent=2))
    return report


if __name__ == "__main__":
    main()
