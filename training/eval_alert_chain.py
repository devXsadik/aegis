#!/usr/bin/env python3
"""Alert-chain ablation: what each weapon guard buys, in false alarms per hour and time to alert.

The pipeline never alerts on a raw detection. Between the model and the dashboard sit, in order
(core/pipeline/stages/output.py):

    L0  detector          any box >= conf raises an alarm
    L1  + size guards     tiny boxes, boxes covering the frame, per-class minimum (WeaponScreen)
    L2  + person / hand   box assigned to a person; must fit the person; unheld or hands-hidden
                          hits need a higher score (WeaponScreen.screen)
    L3  + N-of-W          4 of the last 6 frames per person (+ 2 strong hits) (WeaponConfirmer)
    L4  + fixtures        unheld boxes still in one spot for 20 s stop counting (StaticObjectFilter)

The clips are run once (weapon boxes, people with ByteTrack ids, poses: cached), then replayed
through each level with the settings from config/config.yaml `weapon:` (weapon_guards). Same
clip layout and scoring as training/eval_video.py:

    python -m training.eval_alert_chain --model best.pt --clips data/eval/weapon_video --out runs/alert_chain

Output: chain.csv / chain.json, one row per level: false alarms / hour on weapon-free video,
share of weapon events alerted, median / p90 delay.
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np

from training.eval_video import VIDEO_EXT, read_intervals

LEVELS = ["L0 detector", "L1 + size guards", "L2 + person/hand screen", "L3 + N-of-W confirmation",
          "L4 + fixture filter"]


class _Track:
    def __init__(self, tid, box):
        self.track_id, self._box = tid, box

    def to_ltrb(self):
        return self._box

    def is_confirmed(self):
        return True


def cache_clip(path: Path, predictor, people_model, pose, fps: float) -> dict:
    """[{t, weapons: [{bbox, score, class_name}], tracks: {id: box}, poses: {id: {bbox, kpts}}}]"""
    import cv2

    from core.analysis.pose import assign_poses
    from core.tracking.tracker import ByteTrackBackend
    tracker = ByteTrackBackend(max_age=int(2 * fps))
    cap = cv2.VideoCapture(str(path))
    vfps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    step = max(1, int(round(vfps / fps)))
    frames, i = [], 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        if i % step == 0:
            r = people_model(frame, conf=0.4, classes=[0], verbose=False)[0]
            boxes = r.boxes.xyxy.cpu().numpy().tolist()
            tracks = tracker.update(boxes, r.boxes.conf.cpu().numpy().tolist(), [0] * len(boxes), frame)
            tr = {t.track_id: [float(v) for v in t.to_ltrb()] for t in tracks}
            poses = assign_poses(pose.detect(frame), [_Track(k, v) for k, v in tr.items()]) if pose else {}
            weapons = [{"class_name": k, "score": s, "bbox": [x1, y1, x2, y2]}
                       for k, s, x1, y1, x2, y2 in predictor(frame)]
            frames.append({"t": round(i / vfps, 3), "shape": list(frame.shape[:2]), "weapons": weapons, "tracks": tr,
                           "poses": {k: {"bbox": [float(v) for v in p["bbox"]],
                                         "kpts": {n: [float(c) for c in xyz] for n, xyz in p["kpts"].items()}}
                                     for k, p in poses.items()}})
        i += 1
    cap.release()
    return {"frames": frames, "duration": i / vfps}


def alarms(frames: List[dict], level: int, conf: float, weapon_cfg: dict, cooldown_s: float) -> List[float]:
    """Alarm times for one clip with the guards up to `level` switched on."""
    from core.analysis.weapon_confirm import associate, weapon_guards
    screen, confirmer, static = weapon_guards(weapon_cfg)
    out: List[float] = []
    for f in frames:
        dets = [w for w in f["weapons"] if w["score"] >= conf]
        if level >= 1:
            dets = [w for w in dets if screen.big_enough(w) and screen.fits_frame(w, f["shape"])]
        fired = bool(dets)
        if level >= 2:
            tracks = [_Track(k, v) for k, v in f["tracks"].items()]
            assigned = screen.screen(associate(dets, tracks), tracks, f["poses"])
            fired = bool(assigned)
            if level >= 4:
                assigned = static.filter(assigned, f["t"])
                fired = bool(assigned)
            if level >= 3:
                fired = bool(confirmer.update(assigned))
        if fired and (not out or f["t"] - out[-1] >= cooldown_s):
            out.append(f["t"])
    return out


def score(clips: Dict[str, dict], level: int, conf: float, weapon_cfg: dict, cooldown_s: float, grace_s: float = 2.0) -> dict:
    neg_s = neg_alarms = 0.0
    caught = total = 0
    delays = []
    for c in clips.values():
        times = alarms(c["frames"], level, conf, weapon_cfg, cooldown_s)
        if not c["intervals"]:
            neg_s += c["duration"]
            neg_alarms += len(times)
            continue
        for start, end in c["intervals"]:
            total += 1
            hit = next((a for a in times if start <= a <= end + grace_s), None)
            if hit is not None:
                caught += 1
                delays.append(hit - start)
    hours = neg_s / 3600
    return {"level": LEVELS[level], "false_alarms_per_hour": neg_alarms / hours if hours else None,
            "negative_hours": round(hours, 3), "weapon_events": total,
            "event_recall": caught / total if total else None,
            "median_time_to_alert_s": float(np.median(delays)) if delays else None,
            "p90_time_to_alert_s": float(np.percentile(delays, 90)) if delays else None}


def main(argv: Optional[Sequence[str]] = None) -> List[dict]:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--model", required=True)
    ap.add_argument("--clips", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--mode", default="both", choices=["full", "tiles", "person_crop", "both"])
    ap.add_argument("--fps", type=float, default=5.0)
    ap.add_argument("--conf", type=float, default=0.4)
    ap.add_argument("--cooldown", type=float, default=30.0)
    ap.add_argument("--config", default="config/config.yaml")
    ap.add_argument("--person-model", default="models/yolov8s.pt")
    ap.add_argument("--pose-model", default="models/yolov8n-pose.pt")
    args = ap.parse_args(argv)
    from training.common import load_yaml
    weapon_cfg = load_yaml(args.config).get("weapon", {}) or {}
    out = Path(args.out)
    cache = out / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    clips_dir = Path(args.clips)
    intervals = read_intervals(clips_dir / "positive.csv")
    predictor = people = pose = None
    clips = {}
    for kind in ("negative", "positive"):
        for clip in sorted(p for p in (clips_dir / kind).glob("*") if p.suffix.lower() in VIDEO_EXT):
            if kind == "positive" and not intervals.get(clip.stem):
                continue
            cached = cache / f"{kind}__{clip.stem}.json"
            if cached.is_file():
                data = json.loads(cached.read_text())
            else:
                if predictor is None:
                    from ultralytics import YOLO

                    from core.analysis.pose import PoseAnalyzer
                    from training.eval_detector import Predictor
                    predictor = Predictor(args.model, mode=args.mode, min_conf=min(0.25, args.conf))
                    people = YOLO(args.person_model)
                    pose = PoseAnalyzer(args.pose_model)
                data = cache_clip(clip, predictor, people, pose, args.fps)
                cached.write_text(json.dumps(data))
            clips[f"{kind}/{clip.stem}"] = {**data, "intervals": intervals.get(clip.stem, []) if kind == "positive" else []}
    if not clips:
        raise SystemExit(f"No clips under {clips_dir}/negative or positive (+ positive.csv)")
    rows = [score(clips, lvl, args.conf, weapon_cfg, args.cooldown) for lvl in range(len(LEVELS))]
    with open(out / "chain.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    (out / "chain.json").write_text(json.dumps({"model": args.model, "mode": args.mode, "rows": rows}, indent=2))
    for r in rows:
        print(f"{r['level']:<28} FA/h {r['false_alarms_per_hour']}  recall {r['event_recall']}  "
              f"median delay {r['median_time_to_alert_s']}")
    return rows


if __name__ == "__main__":
    main()
