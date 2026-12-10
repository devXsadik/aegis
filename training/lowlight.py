#!/usr/bin/env python3
"""Night robustness for a YOLO detector (D2): low-light training copies + a night-only test split.

Dhaka CCTV at night is dark, noisy, often IR (grey) and blurred by long exposures. Two tools:

    augment   add low-light copies of the training images (labels unchanged): gamma darkening,
              sensor noise that grows as light falls, motion blur, sodium-lamp colour cast or
              IR grey. Test / val are never touched.
    night     a test split of only the dark images of a dataset (mean brightness under --max-v),
              so "+ low-light aug" is scored on night frames, not hidden in a day-heavy average.

    python -m training.lowlight augment --data datasets/bd_vehicles --out datasets/bd_vehicles_night --copies 1
    python -m training.lowlight night --data datasets/bd_vehicles --split test --max-v 70
    python -m training.train_detector --data datasets/bd_vehicles_night --config training/configs/detector.yaml
    # then score baseline and +aug models on images/test_night with eval tooling (split test_night)
"""

from __future__ import annotations

import argparse
import random
import shutil
from pathlib import Path
from typing import Optional, Sequence

import numpy as np

IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp"}


def darken(img: np.ndarray, rng: random.Random) -> np.ndarray:
    """One plausible night version of a day frame."""
    import cv2
    x = img.astype(np.float32) / 255.0
    gamma = rng.uniform(1.8, 3.5)                    # darker, contrast in the shadows lost
    x = np.power(x, gamma) * rng.uniform(0.5, 0.9)
    if rng.random() < 0.3:                           # IR camera: grey, flat
        g = cv2.cvtColor((x * 255).astype(np.uint8), cv2.COLOR_BGR2GRAY).astype(np.float32) / 255
        x = np.repeat(g[..., None], 3, axis=2) * rng.uniform(1.2, 2.0)
    elif rng.random() < 0.5:                         # sodium street light
        x *= np.array([0.6, 0.85, 1.15], np.float32)
    level = float(x.mean())
    sigma = 0.02 + 0.08 * (1 - min(1.0, level * 4))  # darker → noisier (sensor gain)
    noise = np.random.default_rng(rng.randint(0, 2**31)).normal(0, sigma, x.shape).astype(np.float32)
    x = np.clip(x + noise, 0, 1)
    out = (x * 255).astype(np.uint8)
    if rng.random() < 0.4:                           # long exposure
        k = rng.choice([3, 5, 7])
        kernel = np.zeros((k, k), np.float32)
        kernel[k // 2] = 1.0 / k
        out = cv2.filter2D(out, -1, kernel)
    return out


def brightness(img: np.ndarray) -> float:
    import cv2
    return float(cv2.cvtColor(img, cv2.COLOR_BGR2HSV)[..., 2].mean())


def augment(data: Path, out: Path, copies: int, seed: int) -> dict:
    import cv2
    rng = random.Random(seed)
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(data, out)
    n = 0
    for img_path in sorted((data / "images" / "train").iterdir()):
        if img_path.suffix.lower() not in IMG_EXT:
            continue
        img = cv2.imread(str(img_path))
        if img is None:
            continue
        lbl = data / "labels" / "train" / f"{img_path.stem}.txt"
        for c in range(copies):
            name = f"night{c}__{img_path.stem}"
            cv2.imwrite(str(out / "images" / "train" / f"{name}.jpg"), darken(img, rng), [cv2.IMWRITE_JPEG_QUALITY, 90])
            dst = out / "labels" / "train" / f"{name}.txt"
            shutil.copy2(lbl, dst) if lbl.is_file() else dst.write_text("")
            n += 1
    y = out / "data.yaml"
    if y.is_file():
        y.write_text("\n".join(f"path: {out.resolve()}" if line.startswith("path:") else line
                               for line in y.read_text().splitlines()) + "\n")
    return {"night_copies": n}


def night_split(data: Path, split: str, max_v: float) -> dict:
    """Link the dark images of `split` (and their labels) into images/<split>_night."""
    import cv2
    src_i, src_l = data / "images" / split, data / "labels" / split
    dst_i, dst_l = data / "images" / f"{split}_night", data / "labels" / f"{split}_night"
    dst_i.mkdir(parents=True, exist_ok=True)
    dst_l.mkdir(parents=True, exist_ok=True)
    kept = total = 0
    for p in sorted(src_i.iterdir()):
        if p.suffix.lower() not in IMG_EXT:
            continue
        total += 1
        img = cv2.imread(str(p))
        if img is not None and brightness(img) <= max_v:
            shutil.copy2(p, dst_i / p.name)
            lbl = src_l / f"{p.stem}.txt"
            shutil.copy2(lbl, dst_l / lbl.name) if lbl.is_file() else (dst_l / f"{p.stem}.txt").write_text("")
            kept += 1
    return {"split": f"{split}_night", "images": kept, "of": total}


def main(argv: Optional[Sequence[str]] = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("augment")
    a.add_argument("--data", required=True)
    a.add_argument("--out", required=True)
    a.add_argument("--copies", type=int, default=1)
    a.add_argument("--seed", type=int, default=13)
    n = sub.add_parser("night")
    n.add_argument("--data", required=True)
    n.add_argument("--split", default="test")
    n.add_argument("--max-v", type=float, default=70.0, help="mean HSV value (0-255) counted as night")
    args = ap.parse_args(argv)
    res = augment(Path(args.data), Path(args.out), args.copies, args.seed) if args.cmd == "augment" \
        else night_split(Path(args.data), args.split, args.max_v)
    print(res)
    return res


if __name__ == "__main__":
    main()
