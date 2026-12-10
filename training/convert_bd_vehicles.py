#!/usr/bin/env python3
"""Bangladeshi road datasets (Pascal VOC XML, e.g. DhakaAI, Poribohon-BD) → one YOLO dataset in our
vehicle classes (D1). COCO has no CNG, leguna, easy-bike or rickshaw; these sets do.

    python -m training.convert_bd_vehicles --voc DhakaAI/train Poribohon-BD --own datasets/own_road_yolo \\
        --out datasets/bd_vehicles
    python -m training.train_detector --data datasets/bd_vehicles --config training/configs/detector.yaml \\
        --install models/vehicle_detect.pt

Every source class name is normalised (lower case, letters only) and mapped by CLASS_MAP; names
not in the map are counted and skipped (printed at the end so nothing is dropped silently).
Splits: by a hash of the image file name (val 10 %, test 10 %), so re-running gives the same split.
`--own`: a YOLO export of our own camera frames (dashboard / CVAT) in the same class names; its
frames go to test only when --own-test is given (the number that matters for deployment).
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Sequence

CLASSES = ["car", "suv", "microbus", "pickup", "bus", "truck", "covered_van", "cng", "easy_bike", "leguna",
           "motorcycle", "ambulance", "rickshaw", "bicycle"]
# normalised source name → our class (backend/services/vehicle_catalog.py TYPES + rickshaw, bicycle)
CLASS_MAP: Dict[str, str] = {
    "ambulance": "ambulance", "autorickshaw": "easy_bike", "easybike": "easy_bike", "batteryauto": "easy_bike",
    "bicycle": "bicycle", "bus": "bus", "minibus": "bus", "car": "car", "taxi": "car", "policecar": "car",
    "privatecar": "car", "garbagevan": "truck", "truck": "truck", "humanhauler": "leguna", "leguna": "leguna",
    "minivan": "microbus", "microbus": "microbus", "motorbike": "motorcycle", "motorcycle": "motorcycle",
    "scooter": "motorcycle", "pickup": "pickup", "rickshaw": "rickshaw", "suv": "suv", "jeep": "suv",
    "threewheelerscng": "cng", "threewheelers": "cng", "cng": "cng", "van": "covered_van", "coveredvan": "covered_van",
}
IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp"}


def norm(name: str) -> str:
    return re.sub(r"[^a-z]", "", (name or "").lower())


def split_of(name: str, val: float = 0.1, test: float = 0.1) -> str:
    h = int(hashlib.sha1(name.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return "test" if h < test else "val" if h < test + val else "train"


def parse_voc(xml_path: Path) -> tuple:
    """(image file name, width, height, [(name, x1, y1, x2, y2)])"""
    root = ET.parse(xml_path).getroot()
    size = root.find("size")
    w = float(size.findtext("width") or 0) if size is not None else 0.0
    h = float(size.findtext("height") or 0) if size is not None else 0.0
    objs = []
    for o in root.iter("object"):
        bb = o.find("bndbox")
        if bb is None:
            continue
        objs.append((o.findtext("name") or "", *(float(bb.findtext(k) or 0) for k in ("xmin", "ymin", "xmax", "ymax"))))
    return root.findtext("filename") or "", w, h, objs


def to_yolo(objs, w: float, h: float, skipped: Counter) -> List[str]:
    lines = []
    for name, x1, y1, x2, y2 in objs:
        cls = CLASS_MAP.get(norm(name))
        if cls is None:
            skipped[name] += 1
            continue
        x1, x2 = max(0.0, min(x1, x2)), min(w, max(x1, x2))
        y1, y2 = max(0.0, min(y1, y2)), min(h, max(y1, y2))
        if x2 - x1 < 2 or y2 - y1 < 2:
            continue
        lines.append(f"{CLASSES.index(cls)} {(x1 + x2) / 2 / w:.6f} {(y1 + y2) / 2 / h:.6f} {(x2 - x1) / w:.6f} {(y2 - y1) / h:.6f}")
    return lines


def find_image(xml_path: Path, filename: str) -> Optional[Path]:
    cands = [xml_path.parent / filename, xml_path.parent.parent / "JPEGImages" / filename,
             xml_path.parent.parent / "images" / filename]
    cands += [xml_path.with_suffix(e) for e in IMG_EXT]
    return next((c for c in cands if c.is_file()), None)


def convert(voc_roots: Sequence[str], out: Path, own: Optional[str] = None, own_test: bool = False) -> dict:
    import cv2
    if out.exists():
        shutil.rmtree(out)
    for s in ("train", "val", "test"):
        (out / "images" / s).mkdir(parents=True)
        (out / "labels" / s).mkdir(parents=True)
    skipped, counts, per_class = Counter(), Counter(), Counter()
    for root in voc_roots:
        tag = norm(Path(root).name) or "src"
        for xml in sorted(Path(root).rglob("*.xml")):
            fname, w, h, objs = parse_voc(xml)
            img = find_image(xml, fname or xml.stem + ".jpg")
            if img is None:
                continue
            if not (w and h):
                im = cv2.imread(str(img))
                if im is None:
                    continue
                h, w = im.shape[:2]
            lines = to_yolo(objs, w, h, skipped)
            name = f"{tag}__{img.stem}"
            split = split_of(name)
            shutil.copy2(img, out / "images" / split / f"{name}{img.suffix.lower()}")
            (out / "labels" / split / f"{name}.txt").write_text("\n".join(lines) + ("\n" if lines else ""))
            counts[split] += 1
            per_class.update(CLASSES[int(line.split()[0])] for line in lines)
    if own:
        for src in sorted((Path(own) / "images").rglob("*")):
            if src.suffix.lower() not in IMG_EXT:
                continue
            lbl = next((Path(own) / "labels").rglob(f"{src.stem}.txt"), None)
            name = f"own__{src.stem}"
            split = "test" if own_test else split_of(name)
            shutil.copy2(src, out / "images" / split / f"{name}{src.suffix.lower()}")
            shutil.copy2(lbl, out / "labels" / split / f"{name}.txt") if lbl else \
                (out / "labels" / split / f"{name}.txt").write_text("")
            counts[split] += 1
    (out / "data.yaml").write_text(f"path: {out.resolve()}\ntrain: images/train\nval: images/val\ntest: images/test\n"
                                   + "names:\n" + "".join(f"  {i}: {c}\n" for i, c in enumerate(CLASSES)))
    return {"images": dict(counts), "boxes_per_class": dict(per_class), "skipped_classes": dict(skipped)}


def main(argv: Optional[Sequence[str]] = None) -> dict:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--voc", nargs="+", required=True, help="folders with Pascal VOC .xml + images")
    ap.add_argument("--own", help="YOLO export of our own frames (same class names)")
    ap.add_argument("--own-test", action="store_true", help="own frames are the test split")
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    res = convert(args.voc, Path(args.out), args.own, args.own_test)
    print(res)
    return res


if __name__ == "__main__":
    main()
