#!/usr/bin/env python3
"""Train the layout-aware Bangladeshi plate reader (PlateNet) and export it to ONNX.

Generic OCR (EasyOCR) reads a plate as free text and has to guess Bangla conjuncts letter by
letter. PlateNet uses what the BRTA format fixes: the top line is one of a closed set, so three
classification heads read it (city, metro, class letter); the bottom line is six digits, read by
a CTC head over 10 digits. One small CNN, conv-only (runs in onnxruntime or OpenCV DNN).

    # 1. pre-train on synthetic plates
    python -m training.synth_plates --out datasets/plates_synth --n 60000
    python -m training.train_plate_ocr --data datasets/plates_synth --epochs 30
    # 2. fine-tune on real crops (labels.csv: file,text — text in Bangla or English, any spacing)
    python -m training.train_plate_ocr --data datasets/plates_real --init runs/plate_ocr/<run>/model.pt \\
        --epochs 40 --lr 3e-4 --install models/plate_reader.onnx

Data: <data>/{train,val,test}/labels.csv + images/. Rows with city/metro/cls/series/number are used
as is; otherwise `text` is parsed with core.analysis.bd_plate.parse. Rows without six digits are
skipped; an unknown city / class is ignored by that head's loss only.

Metrics (val picks the best epoch, test is reported once): exact plate, per-head accuracy,
digit-sequence accuracy, character error rate over the canonical string.
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import time
from pathlib import Path
from typing import List, Optional, Sequence

import numpy as np

from core.analysis.plate_reader import INPUT_H, INPUT_W, N_DIGIT_CLASSES, decode, default_vocab, labels_path
from training.common import device, run_dir, save_metrics, seed_everything

IGNORE = -100


def levenshtein(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def cer(pred: Optional[str], truth: str) -> float:
    return levenshtein(pred or "", truth) / max(1, len(truth))


def read_rows(folder: Path, vocab: dict) -> List[dict]:
    """labels.csv → [{path, city_i, metro, cls_i, digits, text}] (rows with six digits only)."""
    from core.analysis.bd_plate import parse
    path = folder / "labels.csv"
    if not path.is_file():
        return []
    city_ix = {c: i for i, c in enumerate(vocab["cities"])}
    cls_ix = {c: i for i, c in enumerate(vocab["classes"])}
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r.get("series") and r.get("number"):
                city, metro, cls = r.get("city") or None, str(r.get("metro", "0")) in ("1", "True", "true"), r.get("cls") or None
                series, number = r["series"], r["number"]
            else:
                p = parse(r.get("text", ""))
                if p is None or not (p.series and p.number):
                    continue
                city, metro, cls, series, number = p.city, p.metro, p.cls, p.series, p.number
            digits = f"{series}{number}"
            if len(digits) != 6 or not digits.isdigit():
                continue
            img = folder / "images" / r["file"]
            if not img.is_file():
                img = folder / r["file"]
            head = [city or "?"] + (["METRO"] if metro else []) + [cls or "?"]
            rows.append({"path": img, "city": city_ix.get(city, IGNORE), "metro": int(metro),
                         "cls": cls_ix.get(cls, IGNORE), "digits": digits,
                         "text": "-".join(head + [series, number])})
    return rows


def build_model(n_cities: int, n_classes: int):
    import torch.nn as nn

    def block(cin, cout, pool):
        layers = [nn.Conv2d(cin, cout, 3, 1, 1, bias=False), nn.BatchNorm2d(cout), nn.ReLU(inplace=True),
                  nn.Conv2d(cout, cout, 3, 1, 1, bias=False), nn.BatchNorm2d(cout), nn.ReLU(inplace=True)]
        if pool:
            layers.append(nn.MaxPool2d(2))
        return nn.Sequential(*layers)

    class PlateNet(nn.Module):
        """(N, 1, 96, 192) → city, metro, cls logits + digit logits (N, 48, 11)."""

        def __init__(self):
            super().__init__()
            self.body = nn.Sequential(block(1, 32, True), block(32, 64, True), block(64, 128, True),
                                      block(128, 160, False))          # → (N, 160, 12, 24)
            self.top_pool = nn.AdaptiveAvgPool2d(1)
            self.drop = nn.Dropout(0.2)
            self.city = nn.Linear(160, n_cities)
            self.metro = nn.Linear(160, 2)
            self.cls = nn.Linear(160, n_classes)
            self.seq = nn.Sequential(nn.Conv1d(160, 160, 3, 1, 1), nn.ReLU(inplace=True),
                                     nn.Conv1d(160, 160, 3, 1, 1), nn.ReLU(inplace=True))
            self.up = nn.Upsample(scale_factor=2, mode="nearest")      # 24 → 48 time steps
            self.digits = nn.Conv1d(160, N_DIGIT_CLASSES, 1)

        def forward(self, x):
            f = self.body(x)
            h = f.shape[2] // 2
            top = self.drop(self.top_pool(f[:, :, :h]).flatten(1))
            bottom = f[:, :, h:].mean(dim=2)                           # (N, C, W)
            seq = self.digits(self.up(self.seq(bottom)))               # (N, 11, 48)
            return self.city(top), self.metro(top), self.cls(top), seq.permute(0, 2, 1)

    return PlateNet()


class PlateDataset:
    def __init__(self, rows: List[dict], augment: bool = False, seed: int = 0):
        self.rows = rows
        self.augment = augment
        self.rng = np.random.default_rng(seed)

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, i):
        import cv2
        import torch
        r = self.rows[i]
        img = cv2.imread(str(r["path"]), cv2.IMREAD_GRAYSCALE)
        if img is None:
            img = np.zeros((INPUT_H, INPUT_W), np.uint8)
        if self.augment:
            h, w = img.shape
            dx, dy = self.rng.uniform(-0.04, 0.04, 2) * (w, h)
            M = np.float32([[1 + self.rng.uniform(-0.05, 0.05), self.rng.uniform(-0.05, 0.05), dx],
                            [self.rng.uniform(-0.03, 0.03), 1, dy]])
            img = cv2.warpAffine(img, M, (w, h), borderMode=cv2.BORDER_REPLICATE)
            img = np.clip(img.astype(np.float32) * self.rng.uniform(0.7, 1.3) + self.rng.uniform(-30, 30), 0, 255).astype(np.uint8)
        x = cv2.resize(img, (INPUT_W, INPUT_H), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
        digits = torch.tensor([int(c) + 1 for c in r["digits"]], dtype=torch.long)
        return torch.from_numpy(x)[None], r["city"], r["metro"], r["cls"], digits


def collate(batch):
    import torch
    xs, city, metro, cls, digits = zip(*batch)
    return (torch.stack(xs), torch.tensor(city), torch.tensor(metro), torch.tensor(cls), torch.stack(digits))


def loss_fn(out, city, metro, cls, digits):
    import torch
    import torch.nn.functional as F
    c_l, m_l, k_l, d_l = out
    loss = F.cross_entropy(m_l, metro)
    if (city != IGNORE).any():
        loss = loss + F.cross_entropy(c_l, city, ignore_index=IGNORE)
    if (cls != IGNORE).any():
        loss = loss + F.cross_entropy(k_l, cls, ignore_index=IGNORE)
    logp = d_l.log_softmax(-1).permute(1, 0, 2)                         # (T, N, C)
    T, N = logp.shape[:2]
    ctc = F.ctc_loss(logp, digits, torch.full((N,), T, dtype=torch.long),
                     torch.full((N,), digits.shape[1], dtype=torch.long), blank=0, zero_infinity=True)
    return loss + ctc


def evaluate(model, rows: List[dict], vocab: dict, dev: str, batch: int = 128) -> dict:
    """Exact plate / heads / digits / CER, decoding exactly as the runtime does."""
    import torch
    if not rows:
        return {}
    model.eval()
    loader = torch.utils.data.DataLoader(PlateDataset(rows), batch_size=batch, collate_fn=collate)
    preds = []
    t0 = time.perf_counter()
    with torch.no_grad():
        for x, *_ in loader:
            outs = [o.cpu().numpy() for o in model(x.to(dev))]
            for i in range(len(x)):
                preds.append(decode([o[i:i + 1] for o in outs], vocab))
    ms = (time.perf_counter() - t0) * 1000 / len(rows)
    exact = city = metro = cls = dig = 0
    cers = []
    for (text, _, parts), r in zip(preds, rows):
        exact += int(text == r["text"])
        city += int(r["city"] != IGNORE and parts["city"] == vocab["cities"][r["city"]])
        cls += int(r["cls"] != IGNORE and parts["cls"] == vocab["classes"][r["cls"]])
        metro += int(parts["metro"] == bool(r["metro"]))
        dig += int(parts["digits"] == r["digits"])
        cers.append(cer(text, r["text"]))
    n = len(rows)
    n_city = sum(r["city"] != IGNORE for r in rows) or 1
    n_cls = sum(r["cls"] != IGNORE for r in rows) or 1
    return {"n": n, "exact_plate": exact / n, "city_acc": city / n_city, "metro_acc": metro / n,
            "class_acc": cls / n_cls, "digits_acc": dig / n, "cer": float(np.mean(cers)), "ms_per_plate": ms}


def export_onnx(model, path: Path, vocab: dict) -> float:
    """Write ONNX + labels json; return max |onnxruntime - torch| on a random input."""
    import torch
    model.eval().cpu()
    dummy = torch.rand(1, 1, INPUT_H, INPUT_W)
    path.parent.mkdir(parents=True, exist_ok=True)
    torch.onnx.export(model, dummy, str(path), input_names=["plate"],
                      output_names=["city", "metro", "cls", "digits"], opset_version=13,
                      dynamic_axes={"plate": {0: "n"}, "city": {0: "n"}, "metro": {0: "n"},
                                    "cls": {0: "n"}, "digits": {0: "n"}}, dynamo=False)
    labels_path(path).write_text(json.dumps(vocab, ensure_ascii=False, indent=1))
    try:
        import onnxruntime as ort
        sess = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
        got = sess.run(None, {"plate": dummy.numpy()})
        ref = [o.detach().numpy() for o in model(dummy)]
        return float(max(np.abs(a - b).max() for a, b in zip(got, ref)))
    except ImportError:
        return float("nan")


def main(argv: Optional[Sequence[str]] = None) -> dict:
    import torch
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", required=True)
    ap.add_argument("--init", help="model.pt to fine-tune (keeps its vocabulary)")
    ap.add_argument("--epochs", type=int, default=30)
    ap.add_argument("--batch", type=int, default=128)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--seed", type=int, default=13)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--augment", action="store_true", help="on-the-fly jitter (use for small real sets)")
    ap.add_argument("--runs", default="runs")
    ap.add_argument("--install", help="copy the exported ONNX here (e.g. models/plate_reader.onnx)")
    args = ap.parse_args(argv)
    seed_everything(args.seed)
    dev = device()
    data = Path(args.data)

    vocab = default_vocab()
    ckpt = None
    if args.init:
        ckpt = torch.load(args.init, map_location="cpu", weights_only=False)
        vocab = ckpt["vocab"]
    splits = {s: read_rows(data / s, vocab) for s in ("train", "val", "test")}
    if not splits["train"]:
        raise SystemExit(f"No usable rows in {data}/train/labels.csv")
    print({s: len(r) for s, r in splits.items()})

    model = build_model(len(vocab["cities"]), len(vocab["classes"]))
    if ckpt:
        model.load_state_dict(ckpt["state_dict"])
    model.to(dev)
    out = run_dir(args.runs, "plate_ocr", {**vars(args), "vocab": vocab})
    loader = torch.utils.data.DataLoader(PlateDataset(splits["train"], args.augment, args.seed), batch_size=args.batch,
                                         shuffle=True, collate_fn=collate, num_workers=args.workers, drop_last=True)
    opt = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=1e-4)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, max_lr=args.lr, total_steps=max(1, args.epochs * len(loader)))
    best, history = -1.0, []
    for epoch in range(args.epochs):
        model.train()
        total = 0.0
        for x, city, metro, cls, digits in loader:
            x, city, metro, cls, digits = (t.to(dev) for t in (x, city, metro, cls, digits))
            loss = loss_fn(model(x), city, metro, cls, digits)
            opt.zero_grad()
            loss.backward()
            opt.step()
            sched.step()
            total += float(loss)
        val = evaluate(model, splits["val"] or splits["train"][:500], vocab, dev)
        history.append({"epoch": epoch, "loss": total / max(1, len(loader)), **val})
        print(f"epoch {epoch:3d}  loss {history[-1]['loss']:.3f}  val exact {val['exact_plate']:.3f}  cer {val['cer']:.3f}")
        if val["exact_plate"] > best:
            best = val["exact_plate"]
            torch.save({"state_dict": model.state_dict(), "vocab": vocab}, out / "model.pt")

    ckpt = torch.load(out / "model.pt", map_location="cpu", weights_only=False)
    model.load_state_dict(ckpt["state_dict"])
    model.to(dev)
    metrics = {"val": evaluate(model, splits["val"], vocab, dev), "test": evaluate(model, splits["test"], vocab, dev),
               "history": history}
    diff = export_onnx(model, out / "plate_reader.onnx", vocab)
    metrics["onnx_max_diff"] = diff
    save_metrics(out, metrics)
    print(f"test: {metrics['test']}  onnx diff {diff:.1e}  → {out}")
    if args.install:
        dst = Path(args.install)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(out / "plate_reader.onnx", dst)
        shutil.copy2(labels_path(out / "plate_reader.onnx"), labels_path(dst))
        print(f"installed {dst}")
    return metrics


if __name__ == "__main__":
    main()
