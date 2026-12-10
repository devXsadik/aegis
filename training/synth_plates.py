#!/usr/bin/env python3
"""Synthetic Bangladeshi number plates in the BRTA layout, labelled by construction.

Real labelled Bangla plates are scarce; the layout is fixed. So the recogniser is pre-trained on
rendered plates and fine-tuned on a few hundred real crops:

    top line     <city in Bangla> [মেট্রো] - <class letter>      e.g. ঢাকা মেট্রো-গ
    bottom line  <2 Bangla digits> - <4 Bangla digits>           e.g. ১২-৩৪৫৬

Each plate is rendered with a Bangla font (Pillow with libraqm shapes the conjuncts correctly:
check with --check-shaping), then degraded like a CCTV crop: perspective, rotation, downscale to
20-64 px tall and back, motion / Gaussian blur, noise, contrast, shadow, dirt, JPEG. Crops keep a
random margin like the plate detector's padded boxes.

    python -m training.synth_plates --out datasets/plates_synth --n 60000
    python -m training.synth_plates --out datasets/plates_synth --n 200 --fonts /path/NotoSansBengali-Bold.ttf

Output: <out>/{train,val,test}/images/*.png + labels.csv (file, city, metro, cls, series, number, text).
Splits never share a font when there are 3+ fonts (test = an unseen font), else are split by index.
"""

from __future__ import annotations

import argparse
import csv
import random
from pathlib import Path
from typing import List, Optional, Sequence

import numpy as np

FONT_GLOBS = [
    "/usr/share/fonts/**/NotoSansBengali*.ttf", "/usr/share/fonts/**/NotoSerifBengali*.ttf",
    "/usr/share/fonts/**/Lohit-Bengali*.ttf", "/usr/share/fonts/**/*Bangla*.tt[fc]",
    "/System/Library/Fonts/Supplemental/Bangla*.ttc", "/System/Library/Fonts/KohinoorBangla.ttc",
    "/Library/Fonts/*Bengali*.ttf", "C:/Windows/Fonts/Vrinda*.ttf", "C:/Windows/Fonts/Nirmala*.ttf",
]
# Cities that issue "মেট্রো" plates; the rest never carry the word.
METRO_CITIES = {"DHAKA", "CHATTOGRAM", "KHULNA", "RAJSHAHI", "SYLHET", "BARISHAL", "RANGPUR",
                "GAZIPUR", "MYMENSINGH", "NARAYANGANJ"}
# Plate colours (background, text). Private, commercial and government plates differ; the
# reader must not depend on colour, so all are drawn.
COLOURS = [((245, 245, 245), (15, 15, 15)), ((40, 120, 60), (245, 245, 245)),
           ((235, 225, 90), (20, 20, 20)), ((230, 230, 230), (30, 30, 30)), ((60, 60, 60), (235, 235, 235))]


def find_fonts(extra: Sequence[str] = ()) -> List[str]:
    import glob
    found = [str(Path(f)) for f in extra if Path(f).is_file()]
    for pattern in FONT_GLOBS:
        found += glob.glob(pattern, recursive=True)
    return list(dict.fromkeys(found))


def random_plate(rng: random.Random) -> dict:
    """A plate's fields, Dhaka-heavy like real traffic."""
    from core.analysis.bd_plate import CITIES, CLASS_BN
    cities = list(CITIES)
    city = "DHAKA" if rng.random() < 0.45 else rng.choice(cities)
    metro = city in METRO_CITIES and rng.random() < 0.8
    cls = rng.choice(sorted(set(CLASS_BN.values())))
    return {"city": city, "metro": metro, "cls": cls,
            "series": f"{rng.randint(10, 99)}", "number": f"{rng.randint(0, 9999):04d}"}


def plate_lines(p: dict) -> tuple:
    from core.analysis.bd_plate import CITY_BN, CLASS_EN, EN_TO_BN_DIGITS
    head = CITY_BN[p["city"]] + (" মেট্রো" if p["metro"] else "")
    top = f"{head}-{CLASS_EN[p['cls']]}"
    bottom = f"{p['series']}-{p['number']}".translate(EN_TO_BN_DIGITS)
    return top, bottom


def canonical(p: dict) -> str:
    head = [p["city"]] + (["METRO"] if p["metro"] else []) + [p["cls"]]
    return "-".join(head + [p["series"], p["number"]])


def _fit_font(path: str, text: str, max_w: int, max_h: int, index: int = 0):
    from PIL import ImageFont
    size = max_h
    while size > 8:
        try:
            font = ImageFont.truetype(path, size, index=index, layout_engine=ImageFont.Layout.RAQM)
        except Exception:
            font = ImageFont.truetype(path, size, index=index)
        x0, y0, x1, y1 = font.getbbox(text)
        if x1 - x0 <= max_w and y1 - y0 <= max_h:
            return font
        size -= 2
    return font


def render(p: dict, font_path: str, rng: random.Random) -> np.ndarray:
    """Clean plate, BGR uint8, ~2.2:1."""
    from PIL import Image, ImageDraw
    w, h = 440, 200
    bg, fg = rng.choice(COLOURS)
    img = Image.new("RGB", (w, h), bg)
    d = ImageDraw.Draw(img)
    d.rectangle([4, 4, w - 5, h - 5], outline=fg, width=rng.choice([3, 4, 6]))
    top, bottom = plate_lines(p)
    for text, (y_lo, y_hi), share in ((top, (12, 96), 0.86), (bottom, (100, 190), 0.9)):
        font = _fit_font(font_path, text, int(w * share), y_hi - y_lo)
        x0, y0, x1, y1 = font.getbbox(text)
        x = (w - (x1 - x0)) // 2 - x0 + rng.randint(-6, 6)
        y = y_lo + ((y_hi - y_lo) - (y1 - y0)) // 2 - y0
        d.text((x, y), text, fill=fg, font=font)
    return np.asarray(img)[:, :, ::-1].copy()


def degrade(img: np.ndarray, rng: random.Random) -> np.ndarray:
    """Make a clean render look like a plate crop from a CCTV frame."""
    import cv2
    h, w = img.shape[:2]
    # Margin: the detector's padded box includes some bumper / car body
    m = rng.uniform(0.02, 0.15)
    canvas = np.full((int(h * (1 + 2 * m)), int(w * (1 + 2 * m)), 3), rng.randint(20, 200), np.uint8)
    canvas += np.uint8(rng.randint(0, 30))
    oy, ox = (canvas.shape[0] - h) // 2, (canvas.shape[1] - w) // 2
    canvas[oy:oy + h, ox:ox + w] = img
    img = canvas
    h, w = img.shape[:2]
    # Perspective + small rotation
    j = 0.08
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    dst = src + np.float32([[rng.uniform(-j, j) * w, rng.uniform(-j, j) * h] for _ in range(4)])
    M = cv2.getPerspectiveTransform(src, dst)
    img = cv2.warpPerspective(img, M, (w, h), borderMode=cv2.BORDER_REPLICATE)
    # Lighting: contrast/brightness, a soft shadow band
    a, b = rng.uniform(0.6, 1.2), rng.uniform(-50, 30)
    img = np.clip(img.astype(np.float32) * a + b, 0, 255)
    if rng.random() < 0.4:
        x0 = rng.randint(0, w)
        shade = np.ones((h, w), np.float32)
        shade[:, x0:x0 + rng.randint(w // 6, w // 2)] = rng.uniform(0.4, 0.8)
        img = img * cv2.GaussianBlur(shade, (0, 0), 15)[:, :, None]
    if rng.random() < 0.3:                                    # dirt / mud specks
        for _ in range(rng.randint(3, 25)):
            cv2.circle(img, (rng.randint(0, w), rng.randint(0, h)), rng.randint(1, 6),
                       [rng.uniform(40, 120)] * 3, -1)
    img = img.astype(np.uint8)
    # Resolution: a far plate is 20-64 px tall (smaller ones are unreadable to people too)
    th = rng.randint(20, 64)
    small = cv2.resize(img, (max(8, int(w * th / h)), th), interpolation=cv2.INTER_AREA)
    if rng.random() < 0.25:
        k = rng.choice([3, 5])
        kernel = np.zeros((k, k), np.float32)
        kernel[k // 2, :] = 1.0 / k
        if rng.random() < 0.5:
            kernel = kernel.T
        small = cv2.filter2D(small, -1, kernel)
    elif rng.random() < 0.5:
        small = cv2.GaussianBlur(small, (0, 0), rng.uniform(0.3, 0.9))
    noise = np.random.default_rng(rng.randint(0, 2**31)).normal(0, rng.uniform(0, 12), small.shape)
    small = np.clip(small.astype(np.float32) + noise, 0, 255).astype(np.uint8)
    ok, enc = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, rng.randint(20, 90)])
    out = cv2.imdecode(enc, cv2.IMREAD_COLOR) if ok else small
    if rng.random() < 0.15:                                    # night IR: grey, washed
        g = cv2.cvtColor(out, cv2.COLOR_BGR2GRAY)
        out = cv2.cvtColor(cv2.equalizeHist(g), cv2.COLOR_GRAY2BGR)
    return out


def check_shaping(font_path: str) -> bool:
    """Pillow without libraqm draws Bangla conjuncts as separate letters; the plates would then
    not look like real ones. True when RAQM is available."""
    from PIL import features
    return bool(features.check("raqm"))


def assign_splits(fonts: List[str], n: int, val: float, test: float, rng: random.Random) -> List[tuple]:
    """[(split, font)] for n plates. With 3+ fonts the test split uses a font no other split sees."""
    out = []
    if len(fonts) >= 3:
        test_font = fonts[-1]
        rest = fonts[:-1]
        for i in range(n):
            if i < int(n * test):
                out.append(("test", test_font))
            else:
                out.append(("val" if rng.random() < val / max(1e-9, 1 - test) else "train", rng.choice(rest)))
    else:
        for i in range(n):
            r = i / max(1, n)
            split = "test" if r < test else "val" if r < test + val else "train"
            out.append((split, rng.choice(fonts)))
    return out


def generate(out: Path, n: int, fonts: List[str], seed: int = 13, val: float = 0.05, test: float = 0.05) -> dict:
    import cv2
    rng = random.Random(seed)
    counts = {"train": 0, "val": 0, "test": 0}
    writers = {}
    files = {}
    for split in counts:
        (out / split / "images").mkdir(parents=True, exist_ok=True)
        files[split] = open(out / split / "labels.csv", "w", newline="", encoding="utf-8")
        writers[split] = csv.writer(files[split])
        writers[split].writerow(["file", "city", "metro", "cls", "series", "number", "text"])
    try:
        for i, (split, font) in enumerate(assign_splits(fonts, n, val, test, rng)):
            p = random_plate(rng)
            img = degrade(render(p, font, rng), rng)
            name = f"{split}_{i:06d}.png"
            cv2.imwrite(str(out / split / "images" / name), img)
            writers[split].writerow([name, p["city"], int(p["metro"]), p["cls"], p["series"], p["number"], canonical(p)])
            counts[split] += 1
    finally:
        for f in files.values():
            f.close()
    return counts


def main(argv: Optional[Sequence[str]] = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--n", type=int, default=60000)
    ap.add_argument("--fonts", nargs="*", default=[], help="extra Bangla .ttf/.ttc files")
    ap.add_argument("--seed", type=int, default=13)
    ap.add_argument("--val", type=float, default=0.05)
    ap.add_argument("--test", type=float, default=0.05)
    ap.add_argument("--check-shaping", action="store_true")
    args = ap.parse_args(argv)
    fonts = find_fonts(args.fonts)
    if not fonts:
        raise SystemExit("No Bangla font found: pass --fonts (e.g. NotoSansBengali-Regular.ttf; "
                         "on Kaggle: apt-get install fonts-noto-core)")
    if not check_shaping(fonts[0]):
        msg = "Pillow has no libraqm: Bangla conjuncts will render wrongly (pip install Pillow with raqm, or apt-get install libraqm0)"
        if args.check_shaping:
            raise SystemExit(msg)
        print("WARNING:", msg)
    counts = generate(Path(args.out), args.n, fonts, args.seed, args.val, args.test)
    print(f"Fonts: {len(fonts)}  plates: {counts}  → {args.out}")
    return counts


if __name__ == "__main__":
    main()
