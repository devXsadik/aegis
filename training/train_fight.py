#!/usr/bin/env python3
"""Fight / no-fight classifier: ST-GCN (NTU-60 pretrained) fine-tuned on CCTV fight clips (A1, A2).

The NTU-60 "punching / kicking / pushing" classes flagged 0 of 30 real CCTV fights: NTU is indoor,
frontal, staged. This fine-tunes the same network on surveillance footage, on exactly the input
the runtime builds (core.analysis.action.make_clip: the person + the nearest other person, 3 s,
COCO-17 keypoints from YOLOv8-pose), and replaces the 60-class head with fight / no_fight.

    # 1. keypoints once per video (slow part; CPU ok, GPU faster)
    python -m training.train_fight extract --videos RWF-2000 SCFD own_clips --out datasets/fight_pose.pkl
    # 2. train (T4: minutes — skeletons are tiny), 3 seeds, with / without view augmentation (A2)
    python -m training.train_fight train --data datasets/fight_pose.pkl --seeds 13,17,42 --augment
    # 3. heuristic vs NTU-60 pretrained vs fine-tuned, video level, same val videos
    python -m training.train_fight evaluate --data datasets/fight_pose.pkl --model runs/fight/<run>/fight_stgcn.onnx

Video folders: a label comes from the folder names in the path — one containing "nonfight",
"nofight", "no_fight", "normal" or "noFight" is 0, else one containing "fight" is 1. RWF-2000's own
train/ and val/ folders are kept as the split; other videos are split by a hash of the file name
(--val share), so a video never lands in both.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pickle
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np

from core.analysis.action import CLIP_LEN, NUM_JOINTS, NUM_PERSON, make_clip
from training.common import device, run_dir, save_metrics, seed_everything

VIDEO_EXT = {".mp4", ".avi", ".mov", ".mkv", ".m4v", ".mpg"}
NEG_WORDS = ("nonfight", "nofight", "no_fight", "non_fight", "normal", "non-fight")
NTU_FIGHT = (49, 50, 51)               # punching/slapping, kicking, pushing other person


def label_of(path: Path) -> Optional[int]:
    parts = [p.lower() for p in path.parts]
    if any(w in p for p in parts for w in NEG_WORDS):
        return 0
    if any("fight" in p for p in parts):
        return 1
    return None


def split_of(path: Path, val_share: float) -> str:
    parts = [p.lower() for p in path.parts]
    if "val" in parts or "test" in parts:
        return "val"
    if "train" in parts:
        return "train"
    h = int(hashlib.sha1(path.name.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return "val" if h < val_share else "train"


# ——— 1. keypoints ———

def extract_video(model, path: Path, fps: float) -> dict:
    """[(t, {track: (17,3)}), …] + boxes, with Ultralytics' ByteTrack for the ids."""
    import cv2
    cap = cv2.VideoCapture(str(path))
    vfps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    step = max(1, int(round(vfps / fps)))
    frames, i, shape = [], 0, None
    model.predictor = None                              # fresh tracker per video
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        if i % step == 0:
            shape = frame.shape[:2]
            res = model.track(frame, persist=True, verbose=False, tracker="bytetrack.yaml")[0]
            people, boxes = {}, {}
            if res.boxes is not None and res.boxes.id is not None and res.keypoints is not None:
                kp = res.keypoints.data.cpu().numpy()          # (n, 17, 3)
                for tid, k, b in zip(res.boxes.id.int().tolist(), kp, res.boxes.xyxy.cpu().numpy()):
                    people[int(tid)] = k.astype(np.float32)
                    boxes[int(tid)] = [float(v) for v in b]
            frames.append((i / vfps, people, boxes))
        i += 1
    cap.release()
    return {"frames": frames, "shape": shape or (480, 640), "duration": i / vfps}


def extract(videos: Sequence[str], out: Path, pose_model: str, fps: float, val_share: float) -> dict:
    from ultralytics import YOLO
    model = YOLO(pose_model)
    data = {"videos": [], "fps": fps}
    if out.is_file():
        data = pickle.loads(out.read_bytes())
    done = {v["path"] for v in data["videos"]}
    files = [p for root in videos for p in sorted(Path(root).rglob("*")) if p.suffix.lower() in VIDEO_EXT]
    for n, path in enumerate(files):
        lab = label_of(path)
        if lab is None or str(path) in done:
            continue
        v = extract_video(model, path, fps)
        data["videos"].append({"path": str(path), "label": lab, "split": split_of(path, val_share), **v})
        if n % 20 == 0:
            out.write_bytes(pickle.dumps(data))
            print(f"{n + 1}/{len(files)} {path.name} label={lab}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(pickle.dumps(data))
    return {"videos": len(data["videos"])}


# ——— windows → clips ———

def windows(video: dict, window_s: float = 3.0, stride_s: float = 1.5, need_partner: bool = False) -> List[np.ndarray]:
    """Every person present in most of a window → one (2, 100, 17, 3) clip, as the runtime builds it."""
    frames = [(t, p) for t, p, _ in video["frames"]]
    if not frames:
        return []
    clips = []
    t_end = frames[-1][0]
    start = frames[0][0]
    while start + 1.0 <= t_end or start == frames[0][0]:
        hist = [(t, p) for t, p in frames if start <= t < start + window_s]
        counts: Dict[int, int] = {}
        for _, p in hist:
            for tid in p:
                counts[tid] = counts.get(tid, 0) + 1
        for tid, c in counts.items():
            if c >= max(4, len(hist) // 2):
                clip = make_clip(hist, tid, video["shape"])
                if clip is not None and (not need_partner or clip[0, 1].any()):
                    clips.append(clip[0])
        start += stride_s
        if start + 1.0 > t_end:
            break
    return clips


def build_arrays(data: dict, split: str):
    X, y, vid = [], [], []
    for i, v in enumerate(data["videos"]):
        if v["split"] != split:
            continue
        for c in windows(v, need_partner=v["label"] == 1):
            X.append(c)
            y.append(v["label"])
            vid.append(i)
    if not X:
        return np.zeros((0, NUM_PERSON, CLIP_LEN, NUM_JOINTS, 3), np.float32), np.zeros(0, int), np.zeros(0, int)
    return np.stack(X).astype(np.float32), np.array(y), np.array(vid)


# ——— A2: camera-view augmentation ———

def augment(x: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """(2, T, 17, 3) normalised clip → a view the camera could have had: in-plane rotation, scale,
    a vertical squash (higher camera looking down), shift, dropped joints, speed change."""
    x = x.copy()
    present = x[..., 2] > 0
    xy = x[..., :2]
    a = np.deg2rad(rng.uniform(-15, 15))
    R = np.array([[np.cos(a), -np.sin(a)], [np.sin(a), np.cos(a)]], np.float32)
    xy = xy @ R.T
    xy *= rng.uniform(0.8, 1.2)
    xy[..., 1] *= rng.uniform(0.7, 1.0)
    xy += rng.uniform(-0.1, 0.1, 2).astype(np.float32)
    x[..., :2] = np.where(present[..., None], xy, 0)
    drop = rng.random(x.shape[:3]) < 0.08                        # occluded joints
    x[drop] = 0
    if rng.random() < 0.5:                                       # speed ×0.75–1.25
        T = x.shape[1]
        idx = np.clip(np.round(np.arange(T) * rng.uniform(0.75, 1.25)), 0, T - 1).astype(int)
        x = x[:, idx]
    return x


# ——— 2. train ———

def ntu_pretrained(cache: Path):
    """ST-GCN with MMAction2's NTU-60 weights (downloaded once, hash checked)."""
    import urllib.request
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts.export_action_model import CKPT_SHA256_PREFIX, CKPT_URL, STGCN, load_checkpoint
    cache.mkdir(parents=True, exist_ok=True)
    ckpt = cache / "stgcn_ntu60.pth"
    if not ckpt.is_file():
        urllib.request.urlretrieve(CKPT_URL, ckpt)
    if not hashlib.sha256(ckpt.read_bytes()).hexdigest().startswith(CKPT_SHA256_PREFIX):
        raise RuntimeError("ST-GCN checkpoint hash mismatch")
    model = STGCN()
    load_checkpoint(model, ckpt)
    return model


def video_scores(probs: np.ndarray, vids: np.ndarray, conf: float, votes: int) -> Dict[int, tuple]:
    """Per video: (max fight prob, flagged by the runtime rule `votes` windows ≥ conf)."""
    out = {}
    for v in np.unique(vids):
        p = probs[vids == v]
        out[int(v)] = (float(p.max()), int((p >= conf).sum() >= votes))
    return out


def binary_metrics(y: Sequence[int], pred: Sequence[int], score: Optional[Sequence[float]] = None) -> dict:
    y, pred = np.asarray(y), np.asarray(pred)
    tp = int(((y == 1) & (pred == 1)).sum())
    fp = int(((y == 0) & (pred == 1)).sum())
    fn = int(((y == 1) & (pred == 0)).sum())
    tn = int(((y == 0) & (pred == 0)).sum())
    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    out = {"n": len(y), "accuracy": (tp + tn) / max(1, len(y)), "precision": prec, "recall": rec,
           "f1": 2 * prec * rec / (prec + rec) if prec + rec else 0.0, "false_positive_rate": fp / max(1, fp + tn)}
    if score is not None and len(set(y.tolist())) == 2:
        s = np.asarray(score)
        pos, neg = s[y == 1], s[y == 0]
        out["auc"] = float(((pos[:, None] > neg[None]).mean() + 0.5 * (pos[:, None] == neg[None]).mean()))
    return out


def train_one(data: dict, seed: int, epochs: int, lr: float, batch: int, aug: bool, freeze: int,
              cache: Path, out: Path, conf: float, votes: int) -> dict:
    import torch
    import torch.nn as nn
    seed_everything(seed)
    dev = device()
    Xtr, ytr, _ = build_arrays(data, "train")
    Xva, yva, vva = build_arrays(data, "val")
    if not len(Xtr) or not len(Xva):
        raise SystemExit("need train and val windows")
    model = ntu_pretrained(cache)
    model.fc = nn.Linear(model.fc.in_features, 2)
    for i, block in enumerate(model.gcn):
        for p in block.parameters():
            p.requires_grad = i >= freeze
    model.to(dev)
    w = torch.tensor([1.0, max(1.0, (ytr == 0).sum() / max(1, (ytr == 1).sum()))], dtype=torch.float32, device=dev)
    opt = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=lr, weight_decay=1e-4)
    rng = np.random.default_rng(seed)
    best, best_state = -1.0, None
    for epoch in range(epochs):
        model.train()
        order = rng.permutation(len(Xtr))
        for s in range(0, len(order), batch):
            idx = order[s:s + batch]
            xb = np.stack([augment(Xtr[i], rng) for i in idx]) if aug else Xtr[idx]
            logits = model(torch.from_numpy(xb).to(dev))
            loss = nn.functional.cross_entropy(logits, torch.from_numpy(ytr[idx]).to(dev), weight=w)
            opt.zero_grad()
            loss.backward()
            opt.step()
        probs = predict(model, Xva, dev)
        f1 = binary_metrics(yva, (probs >= 0.5).astype(int))["f1"]
        if f1 > best:
            best, best_state = f1, {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
        print(f"seed {seed} epoch {epoch:3d} val clip F1 {f1:.3f}")
    model.load_state_dict(best_state)
    probs = predict(model, Xva, dev)
    vs = video_scores(probs, vva, conf, votes)
    yv = [data["videos"][v]["label"] for v in vs]
    res = {"seed": seed, "augment": aug, "clip": binary_metrics(yva, (probs >= 0.5).astype(int), probs),
           "video": binary_metrics(yv, [f for _, f in vs.values()], [m for m, _ in vs.values()])}
    model.cpu().eval()
    torch.save(model.state_dict(), out / f"seed{seed}.pt")
    return res, model


def predict(model, X: np.ndarray, dev: str, batch: int = 64) -> np.ndarray:
    import torch
    model.eval()
    out = []
    with torch.no_grad():
        for s in range(0, len(X), batch):
            out.append(torch.softmax(model(torch.from_numpy(X[s:s + batch]).to(dev)), -1)[:, 1].cpu().numpy())
    return np.concatenate(out) if out else np.zeros(0)


def export(model, path: Path) -> float:
    import cv2
    import torch
    dummy = torch.randn(1, NUM_PERSON, CLIP_LEN, NUM_JOINTS, 3)
    torch.onnx.export(model, dummy, str(path), input_names=["skeleton"], output_names=["logits"],
                      opset_version=13, dynamo=False)
    path.with_suffix(".labels.json").write_text(json.dumps({"classes": ["no_fight", "fight"]}))
    net = cv2.dnn.readNetFromONNX(str(path))
    net.setInput(dummy.numpy())
    return float(np.abs(net.forward() - model(dummy).detach().numpy()).max())


# ——— 3. evaluate: heuristic vs NTU-60 vs fine-tuned ———

def heuristic_video(video: dict, cfg: Optional[dict] = None) -> int:
    from core.analysis.fight import FightDetector
    from core.analysis.pose import KEYPOINT_NAMES
    det = FightDetector(**(cfg or {}))
    for t, people, boxes in video["frames"]:
        poses = {tid: {"bbox": boxes[tid], "kpts": {n: tuple(k[j]) for j, n in enumerate(KEYPOINT_NAMES)}}
                 for tid, k in people.items() if tid in boxes}
        if det.update(t, poses):
            return 1
    return 0


def onnx_probs(path: Path, X: np.ndarray, classes: Sequence[int]) -> np.ndarray:
    import cv2
    net = cv2.dnn.readNetFromONNX(str(path))
    out = []
    for x in X:
        net.setInput(x[None])
        logits = net.forward()[0]
        p = np.exp(logits - logits.max())
        p /= p.sum()
        out.append(float(p[list(classes)].sum()))
    return np.array(out)


def evaluate(data: dict, model: Optional[Path], ntu: Optional[Path], conf: float, votes: int) -> dict:
    X, _, vids = build_arrays(data, "val")
    val_videos = sorted({int(v) for v in vids} | {i for i, v in enumerate(data["videos"]) if v["split"] == "val"})
    y = [data["videos"][v]["label"] for v in val_videos]
    res = {"videos": len(val_videos), "heuristic": binary_metrics(y, [heuristic_video(data["videos"][v]) for v in val_videos])}
    for name, path, classes in (("ntu60_pretrained", ntu, NTU_FIGHT), ("finetuned", model, (1,))):
        if path and Path(path).is_file():
            probs = onnx_probs(Path(path), X, classes)
            vs = video_scores(probs, vids, conf, votes)
            res[name] = binary_metrics(y, [vs.get(v, (0, 0))[1] for v in val_videos],
                                       [vs.get(v, (0.0, 0))[0] for v in val_videos])
    return res


def main(argv: Optional[Sequence[str]] = None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("extract")
    e.add_argument("--videos", nargs="+", required=True)
    e.add_argument("--out", required=True)
    e.add_argument("--pose", default="models/yolov8n-pose.pt")
    e.add_argument("--fps", type=float, default=10.0, help="pose passes per second (the runtime does ~5-10)")
    e.add_argument("--val", type=float, default=0.2)
    t = sub.add_parser("train")
    t.add_argument("--data", required=True)
    t.add_argument("--seeds", default="13,17,42")
    t.add_argument("--epochs", type=int, default=30)
    t.add_argument("--lr", type=float, default=1e-3)
    t.add_argument("--batch", type=int, default=32)
    t.add_argument("--augment", action="store_true", help="A2: camera-view augmentation")
    t.add_argument("--freeze", type=int, default=4, help="first N ST-GCN blocks kept frozen")
    t.add_argument("--conf", type=float, default=0.7)
    t.add_argument("--votes", type=int, default=2)
    t.add_argument("--cache", default="runs/cache")
    t.add_argument("--runs", default="runs")
    t.add_argument("--install", help="copy the best seed's ONNX here (models/fight_stgcn.onnx)")
    v = sub.add_parser("evaluate")
    v.add_argument("--data", required=True)
    v.add_argument("--model")
    v.add_argument("--ntu", default="models/action_stgcn_ntu60.onnx")
    v.add_argument("--conf", type=float, default=0.7)
    v.add_argument("--votes", type=int, default=2)
    args = ap.parse_args(argv)

    if args.cmd == "extract":
        print(extract(args.videos, Path(args.out), args.pose, args.fps, args.val))
        return
    data = pickle.loads(Path(args.data).read_bytes())
    if args.cmd == "evaluate":
        res = evaluate(data, args.model, Path(args.ntu), args.conf, args.votes)
        print(json.dumps(res, indent=2))
        return res
    out = run_dir(args.runs, "fight", vars(args))
    results, best = [], (-1.0, None)
    for seed in [int(s) for s in args.seeds.split(",")]:
        res, model = train_one(data, seed, args.epochs, args.lr, args.batch, args.augment, args.freeze,
                               Path(args.cache), out, args.conf, args.votes)
        results.append(res)
        if res["video"]["f1"] > best[0]:
            best = (res["video"]["f1"], model)
    summary = {k: {"mean": float(np.mean([r["video"][k] for r in results])),
                   "std": float(np.std([r["video"][k] for r in results]))}
               for k in ("accuracy", "precision", "recall", "f1", "false_positive_rate")}
    diff = export(best[1], out / "fight_stgcn.onnx")
    save_metrics(out, {"runs": results, "video_summary": summary, "onnx_max_diff": diff})
    print(json.dumps(summary, indent=2), f"→ {out}")
    if args.install:
        import shutil
        shutil.copy2(out / "fight_stgcn.onnx", args.install)
        shutil.copy2(out / "fight_stgcn.labels.json", Path(args.install).with_suffix(".labels.json"))
    return summary


if __name__ == "__main__":
    main()
