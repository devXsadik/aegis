"""Detection metrics in plain numpy: COCO-style mAP, recall by object size, false alarms.

Why not only Ultralytics' `model.val()`: the experiments compare things `val()` cannot score on one
footing — a zero-shot YOLO-World model with text prompts (B1), a model trained on someone else's
classes (B2), a 10-class model scored on 3 kinds (E1), and inference strategies that are not one
forward pass (full frame vs SAHI-style tiles vs person crops, E6). All of them are turned into
boxes with a kind (blade / firearm / blunt) and scored here, on the same test images.

Boxes are (x1, y1, x2, y2) in pixels of the original image.

    gts   = {image_id: [(cls, x1, y1, x2, y2), ...]}           # an empty list = weapon-free image
    preds = {image_id: [(cls, score, x1, y1, x2, y2), ...]}
    evaluate(gts, preds, classes=["blade", "firearm", "blunt"], conf=0.4)
"""

from __future__ import annotations

from typing import Dict, List, Sequence

import numpy as np

IOU_THRESHOLDS = np.linspace(0.5, 0.95, 10)

# Object size = sqrt(box area) in pixels of the original frame. On a 1080p CCTV frame a held
# knife at 6-10 m is ~15-30 px: the "tiny" and "small" bins are the ones the P2 head is for.
SIZE_BINS = (("tiny <16px", 0, 16), ("small 16-32px", 16, 32), ("medium 32-64px", 32, 64), ("large >=64px", 64, 1e9))


def size_of(box) -> float:
    return float(np.sqrt(max(0.0, box[2] - box[0]) * max(0.0, box[3] - box[1])))


def size_bin(box) -> str:
    s = size_of(box)
    for name, lo, hi in SIZE_BINS:
        if lo <= s < hi:
            return name
    return SIZE_BINS[-1][0]


def iou_matrix(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """IoU of every box in a (N,4) with every box in b (M,4) → (N,M)."""
    if len(a) == 0 or len(b) == 0:
        return np.zeros((len(a), len(b)))
    a = np.asarray(a, float)[:, None, :]
    b = np.asarray(b, float)[None, :, :]
    ix = np.clip(np.minimum(a[..., 2], b[..., 2]) - np.maximum(a[..., 0], b[..., 0]), 0, None)
    iy = np.clip(np.minimum(a[..., 3], b[..., 3]) - np.maximum(a[..., 1], b[..., 1]), 0, None)
    inter = ix * iy
    area_a = (a[..., 2] - a[..., 0]) * (a[..., 3] - a[..., 1])
    area_b = (b[..., 2] - b[..., 0]) * (b[..., 3] - b[..., 1])
    return inter / np.maximum(area_a + area_b - inter, 1e-9)


def average_precision(recall: np.ndarray, precision: np.ndarray) -> float:
    """COCO 101-point interpolated AP from a PR curve (scores sorted high → low)."""
    if len(recall) == 0:
        return 0.0
    mpre = np.concatenate([[0.0], precision, [0.0]])
    mrec = np.concatenate([[0.0], recall, [1.0]])
    mpre = np.flip(np.maximum.accumulate(np.flip(mpre)))       # precision envelope
    points = np.linspace(0, 1, 101)
    idx = np.searchsorted(mrec, points, side="left")
    return float(np.mean([mpre[i] if i < len(mpre) else 0.0 for i in idx]))


def _match(gts: Dict, preds: Dict, cls, thr: float):
    """Greedy COCO matching for one class at one IoU threshold.
    → (scores sorted high→low, tp flags, number of ground-truth boxes)."""
    records = []
    npos = 0
    for img in set(gts) | set(preds):
        g = np.array([b[1:5] for b in gts.get(img, []) if b[0] == cls], float).reshape(-1, 4)
        p = sorted((b for b in preds.get(img, []) if b[0] == cls), key=lambda b: -b[1])
        npos += len(g)
        if not p:
            continue
        ious = iou_matrix(np.array([b[2:6] for b in p], float), g)
        taken = np.zeros(len(g), bool)
        for i, b in enumerate(p):
            tp = False
            if len(g):
                cand = np.where(~taken, ious[i], -1.0)
                j = int(np.argmax(cand))
                if cand[j] >= thr:
                    taken[j] = True
                    tp = True
            records.append((b[1], tp))
    records.sort(key=lambda r: -r[0])
    scores = np.array([r[0] for r in records], float)
    tps = np.array([r[1] for r in records], bool)
    return scores, tps, npos


def class_ap(gts: Dict, preds: Dict, cls, thr: float) -> float:
    scores, tps, npos = _match(gts, preds, cls, thr)
    if npos == 0:
        return float("nan")
    tp = np.cumsum(tps)
    fp = np.cumsum(~tps)
    recall = tp / npos
    precision = tp / np.maximum(tp + fp, 1e-9)
    return average_precision(recall, precision)


def _agnostic(d: Dict) -> Dict:
    return {k: [("weapon", *b[1:]) for b in v] for k, v in d.items()}


def recall_by_size(gts: Dict, preds: Dict, conf: float, thr: float = 0.5, agnostic: bool = True) -> Dict[str, dict]:
    """Share of ground-truth weapons found (IoU >= thr, score >= conf), per size bin. Class-agnostic
    by default: the alert fires on any weapon kind."""
    found = {name: [0, 0] for name, _, _ in SIZE_BINS}
    for img, g in gts.items():
        if not g:
            continue
        p = [b for b in preds.get(img, []) if b[1] >= conf]
        g_boxes = np.array([b[1:5] for b in g], float)
        p_boxes = np.array([b[2:6] for b in p], float).reshape(-1, 4)
        ious = iou_matrix(g_boxes, p_boxes)
        used = set()
        for i, gb in enumerate(g):
            name = size_bin(gb[1:5])
            found[name][1] += 1
            order = np.argsort(-ious[i]) if len(p) else []
            for j in order:
                j = int(j)
                if j in used or ious[i, j] < thr:
                    continue
                if not agnostic and p[j][0] != gb[0]:
                    continue
                used.add(j)
                found[name][0] += 1
                break
    return {name: {"recall": (f / n if n else None), "found": f, "total": n} for name, (f, n) in found.items()}


def operating_point(gts: Dict, preds: Dict, conf: float, thr: float = 0.5) -> dict:
    """Class-agnostic precision / recall at the deployment threshold, plus how often a weapon-free
    image raises at least one box (the per-frame false alarm rate before temporal confirmation)."""
    tp = fp = npos = 0
    neg_images = neg_alarms = 0
    for img in set(gts) | set(preds):
        g = np.array([b[1:5] for b in gts.get(img, [])], float).reshape(-1, 4)
        p = sorted((b for b in preds.get(img, []) if b[1] >= conf), key=lambda b: -b[1])
        npos += len(g)
        if img in gts and not len(g):
            neg_images += 1
            neg_alarms += bool(p)
        taken = np.zeros(len(g), bool)
        ious = iou_matrix(np.array([b[2:6] for b in p], float).reshape(-1, 4), g)
        for i in range(len(p)):
            cand = np.where(~taken, ious[i], -1.0) if len(g) else np.array([-1.0])
            j = int(np.argmax(cand))
            if len(g) and cand[j] >= thr:
                taken[j] = True
                tp += 1
            else:
                fp += 1
    out = {"conf": conf, "precision": tp / (tp + fp) if tp + fp else None,
           "recall": tp / npos if npos else None, "true_positives": tp, "false_positives": fp,
           "weapons": npos}
    if neg_images:
        out["weapon_free_images"] = neg_images
        out["false_alarm_image_rate"] = neg_alarms / neg_images
    return out


def evaluate(gts: Dict, preds: Dict, classes: Sequence[str], conf: float = 0.4) -> dict:
    """Everything the experiment table needs, from boxes alone."""
    per_class: Dict[str, dict] = {}
    ap50s, ap5095s = [], []
    for c in classes:
        aps = [class_ap(gts, preds, c, t) for t in IOU_THRESHOLDS]
        if np.isnan(aps[0]):
            per_class[c] = {"AP50": None, "AP50_95": None, "instances": 0}
            continue
        n = sum(1 for v in gts.values() for b in v if b[0] == c)
        per_class[c] = {"AP50": aps[0], "AP50_95": float(np.mean(aps)), "instances": n}
        ap50s.append(aps[0])
        ap5095s.append(float(np.mean(aps)))
    ag_g, ag_p = _agnostic(gts), _agnostic(preds)
    agnostic = [class_ap(ag_g, ag_p, "weapon", t) for t in IOU_THRESHOLDS]
    return {
        "mAP50": float(np.mean(ap50s)) if ap50s else None,
        "mAP50_95": float(np.mean(ap5095s)) if ap5095s else None,
        "per_class": per_class,
        "agnostic_AP50": None if np.isnan(agnostic[0]) else agnostic[0],
        "agnostic_AP50_95": None if np.isnan(agnostic[0]) else float(np.nanmean(agnostic)),
        "recall_by_size": recall_by_size(gts, preds, conf),
        "at_conf": operating_point(gts, preds, conf),
        "images": len(gts),
        "weapon_free_images": sum(1 for v in gts.values() if not v),
    }


def nms(boxes: List[tuple], iou: float = 0.5) -> List[tuple]:
    """Class-aware NMS on (cls, score, x1, y1, x2, y2) tuples."""
    kept: List[tuple] = []
    for b in sorted(boxes, key=lambda b: -b[1]):
        same = [k for k in kept if k[0] == b[0]]
        if not same or iou_matrix(np.array([b[2:6]], float), np.array([k[2:6] for k in same], float)).max() < iou:
            kept.append(b)
    return kept
