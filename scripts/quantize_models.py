#!/usr/bin/env python3
"""INT8 versions of the ONNX models for edge boxes, with the accuracy and speed they cost.

For each model: FP32 (as shipped) vs INT8 dynamic (weights only) vs INT8 static (weights +
activations, calibrated on real frames). Reported: ms per inference on this CPU (onnxruntime,
1 thread and all threads), file size, and agreement with FP32 on held-out inputs:

    embeddings (re-ID)       mean cosine similarity to the FP32 vector, and Rank-1 agreement
    classifiers (plate,      share of inputs with the same top class / same decoded plate
      fight, action)
    YOLO detectors           mAP50 from Ultralytics val when --val-data is given

    python scripts/quantize_models.py --images data/eval/calib_frames --out runs/quant \\
        --models reid,plate,weapon --val-data datasets/exp/E3/data.yaml

--images: 100-300 frames from your own cameras (calibration must look like deployment).
Outputs go to <out>/<name>.int8.onnx; nothing in models/ is replaced.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

IMG_EXT = {".jpg", ".jpeg", ".png", ".bmp"}


def _letterbox(img, size: int = 640) -> np.ndarray:
    import cv2
    h, w = img.shape[:2]
    r = size / max(h, w)
    canvas = np.full((size, size, 3), 114, np.uint8)
    nh, nw = int(round(h * r)), int(round(w * r))
    canvas[(size - nh) // 2:(size - nh) // 2 + nh, (size - nw) // 2:(size - nw) // 2 + nw] = cv2.resize(img, (nw, nh))
    return (canvas[:, :, ::-1].astype(np.float32) / 255.0).transpose(2, 0, 1)[None]


def _reid(img) -> np.ndarray:
    import cv2

    from core.tracking.cross_camera import _MEAN, _STD
    return ((cv2.dnn.blobFromImage(img, 1 / 255.0, (128, 256), swapRB=True) - _MEAN) / _STD).astype(np.float32)


def _plate(img) -> np.ndarray:
    from core.analysis.plate_reader import preprocess
    h, w = img.shape[:2]                   # calibration frames are scenes: use the lower middle, plate-like
    return preprocess(img[h // 2:, w // 4: 3 * w // 4])


def _skeleton(img) -> np.ndarray:
    rng = np.random.default_rng(int(img.sum()) % 2**31)
    x = np.zeros((1, 2, 100, 17, 3), np.float32)
    x[..., :2] = rng.uniform(-0.6, 0.6, (1, 2, 1, 17, 2)) + rng.normal(0, 0.02, (1, 2, 100, 17, 2))
    x[..., 2] = rng.uniform(0.3, 1.0, (1, 2, 100, 17))
    return x


MODELS: Dict[str, dict] = {
    "reid": {"path": "models/person_reid_youtu_2021nov.onnx", "prep": _reid, "kind": "embedding"},
    "plate": {"path": "models/plate_reader.onnx", "prep": _plate, "kind": "plate"},
    "weapon": {"path": "models/weapon_yolo.onnx", "prep": _letterbox, "kind": "yolo"},
    "fight": {"path": "models/fight_stgcn.onnx", "prep": _skeleton, "kind": "classifier"},
    "action": {"path": "models/action_stgcn_ntu60.onnx", "prep": _skeleton, "kind": "classifier"},
}


class Reader:
    """onnxruntime CalibrationDataReader over preprocessed frames."""

    def __init__(self, name: str, batches: List[np.ndarray]):
        self.name, self.it = name, iter(batches)

    def get_next(self):
        b = next(self.it, None)
        return None if b is None else {self.name: b}


def session(path: Path, threads: int = 0):
    import onnxruntime as ort
    o = ort.SessionOptions()
    if threads:
        o.intra_op_num_threads = threads
    return ort.InferenceSession(str(path), o, providers=["CPUExecutionProvider"])


def bench(path: Path, inputs: List[np.ndarray], threads: int) -> float:
    s = session(path, threads)
    name = s.get_inputs()[0].name
    for x in inputs[:3]:
        s.run(None, {name: x})
    t0 = time.perf_counter()
    for x in inputs:
        s.run(None, {name: x})
    return 1000 * (time.perf_counter() - t0) / max(1, len(inputs))


def outputs(path: Path, inputs: List[np.ndarray]) -> List[List[np.ndarray]]:
    s = session(path)
    name = s.get_inputs()[0].name
    return [s.run(None, {name: x}) for x in inputs]


def agreement(kind: str, ref: List[List[np.ndarray]], got: List[List[np.ndarray]]) -> dict:
    if kind == "embedding":
        a = np.stack([r[0].ravel() for r in ref])
        b = np.stack([g[0].ravel() for g in got])
        a /= np.linalg.norm(a, axis=1, keepdims=True) + 1e-9
        b /= np.linalg.norm(b, axis=1, keepdims=True) + 1e-9
        cos = float((a * b).sum(1).mean())
        rank1 = float(np.mean((b @ a.T).argmax(1) == np.arange(len(a)))) if len(a) > 1 else None
        return {"mean_cosine_to_fp32": cos, "self_rank1": rank1}
    if kind == "plate":
        from core.analysis.plate_reader import decode, default_vocab
        vocab = default_vocab()
        same = [decode(r, vocab)[2] == decode(g, vocab)[2] for r, g in zip(ref, got)]
        return {"same_decoded_parts": float(np.mean(same))}
    if kind == "classifier":
        return {"same_top1": float(np.mean([r[0].argmax() == g[0].argmax() for r, g in zip(ref, got)])),
                "max_abs_logit_diff": float(max(np.abs(r[0] - g[0]).max() for r, g in zip(ref, got)))}
    return {"max_abs_output_diff": float(max(np.abs(r[0] - g[0]).max() for r, g in zip(ref, got)))}


def yolo_map(path: Path, data: str) -> Optional[float]:
    try:
        from ultralytics import YOLO
        return float(YOLO(str(path), task="detect").val(data=data, imgsz=640, batch=1, verbose=False, plots=False).box.map50)
    except Exception as e:                                    # report, don't stop the other models
        print(f"val failed for {path.name}: {e}")
        return None


def quantize(name: str, spec: dict, frames: list, out: Path, val_data: Optional[str]) -> dict:
    from onnxruntime.quantization import QuantFormat, QuantType, quantize_dynamic, quantize_static
    from onnxruntime.quantization.shape_inference import quant_pre_process
    src = ROOT / spec["path"]
    if not src.is_file():
        return {"skipped": f"{spec['path']} not found"}
    prep: Callable = spec["prep"]
    inputs = [prep(f) for f in frames]
    calib, held = inputs[: len(inputs) // 2] or inputs, inputs[len(inputs) // 2:] or inputs
    out.mkdir(parents=True, exist_ok=True)
    pre = out / f"{name}.pre.onnx"
    try:
        quant_pre_process(str(src), str(pre))
    except Exception:
        pre = src
    dyn, sta = out / f"{name}.int8-dynamic.onnx", out / f"{name}.int8.onnx"
    quantize_dynamic(str(pre), str(dyn), weight_type=QuantType.QInt8)
    in_name = session(src).get_inputs()[0].name
    # Per-channel QDQ needs opset >= 13; older exports (the OpenCV-zoo re-ID model) get per-tensor QOperator.
    for fmt, per_channel in ((QuantFormat.QDQ, True), (QuantFormat.QOperator, False)):
        try:
            quantize_static(str(pre), str(sta), Reader(in_name, calib), quant_format=fmt,
                            activation_type=QuantType.QUInt8, weight_type=QuantType.QInt8, per_channel=per_channel)
            session(sta)
            break
        except Exception as e:
            print(f"{name}: static {fmt.name} per_channel={per_channel} failed ({str(e)[:120]})")
            sta.unlink(missing_ok=True)
    ref = outputs(src, held)
    res = {}
    for label, path in (("fp32", src), ("int8_dynamic", dyn), ("int8_static", sta)):
        if not path.is_file():
            res[label] = {"failed": True}
            continue
        try:
            session(path)
        except Exception as e:
            res[label] = {"failed": str(e)[:200]}
            continue
        row = {"size_mb": round(path.stat().st_size / 1e6, 2), "ms_1_thread": bench(path, held, 1),
               "ms_all_threads": bench(path, held, 0)}
        if label != "fp32":
            row.update(agreement(spec["kind"], ref, outputs(path, held)))
        if spec["kind"] == "yolo" and val_data:
            row["mAP50"] = yolo_map(path, val_data)
        res[label] = row
    return res


def main(argv: Optional[Sequence[str]] = None) -> dict:
    import cv2
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--images", required=True, help="frames from your cameras (calibration + held-out)")
    ap.add_argument("--models", default="reid,plate,weapon,fight,action")
    ap.add_argument("--out", default="runs/quant")
    ap.add_argument("--max-images", type=int, default=200)
    ap.add_argument("--val-data", help="YOLO data.yaml for detector mAP50 before / after")
    args = ap.parse_args(argv)
    paths = sorted(p for p in Path(args.images).rglob("*") if p.suffix.lower() in IMG_EXT)[: args.max_images]
    frames = [f for f in (cv2.imread(str(p)) for p in paths) if f is not None]
    if len(frames) < 4:
        raise SystemExit("need at least 4 calibration frames")
    report = {}
    for name in args.models.split(","):
        report[name] = quantize(name, MODELS[name], frames, Path(args.out), args.val_data)
        print(name, json.dumps(report[name], indent=1))
    Path(args.out).mkdir(parents=True, exist_ok=True)
    (Path(args.out) / "quant.json").write_text(json.dumps(report, indent=2))
    return report


if __name__ == "__main__":
    main()
