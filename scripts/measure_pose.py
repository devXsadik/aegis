#!/usr/bin/env python3
"""How small can a person be before YOLOv8-pose keypoints stop being usable? (pose stays pretrained)

Action, fight, hand-held-weapon and hand-crop logic all read wrists and shoulders. This runs the
pose model over recorded clips and bins every detected person by box height, reporting the share
of wrists / shoulders / hips with confidence >= --kpt-conf. The height where wrist visibility
drops gives the minimum person size those stages should trust (report it as the justification for
`weapon.min_person_px` and the action recogniser's inputs).

    python scripts/measure_pose.py --clips data/recordings/cam1/continuous --fps 2 --out runs/pose_size.json
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

VIDEO_EXT = {".mp4", ".avi", ".mov", ".mkv", ".m4v"}
GROUPS = {"wrists": ("left_wrist", "right_wrist"), "shoulders": ("left_shoulder", "right_shoulder"),
          "hips": ("left_hip", "right_hip")}
BINS = [0, 40, 60, 80, 120, 160, 240, 360, 10_000]


def bin_of(h: float) -> str:
    for lo, hi in zip(BINS[:-1], BINS[1:]):
        if lo <= h < hi:
            return f"{lo}-{hi if hi < 10_000 else ''}px"
    return "?"


def tally(poses, stats, kpt_conf: float) -> None:
    for p in poses:
        x1, y1, x2, y2 = p["bbox"]
        b = stats[bin_of(y2 - y1)]
        b["people"] += 1
        for g, names in GROUPS.items():
            b[g] += sum(1 for n in names if p["kpts"].get(n) and p["kpts"][n][2] >= kpt_conf) / len(names)


def main(argv=None) -> dict:
    import cv2

    from core.analysis.pose import PoseAnalyzer
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--clips", required=True)
    ap.add_argument("--model", default=str(ROOT / "models" / "yolov8n-pose.pt"))
    ap.add_argument("--fps", type=float, default=2.0)
    ap.add_argument("--kpt-conf", type=float, default=0.3)
    ap.add_argument("--out", default="runs/pose_size.json")
    args = ap.parse_args(argv)
    pose = PoseAnalyzer(args.model)
    stats = defaultdict(lambda: defaultdict(float))
    for clip in sorted(p for p in Path(args.clips).rglob("*") if p.suffix.lower() in VIDEO_EXT):
        cap = cv2.VideoCapture(str(clip))
        step = max(1, int(round((cap.get(cv2.CAP_PROP_FPS) or 25) / args.fps)))
        i = 0
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if i % step == 0:
                tally(pose.detect(frame), stats, args.kpt_conf)
            i += 1
        cap.release()
    report = {b: {"people": int(s["people"]), **{g: round(s[g] / s["people"], 3) for g in GROUPS}}
              for b, s in sorted(stats.items(), key=lambda kv: int(kv[0].split("-")[0])) if s["people"]}
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(report, indent=2))
    for b, r in report.items():
        print(f"{b:>12}  people {r['people']:6d}  wrists {r['wrists']:.2f}  shoulders {r['shoulders']:.2f}  hips {r['hips']:.2f}")
    return report


if __name__ == "__main__":
    main()
