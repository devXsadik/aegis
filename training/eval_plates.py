#!/usr/bin/env python3
"""Plate recognition: EasyOCR vs PlateNet on the same labelled real plate crops (P2 experiment).

    python -m training.eval_plates --data datasets/plates_real/test --readers easyocr,platenet \\
        --model models/plate_reader.onnx --out runs/plate_eval

<data>/labels.csv: file,text[,track]   text = the true plate in Bangla or English (any spacing).
With a `track` column (several crops of one vehicle), each reader is also scored after
multi-frame fusion with the runtime's PlateVoter (one answer per track).

Every read and every truth is turned into the canonical form (core.analysis.bd_plate) first, so a
reader is not penalised for writing ঢাকা where the label says DHAKA.

Metrics per reader: exact plate, six digits right, character error rate (canonical string),
ms per plate; per track when tracks are given.
"""

from __future__ import annotations

import argparse
import csv
import json
import time
from collections import defaultdict
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from training.train_plate_ocr import cer

Reader = Callable[[np.ndarray], Tuple[Optional[str], float]]


def canon(text: Optional[str]) -> Optional[str]:
    from core.analysis.bd_plate import parse
    p = parse(text or "")
    return p.canonical if p else None


def easyocr_reader(languages: Sequence[str] = ("bn", "en")) -> Reader:
    import easyocr

    from core.analysis.anpr import binarize_plate, join_lines, plausible_plate, prepare_plate
    ocr = easyocr.Reader(list(languages), gpu=False)

    def read(crop):
        text, conf = "", 0.0
        for variant in (prepare_plate, binarize_plate):        # same two looks as the runtime
            reads = [r for r in ocr.readtext(variant(crop)) if r[2] >= 0.2]
            text, conf = join_lines(reads)
            if plausible_plate(text):
                break
        return text, conf
    return read


def platenet_reader(model: str) -> Reader:
    from core.analysis.plate_reader import PlateNetReader
    r = PlateNetReader(Path(model), min_conf=0.0)
    if not r.available:
        raise SystemExit(f"No PlateNet model at {model}")
    return r.read


def read_labels(folder: Path) -> List[dict]:
    with open(folder / "labels.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    out = []
    for r in rows:
        truth = canon(r.get("text"))
        path = folder / "images" / r["file"]
        if not path.is_file():
            path = folder / r["file"]
        if truth and path.is_file():
            out.append({"path": path, "truth": truth, "track": r.get("track") or None})
    return out


def score(preds: List[Optional[str]], truths: List[str]) -> dict:
    digits = lambda t: "".join(c for c in (t or "") if c.isdigit())[-6:]   # noqa: E731
    n = len(truths) or 1
    return {"n": len(truths),
            "exact_plate": sum(p == t for p, t in zip(preds, truths)) / n,
            "digits_acc": sum(digits(p) == digits(t) for p, t in zip(preds, truths)) / n,
            "cer": float(np.mean([cer(p, t) for p, t in zip(preds, truths)])) if truths else None,
            "no_read": sum(p is None for p in preds) / n}


def fuse_tracks(rows: List[dict], preds: List[Optional[str]]) -> Tuple[List[Optional[str]], List[str]]:
    """One answer per track through the runtime voter (confirmed plate, else most common read)."""
    from collections import Counter

    from core.analysis.anpr import PlateVoter, normalize_plate
    by_track: Dict[str, List[int]] = defaultdict(list)
    for i, r in enumerate(rows):
        if r["track"]:
            by_track[r["track"]].append(i)
    fused, truths = [], []
    for track, idx in by_track.items():
        voter = PlateVoter(window=max(5, len(idx)))
        for i in idx:
            voter.add(track, normalize_plate(preds[i]) if preds[i] else None)
        got = voter.confirmed(track)
        if got is None:
            common = Counter(p for p in (preds[i] for i in idx) if p).most_common(1)
            got = common[0][0] if common else None
        fused.append(canon(got))
        truths.append(rows[idx[0]]["truth"])
    return fused, truths


def evaluate(rows: List[dict], readers: Dict[str, Reader]) -> dict:
    import cv2
    out = {}
    images = [cv2.imread(str(r["path"])) for r in rows]
    truths = [r["truth"] for r in rows]
    for name, read in readers.items():
        preds, t0 = [], time.perf_counter()
        for img in images:
            text, _ = read(img) if img is not None else (None, 0.0)
            preds.append(canon(text))
        ms = (time.perf_counter() - t0) * 1000 / max(1, len(images))
        res = {"per_crop": score(preds, truths), "ms_per_plate": ms}
        if any(r["track"] for r in rows):
            fused, t_truths = fuse_tracks(rows, preds)
            res["per_track_voted"] = score(fused, t_truths)
        out[name] = res
    return out


def main(argv: Optional[Sequence[str]] = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", required=True)
    ap.add_argument("--readers", default="easyocr,platenet")
    ap.add_argument("--model", default="models/plate_reader.onnx")
    ap.add_argument("--languages", default="bn,en")
    ap.add_argument("--out", default="runs/plate_eval")
    args = ap.parse_args(argv)
    rows = read_labels(Path(args.data))
    if not rows:
        raise SystemExit(f"No labelled plates in {args.data}/labels.csv")
    readers: Dict[str, Reader] = {}
    for name in args.readers.split(","):
        if name == "easyocr":
            readers[name] = easyocr_reader(args.languages.split(","))
        elif name == "platenet":
            readers[name] = platenet_reader(args.model)
        else:
            raise SystemExit(f"unknown reader {name}")
    res = evaluate(rows, readers)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "plates.json").write_text(json.dumps(res, indent=2))
    for name, r in res.items():
        print(name, json.dumps(r))
    return res


if __name__ == "__main__":
    main()
