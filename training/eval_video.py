#!/usr/bin/env python3
"""Video-level weapon alerts: false alarms per hour vs time-to-alert, for temporal confirmation rules (E7).

A per-frame detector that is right 99 % of the time still fires several times a minute at 5 fps.
The pipeline only alerts after `min_hits` of the last `window` sampled frames had a weapon
(`core/analysis/weapon_confirm.py`, 4-of-6 by default). This script measures what that rule buys:

    1. detect   run the model once over every clip (sampled at --fps), cache the boxes
    2. sweep    replay the cached boxes through each (conf, min_hits, window) rule

    python -m training.eval_video --model best.pt --clips data/eval/weapon_video \\
        --out runs/video_eval/E4 --mode both

Clip folder layout:
    <clips>/negative/*.mp4          weapon-free footage (people walking, phones, umbrellas, bags). Hours count.
    <clips>/positive/*.mp4          a weapon is visible at some point
    <clips>/positive.csv            clip,start_s,end_s   (when the weapon is visible; several rows per clip allowed)

Output: sweep.csv (one row per rule), sweep.json, tradeoff.png (false alarms/hour vs median
time-to-alert). An alarm, once raised, is not raised again for --cooldown seconds (one incident,
the way the dashboard dedupes).
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import defaultdict, deque
from pathlib import Path
from typing import Dict, List, Sequence

import numpy as np

VIDEO_EXT = {".mp4", ".avi", ".mov", ".mkv", ".m4v"}


def simulate(frames: Sequence[dict], conf: float, min_hits: int, window: int, cooldown_s: float = 30.0) -> List[float]:
    """Alarm times (s) for one clip. `frames` = [{"t": seconds, "scores": [box scores]}] in time order.
    A frame is a hit if any box scores >= conf; an alarm is raised when `min_hits` of the last
    `window` frames are hits, then nothing for `cooldown_s`."""
    recent = deque(maxlen=window)
    alarms: List[float] = []
    for f in frames:
        recent.append(any(s >= conf for s in f["scores"]))
        if sum(recent) >= min_hits and (not alarms or f["t"] - alarms[-1] >= cooldown_s):
            alarms.append(f["t"])
            recent.clear()
    return alarms


def score_rule(clips: Dict[str, dict], conf: float, min_hits: int, window: int, cooldown_s: float,
               grace_s: float = 2.0) -> dict:
    """One rule over all clips → false alarms / hour on negatives; on positives: share of weapon
    intervals alerted in time, and the delay from weapon visible to alert."""
    neg_seconds = neg_alarms = 0.0
    caught = total = 0
    delays = []
    pos_false = 0
    for c in clips.values():
        alarms = simulate(c["frames"], conf, min_hits, window, cooldown_s)
        if not c["intervals"]:
            neg_seconds += c["duration"]
            neg_alarms += len(alarms)
            continue
        used = set()
        for start, end in c["intervals"]:
            total += 1
            hit = next((a for a in alarms if start <= a <= end + grace_s), None)
            if hit is not None:
                caught += 1
                used.add(hit)
                delays.append(hit - start)
        pos_false += sum(1 for a in alarms if a not in used and not any(s <= a <= e + grace_s for s, e in c["intervals"]))
    hours = neg_seconds / 3600
    return {
        "conf": conf, "min_hits": min_hits, "window": window,
        "false_alarms_per_hour": (neg_alarms / hours) if hours else None,
        "negative_hours": round(hours, 3),
        "weapon_events": total, "events_alerted": caught,
        "event_recall": caught / total if total else None,
        "median_time_to_alert_s": float(np.median(delays)) if delays else None,
        "p90_time_to_alert_s": float(np.percentile(delays, 90)) if delays else None,
        "alarms_outside_weapon_time_in_positive_clips": pos_false,
    }


def read_intervals(path: Path) -> Dict[str, list]:
    out = defaultdict(list)
    if path.is_file():
        with open(path, newline="") as f:
            for row in csv.DictReader(f):
                out[Path(row["clip"]).stem].append((float(row["start_s"]), float(row["end_s"])))
    return out


def detect_clips(clips_dir: Path, predictor, fps: float, cache: Path) -> Dict[str, dict]:
    import cv2
    cache.mkdir(parents=True, exist_ok=True)
    intervals = read_intervals(clips_dir / "positive.csv")
    out = {}
    for kind in ("negative", "positive"):
        for clip in sorted(p for p in (clips_dir / kind).glob("*") if p.suffix.lower() in VIDEO_EXT):
            key = f"{kind}/{clip.stem}"
            cached = cache / f"{kind}__{clip.stem}.json"
            if cached.is_file():
                data = json.loads(cached.read_text())
            else:
                cap = cv2.VideoCapture(str(clip))
                vfps = cap.get(cv2.CAP_PROP_FPS) or 25.0
                step = max(1, int(round(vfps / fps)))
                frames, i = [], 0
                while True:
                    ok, frame = cap.read()
                    if not ok:
                        break
                    if i % step == 0:
                        frames.append({"t": round(i / vfps, 3), "scores": [round(b[1], 4) for b in predictor(frame)]})
                    i += 1
                cap.release()
                data = {"frames": frames, "duration": i / vfps}
                cached.write_text(json.dumps(data))
            if kind == "positive" and not intervals.get(clip.stem):
                print(f"WARNING: {clip.name} has no row in positive.csv; skipped")
                continue
            out[key] = {**data, "intervals": intervals.get(clip.stem, []) if kind == "positive" else []}
    return out


def sweep(clips: Dict[str, dict], confs, hits_windows, cooldown_s: float) -> List[dict]:
    return [score_rule(clips, c, h, w, cooldown_s) for c in confs for h, w in hits_windows]


def plot(rows: List[dict], path: Path) -> bool:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return False
    pts = [r for r in rows if r["false_alarms_per_hour"] is not None and r["median_time_to_alert_s"] is not None]
    if not pts:
        return False
    fig, ax = plt.subplots(figsize=(6, 4), dpi=150)
    for conf in sorted({r["conf"] for r in pts}):
        sub = sorted((r for r in pts if r["conf"] == conf), key=lambda r: r["median_time_to_alert_s"])
        ax.plot([r["median_time_to_alert_s"] for r in sub], [r["false_alarms_per_hour"] for r in sub],
                marker="o", label=f"conf {conf}")
        for r in sub:
            ax.annotate(f"{r['min_hits']}/{r['window']}", (r["median_time_to_alert_s"], r["false_alarms_per_hour"]),
                        fontsize=6, xytext=(3, 3), textcoords="offset points")
    ax.set_xlabel("median time to alert (s)")
    ax.set_ylabel("false alarms per hour (weapon-free video)")
    ax.set_title("Temporal confirmation: N of W frames")
    ax.legend(fontsize=7)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return True


def main(argv=None) -> List[dict]:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--model", required=True)
    ap.add_argument("--clips", required=True, help="folder with negative/, positive/, positive.csv")
    ap.add_argument("--out", required=True)
    ap.add_argument("--mode", default="both", choices=["full", "tiles", "person_crop", "both"])
    ap.add_argument("--fps", type=float, default=5.0, help="frames per second sampled (pipeline speed)")
    ap.add_argument("--confs", default="0.3,0.4,0.5,0.6")
    ap.add_argument("--rules", default="1/1,2/3,3/5,4/6,5/8,6/10", help="min_hits/window pairs")
    ap.add_argument("--cooldown", type=float, default=30.0)
    ap.add_argument("--device", default="cpu")
    args = ap.parse_args(argv)
    from training.eval_detector import Predictor
    out = Path(args.out)
    predictor = Predictor(args.model, mode=args.mode, min_conf=min(float(c) for c in args.confs.split(",")),
                          device=args.device)
    clips = detect_clips(Path(args.clips), predictor, args.fps, out / "cache")
    rules = [tuple(int(x) for x in r.split("/")) for r in args.rules.split(",")]
    rows = sweep(clips, [float(c) for c in args.confs.split(",")], rules, args.cooldown)
    with open(out / "sweep.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    (out / "sweep.json").write_text(json.dumps({"model": args.model, "mode": args.mode, "fps": args.fps, "rows": rows}, indent=2))
    plot(rows, out / "tradeoff.png")
    for r in rows:
        print(f"conf {r['conf']:.2f}  {r['min_hits']}/{r['window']:<3d}  FA/h {r['false_alarms_per_hour']}  "
              f"recall {r['event_recall']}  median delay {r['median_time_to_alert_s']}")
    return rows


if __name__ == "__main__":
    main()
