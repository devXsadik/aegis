#!/usr/bin/env python3
"""Is a detector score of 0.7 right 70 % of the time? Temperature scaling for the weapon detector.

The thresholds in config.yaml (0.4 to count, 0.55 hands hidden, 0.65 unheld, 0.7 strong) treat
scores as probabilities. YOLO scores are not calibrated, so those numbers mean different things
for different models. This fits one temperature T on the val split (score' = sigmoid(logit(score)/T),
Guo et al. 2017), and reports Expected Calibration Error and a reliability diagram before / after
on the test split. A detection is "correct" when it matches a ground-truth weapon at IoU >= 0.5
(class-agnostic: the alert does not use the type).

    python -m training.calibration --model best.pt --data datasets/exp/E3 --out runs/calibration/E4

Apply with `weapon.score_temperature: <T>` in config.yaml (core/detectors/weapon_detector.py
rescales every score before any threshold) only after re-checking the thresholds on video.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Optional, Sequence, Tuple

import numpy as np


def logit(p: np.ndarray) -> np.ndarray:
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return np.log(p / (1 - p))


def apply_temperature(p, T: float):
    return 1.0 / (1.0 + np.exp(-logit(np.asarray(p, float)) / T))


def fit_temperature(scores: np.ndarray, correct: np.ndarray) -> float:
    """T minimising the negative log-likelihood of `correct` under the rescaled scores."""
    from scipy.optimize import minimize_scalar
    z, y = logit(scores), correct.astype(float)

    def nll(logT):
        q = np.clip(1 / (1 + np.exp(-z / np.exp(logT))), 1e-9, 1 - 1e-9)
        return -np.mean(y * np.log(q) + (1 - y) * np.log(1 - q))
    res = minimize_scalar(nll, bounds=(np.log(0.05), np.log(20)), method="bounded")
    return float(np.exp(res.x))


def ece(scores: np.ndarray, correct: np.ndarray, bins: int = 15) -> Tuple[float, list]:
    """Expected calibration error + per-bin (mean score, accuracy, count)."""
    edges = np.linspace(0, 1, bins + 1)
    total, rows = 0.0, []
    for lo, hi in zip(edges[:-1], edges[1:]):
        m = (scores > lo) & (scores <= hi)
        if not m.any():
            continue
        conf, acc = float(scores[m].mean()), float(correct[m].mean())
        total += m.sum() / len(scores) * abs(conf - acc)
        rows.append((conf, acc, int(m.sum())))
    return float(total), rows


def collect(model: str, data: Path, split: str, mode: str, min_conf: float) -> Tuple[np.ndarray, np.ndarray]:
    """(scores, matched) of every detection >= min_conf on one split."""
    import cv2

    from training.detection_metrics import _agnostic, _match
    from training.eval_detector import Predictor, load_split
    pred = Predictor(model, mode=mode, min_conf=min_conf)
    gts, preds = {}, {}
    for path, g in load_split(data, split):
        gts[path.name] = g
        preds[path.name] = pred(cv2.imread(str(path)))
    scores, tps, _ = _match(_agnostic(gts), _agnostic(preds), "weapon", 0.5)
    return scores, tps


def plot(before, after, path: Path) -> None:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return
    fig, ax = plt.subplots(figsize=(4.5, 4.5), dpi=150)
    ax.plot([0, 1], [0, 1], ls="--", c="grey", lw=1)
    for rows, label in ((before, "raw"), (after, "temperature-scaled")):
        ax.plot([r[0] for r in rows], [r[1] for r in rows], marker="o", label=label)
    ax.set_xlabel("detector score")
    ax.set_ylabel("share of detections that are real weapons")
    ax.legend()
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def main(argv: Optional[Sequence[str]] = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--model", required=True)
    ap.add_argument("--data", required=True)
    ap.add_argument("--mode", default="full")
    ap.add_argument("--min-conf", type=float, default=0.05)
    ap.add_argument("--out", default="runs/calibration")
    args = ap.parse_args(argv)
    data, out = Path(args.data), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    s_val, y_val = collect(args.model, data, "val", args.mode, args.min_conf)
    s_test, y_test = collect(args.model, data, "test", args.mode, args.min_conf)
    T = fit_temperature(s_val, y_val)
    e0, rows0 = ece(s_test, y_test)
    e1, rows1 = ece(apply_temperature(s_test, T), y_test)
    res = {"temperature": T, "test_ece_raw": e0, "test_ece_scaled": e1, "val_detections": len(s_val),
           "test_detections": len(s_test),
           # what the config thresholds mean after scaling
           "thresholds_after_scaling": {str(t): float(apply_temperature([t], T)[0]) for t in (0.4, 0.55, 0.65, 0.7)}}
    plot(rows0, rows1, out / "reliability.png")
    (out / "calibration.json").write_text(json.dumps({**res, "bins_raw": rows0, "bins_scaled": rows1}, indent=2))
    print(json.dumps(res, indent=2))
    return res


if __name__ == "__main__":
    main()
