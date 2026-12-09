"""Bangladeshi plate reader built for the BRTA plate layout (no generic OCR).

A Bangladeshi plate has two lines: `<city> [মেট্রো]-<class letter>` over `<2 digits>-<4 digits>`.
The top line comes from a small closed set (city × metro × class letter), so it is *classified*;
only the bottom line is read character by character (CTC over the ten digits). One ONNX model
(`training/train_plate_ocr.py`, trained on `training/synth_plates.py` output then real crops)
has four outputs:

    city    (N, n_cities)       metro (N, 2)       cls (N, n_classes)       digits (N, T, 11)

and `models/plate_reader.labels.json` holds the city / class order it was trained with.

The reader runs on a tight plate crop (the plate detector's box), on CPU, in ~2 ms. It returns
the canonical text (`DHAKA-METRO-GA-12-3456`) and a confidence; `LicensePlateRecognizer` falls back
to EasyOCR when the confidence is low.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

import numpy as np

logger = logging.getLogger("HumanAnalysis")

MODEL_PATH = Path(__file__).resolve().parents[2] / "models" / "plate_reader.onnx"
INPUT_H, INPUT_W = 96, 192
BLANK = 0                                  # CTC blank; digit d is class d + 1
N_DIGIT_CLASSES = 11


def labels_path(model_path: Path) -> Path:
    return Path(model_path).with_suffix(".labels.json")


def default_vocab() -> dict:
    """City and class order used when training starts (from core.analysis.bd_plate)."""
    from core.analysis.bd_plate import CITIES, CLASS_BN
    return {"cities": list(CITIES), "classes": list(dict.fromkeys(CLASS_BN.values())),
            "input": [INPUT_H, INPUT_W]}


def preprocess(crop) -> np.ndarray:
    """BGR or grey plate crop → (1, 1, 96, 192) float32 in [0, 1]."""
    import cv2
    grey = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    grey = cv2.resize(grey, (INPUT_W, INPUT_H), interpolation=cv2.INTER_AREA if grey.shape[0] > INPUT_H
                      else cv2.INTER_CUBIC)
    return (grey.astype(np.float32) / 255.0)[None, None]


def _softmax(x: np.ndarray, axis: int = -1) -> np.ndarray:
    e = np.exp(x - x.max(axis=axis, keepdims=True))
    return e / e.sum(axis=axis, keepdims=True)


def ctc_greedy(logits: np.ndarray) -> Tuple[str, float]:
    """(T, 11) logits → digit string and the mean probability of the kept steps."""
    prob = _softmax(logits, -1)
    best = prob.argmax(-1)
    out, confs, prev = [], [], BLANK
    for t, k in enumerate(best):
        if k != BLANK and k != prev:
            out.append(str(int(k) - 1))
            confs.append(float(prob[t, k]))
        prev = k
    return "".join(out), (float(np.mean(confs)) if confs else 0.0)


def decode(outputs: Sequence[np.ndarray], vocab: dict) -> Tuple[Optional[str], float, dict]:
    """Model outputs for ONE plate → (canonical text or None, confidence, parts).

    The text is None unless exactly six digits were read: a plate with a digit missing must not
    look complete to the watchlist matcher. Confidence = the weakest of the three head
    probabilities and the mean digit probability."""
    city_l, metro_l, cls_l, dig_l = (np.asarray(o)[0] for o in outputs)
    pc, pm, pk = _softmax(city_l), _softmax(metro_l), _softmax(cls_l)
    city = vocab["cities"][int(pc.argmax())]
    metro = bool(pm.argmax() == 1)
    cls = vocab["classes"][int(pk.argmax())]
    digits, pd = ctc_greedy(dig_l)
    parts = {"city": city, "metro": metro, "cls": cls, "digits": digits,
             "p_city": float(pc.max()), "p_metro": float(pm.max()), "p_cls": float(pk.max()), "p_digits": pd}
    if len(digits) != 6:
        return None, 0.0, parts
    head = [city] + (["METRO"] if metro else []) + [cls]
    text = "-".join(head + [digits[:2], digits[2:]])
    conf = min(parts["p_city"], parts["p_metro"], parts["p_cls"], pd)
    return text, round(conf, 4), parts


class PlateNetReader:
    """Runs models/plate_reader.onnx (onnxruntime when installed, else OpenCV DNN)."""

    def __init__(self, model_path: Path = MODEL_PATH, min_conf: float = 0.5):
        self.model_path = Path(model_path)
        self.min_conf = min_conf
        lp = labels_path(self.model_path)
        self.vocab = json.loads(lp.read_text()) if lp.is_file() else default_vocab()
        self._sess = None
        self._net = None

    @property
    def available(self) -> bool:
        return self.model_path.is_file()

    def _run(self, blob: np.ndarray) -> List[np.ndarray]:
        if self._sess is None and self._net is None:
            try:
                import onnxruntime as ort
                self._sess = ort.InferenceSession(str(self.model_path), providers=["CPUExecutionProvider"])
            except ImportError:
                import cv2
                self._net = cv2.dnn.readNetFromONNX(str(self.model_path))
        if self._sess is not None:
            names = [o.name for o in self._sess.get_outputs()]
            out = self._sess.run(names, {self._sess.get_inputs()[0].name: blob})
            order = {n: o for n, o in zip(names, out)}
            return [order.get(k, out[i]) for i, k in enumerate(("city", "metro", "cls", "digits"))]
        self._net.setInput(blob)
        return self._net.forward(["city", "metro", "cls", "digits"])

    def read(self, crop) -> Tuple[Optional[str], float]:
        """Canonical plate text and confidence; (None, 0) for an unreadable crop."""
        if crop is None or getattr(crop, "size", 0) == 0:
            return None, 0.0
        try:
            text, conf, _ = decode(self._run(preprocess(crop)), self.vocab)
        except Exception as e:                           # never take the pipeline down for a plate
            logger.warning(f"PlateNet read failed: {e}")
            return None, 0.0
        return text, conf
