#!/usr/bin/env python3
"""Tracker comparison on our own labelled clips (R2): DeepSORT vs ByteTrack vs BoT-SORT.

An id switch is not cosmetic here: on 2026-12-05 a bystander inherited the armed man's track id and
was boxed "CRIMINAL ARMED" for 85 s. This scores every tracker the pipeline offers
(core/tracking/tracker.py) on the SAME cached person detections, so only the tracker differs.

    python -m training.eval_tracking --data data/eval/tracking --out runs/tracking \\
        --trackers deepsort:histogram,deepsort:reid,bytetrack,botsort,botsort:reid

Layout (CVAT → export "MOT 1.1"):
    <data>/<clip>/video.mp4  (or any one video file in the folder)
    <data>/<clip>/gt/gt.txt  frame,id,x,y,w,h,... (frame numbers from 1, people only)

Metrics per tracker (all clips pooled): MOTA, IDF1, ID switches, FP, FN, tracker ms/frame.
IDF1 follows Ristani et al. 2016 (global id matching); MOTA / switches the CLEAR-MOT definition
with per-frame Hungarian matching at IoU >= 0.5.
"""

from __future__ import annotations

import argparse
import csv
import json
import time
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

VIDEO_EXT = {".mp4", ".avi", ".mov", ".mkv", ".m4v"}
Box = Tuple[float, float, float, float]


def iou_matrix(a: Sequence[Box], b: Sequence[Box]) -> np.ndarray:
    if not len(a) or not len(b):
        return np.zeros((len(a), len(b)))
    A, B = np.asarray(a, float)[:, None], np.asarray(b, float)[None]
    iw = np.clip(np.minimum(A[..., 2], B[..., 2]) - np.maximum(A[..., 0], B[..., 0]), 0, None)
    ih = np.clip(np.minimum(A[..., 3], B[..., 3]) - np.maximum(A[..., 1], B[..., 1]), 0, None)
    inter = iw * ih
    area = lambda X: (X[..., 2] - X[..., 0]) * (X[..., 3] - X[..., 1])   # noqa: E731
    return inter / np.maximum(area(A) + area(B) - inter, 1e-9)


def mot_metrics(gt: Dict[int, Dict[str, Box]], pred: Dict[int, Dict[str, Box]], thr: float = 0.5) -> dict:
    """gt / pred: frame → {id: (x1, y1, x2, y2)}. Returns MOTA, IDF1, switches, FP, FN, counts."""
    from scipy.optimize import linear_sum_assignment
    n_gt = sum(len(v) for v in gt.values())
    n_pred = sum(len(v) for v in pred.values())
    fp = fn = switches = 0
    last: Dict[str, str] = {}
    co: Dict[Tuple[str, str], int] = defaultdict(int)
    for f in sorted(set(gt) | set(pred)):
        g, p = gt.get(f, {}), pred.get(f, {})
        gids, pids = list(g), list(p)
        M = iou_matrix([g[i] for i in gids], [p[i] for i in pids])
        for gi, pi in zip(*np.nonzero(M >= thr)):                   # IDF1 co-occurrence
            co[(gids[gi], pids[pi])] += 1
        matched = set()
        if M.size:
            rows, cols = linear_sum_assignment(-M)
            for r, c in zip(rows, cols):
                if M[r, c] >= thr:
                    matched.add((r, c))
                    if gids[r] in last and last[gids[r]] != pids[c]:
                        switches += 1
                    last[gids[r]] = pids[c]
        fn += len(gids) - len(matched)
        fp += len(pids) - len(matched)
    G = sorted({k[0] for k in co} | {i for v in gt.values() for i in v})
    P = sorted({k[1] for k in co} | {i for v in pred.values() for i in v})
    idtp = 0
    if G and P:
        C = np.zeros((len(G), len(P)))
        gi, pi = {g: i for i, g in enumerate(G)}, {p: i for i, p in enumerate(P)}
        for (g, p), n in co.items():
            C[gi[g], pi[p]] = n
        rows, cols = linear_sum_assignment(-C)
        idtp = int(C[rows, cols].sum())
    idfp, idfn = n_pred - idtp, n_gt - idtp
    return {"MOTA": 1 - (fn + fp + switches) / max(1, n_gt),
            "IDF1": 2 * idtp / max(1, 2 * idtp + idfp + idfn),
            "id_switches": switches, "FP": fp, "FN": fn, "gt_boxes": n_gt, "pred_boxes": n_pred}


def read_gt(path: Path) -> Dict[int, Dict[str, Box]]:
    out: Dict[int, Dict[str, Box]] = defaultdict(dict)
    with open(path) as f:
        for row in csv.reader(f):
            if len(row) < 6:
                continue
            fr, tid, x, y, w, h = int(row[0]), row[1], *map(float, row[2:6])
            if len(row) > 6 and row[6].strip() == "0":                 # MOT: 0 = ignore this box
                continue
            out[fr][str(tid)] = (x, y, x + w, y + h)
    return out


def detect_clip(video: Path, model_path: str, conf: float, cache: Path) -> List[list]:
    """Per frame [(x1, y1, x2, y2, conf)] people, cached as JSON."""
    if cache.is_file():
        return json.loads(cache.read_text())
    import cv2
    from ultralytics import YOLO
    model = YOLO(model_path)
    cap = cv2.VideoCapture(str(video))
    frames = []
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        r = model(frame, conf=conf, classes=[0], verbose=False)[0]
        frames.append([[*map(float, b), float(c)] for b, c in zip(r.boxes.xyxy.cpu().numpy(), r.boxes.conf.cpu().numpy())])
    cap.release()
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(frames))
    return frames


def run_tracker(spec: str, video: Path, dets: List[list]) -> Tuple[Dict[int, Dict[str, Box]], float]:
    import cv2

    from core.tracking.tracker import HumanTracker
    algo, _, appearance = spec.partition(":")
    tracker = HumanTracker(appearance=appearance or "histogram", algorithm=algo)
    cap = cv2.VideoCapture(str(video))
    out: Dict[int, Dict[str, Box]] = {}
    spent, n = 0.0, 0
    for i, frame_dets in enumerate(dets, 1):
        ok, frame = cap.read()
        if not ok:
            break
        t0 = time.perf_counter()
        tracks = tracker.track([((d[0], d[1], d[2], d[3]), d[4], 0) for d in frame_dets], frame)
        spent += time.perf_counter() - t0
        n += 1
        out[i] = {str(t.track_id): tuple(map(float, t.to_ltrb())) for t in tracks
                  if t.is_confirmed() and getattr(t, "time_since_update", 0) == 0}
    cap.release()
    return out, 1000 * spent / max(1, n)


def main(argv: Optional[Sequence[str]] = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", required=True)
    ap.add_argument("--out", default="runs/tracking")
    ap.add_argument("--trackers", default="deepsort:histogram,bytetrack,botsort")
    ap.add_argument("--detector", default="models/yolov8s.pt")
    ap.add_argument("--conf", type=float, default=0.4)
    args = ap.parse_args(argv)
    out = Path(args.out)
    clips = []
    for d in sorted(p for p in Path(args.data).iterdir() if (p / "gt" / "gt.txt").is_file()):
        video = next((v for v in sorted(d.iterdir()) if v.suffix.lower() in VIDEO_EXT), None)
        if video:
            clips.append((d.name, video, read_gt(d / "gt" / "gt.txt"),
                          detect_clip(video, args.detector, args.conf, out / "cache" / f"{d.name}.json")))
    if not clips:
        raise SystemExit(f"No <clip>/gt/gt.txt + video under {args.data}")
    report = {}
    for spec in args.trackers.split(","):
        gt_all, pred_all, ms = {}, {}, []
        for k, (name, video, gt, dets) in enumerate(clips):
            pred, m = run_tracker(spec, video, dets)
            off = k * 10_000_000                                  # one frame space for all clips
            gt_all.update({off + f: {f"{name}/{i}": b for i, b in v.items()} for f, v in gt.items()})
            pred_all.update({off + f: {f"{name}/{i}": b for i, b in v.items()} for f, v in pred.items()})
            ms.append(m)
        report[spec] = {**mot_metrics(gt_all, pred_all), "tracker_ms_per_frame": float(np.mean(ms)), "clips": len(clips)}
        print(spec, json.dumps(report[spec]))
    out.mkdir(parents=True, exist_ok=True)
    (out / "tracking.json").write_text(json.dumps(report, indent=2))
    return report


if __name__ == "__main__":
    main()
