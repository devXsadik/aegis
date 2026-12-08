#!/usr/bin/env python3
"""Run the weapon detector experiments (B1-B2, E1-E8) and build the result table.

    python -m training.experiments list                       # what each experiment is
    python -m training.experiments build                      # datasets/exp/E2, E3 + dataset card
    python -m training.experiments run E1 E2 E3 E4            # train + score, every seed
    python -m training.experiments run E4 --seeds 13          # one seed (quick check)
    python -m training.experiments run all --dry-run          # print the commands only
    python -m training.experiments table                      # → runs/experiments/results.md, .csv, charts

Definitions: training/configs/experiments.yaml. Outputs: runs/experiments/<ID>/seed<k>/ (training run,
eval_all.json, eval_own.json); E6 → eval_<mode>.json; E7 → video/. A finished seed is skipped on the
next `run` (delete its folder to redo it), so a Kaggle session that times out can resume.
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "training" / "configs" / "experiments.yaml"
OUT = ROOT / "runs" / "experiments"
ORDER = ["B1", "B2", "E1", "E2", "E3", "E4", "E5", "E6", "E7", "E8"]


def load(path: Path = CONFIG) -> dict:
    import yaml
    cfg = yaml.safe_load(Path(path).read_text())
    paths = {k: str(v) for k, v in (cfg.get("paths") or {}).items()}
    for exp in cfg["experiments"].values():
        if isinstance(exp.get("data"), str):
            exp["data"] = exp["data"].format(**paths)
    cfg["paths"] = paths
    return cfg


def _abs(p: str) -> Path:
    q = Path(p)
    return q if q.is_absolute() else ROOT / q


def dataset_of(cfg: dict, eid: str) -> Path:
    exp = cfg["experiments"][eid]
    if exp.get("data_from"):
        return dataset_of(cfg, exp["data_from"])
    if exp.get("build"):
        return _abs(f"datasets/exp/{eid}")
    return _abs(exp["data"])


def build_datasets(cfg: dict, dry: bool = False) -> list:
    """datasets/exp/<ID> for every experiment with a `build:` entry, then a dataset card for each."""
    from training import build_weapon_dataset, dataset_card
    p = cfg["paths"]
    done = []
    for eid, exp in cfg["experiments"].items():
        if not exp.get("build"):
            continue
        argv = ["--out", str(dataset_of(cfg, eid)), "--overwrite", "--sources", exp["build"]["sources"],
                "--real", str(_abs(p["bd_deshi"])), "--own", str(_abs(p["own"])),
                "--negatives", str(_abs(p["negatives"])), "--synthetic", str(_abs(p["synthetic"]))]
        if p.get("split_file") and _abs(p["split_file"]).is_file():
            argv += ["--split-file", str(_abs(p["split_file"]))]
        print("build", eid, " ".join(argv))
        if not dry:
            build_weapon_dataset.main(argv)
            dataset_card.main([str(dataset_of(cfg, eid))])
        done.append(eid)
    return done


def _seed_dir(eid: str, seed) -> Path:
    return OUT / eid / f"seed{seed}"


def best_model(eid: str, seed) -> Path:
    runs = sorted((_seed_dir(eid, seed) / "train").glob("*/metrics.json"))
    if not runs:
        raise SystemExit(f"{eid} seed {seed} has no finished training run: run it first")
    return Path(json.loads(runs[-1].read_text())["best_pt"])


def _evaluate(cfg, model: str, out_json: Path, subset: str, mode: str = "full", zero_shot: str = "",
              device: str = "cpu") -> None:
    from training import eval_detector
    argv = ["--data", str(_abs(cfg["paths"]["bench"])), "--subset", subset, "--mode", mode,
            "--conf", str(cfg.get("conf", 0.4)), "--json", str(out_json), "--device", device]
    argv += ["--zero-shot", zero_shot] if zero_shot else ["--model", model]
    eval_detector.main(argv)


def run_one(cfg: dict, eid: str, seeds, dry: bool = False, device: str = "cpu") -> None:
    exp = cfg["experiments"][eid]
    kind = exp["kind"]
    bench = _abs(cfg["paths"]["bench"])
    if not dry and kind != "video" and not (bench / "images" / "test").is_dir():
        raise SystemExit(f"benchmark {bench} has no test split: run `python -m training.experiments build` first")
    if kind == "zero_shot":
        d = _seed_dir(eid, "-")
        d.mkdir(parents=True, exist_ok=True)
        for subset in ("all", "own"):
            print(f"[{eid}] zero-shot {exp['weights']} on {subset}")
            if not dry:
                _evaluate(cfg, "", d / f"eval_{subset}.json", subset, zero_shot=exp["weights"], device=device)
        return
    for seed in seeds:
        d = _seed_dir(eid, seed)
        if kind == "train":
            if (d / "eval_all.json").is_file():
                print(f"[{eid}] seed {seed} done, skipping")
                continue
            argv = ["--data", str(dataset_of(cfg, eid)), "--config", str(_abs(exp["config"])),
                    "--out", str(d), "--task-name", "train", "--seed", str(seed), "--no-export"]
            for k, v in (exp.get("set") or {}).items():
                argv += ["--set", f"{k}={v}"]
            print(f"[{eid}] seed {seed}: python -m training.train_detector {' '.join(argv)}")
            if dry:
                continue
            from training import train_detector
            if (d / "train").exists():
                shutil.rmtree(d / "train")          # an unfinished run: start it again
            train_detector.main(argv)
            for subset in ("all", "own"):
                _evaluate(cfg, str(best_model(eid, seed)), d / f"eval_{subset}.json", subset, device=device)
        elif kind == "inference":
            src = exp["model_from"]
            for mode in exp.get("modes", ["full"]):
                print(f"[{eid}] seed {seed}: {src} model, mode {mode}")
                if not dry:
                    d.mkdir(parents=True, exist_ok=True)
                    _evaluate(cfg, str(best_model(src, seed)), d / f"eval_{mode}.json", "all", mode=mode, device=device)
        elif kind == "video":
            clips = _abs(cfg["paths"]["video_clips"])
            print(f"[{eid}] seed {seed}: video sweep on {clips}")
            if dry:
                continue
            if not (clips / "negative").is_dir():
                print(f"[{eid}] no {clips}/negative: record weapon-free clips first (docs/WEAPON_DETECTOR.md)")
                return
            from training import eval_video
            (d / "video").mkdir(parents=True, exist_ok=True)
            eval_video.main(["--model", str(best_model(exp["model_from"], seed)), "--clips", str(clips),
                             "--out", str(d / "video"), "--mode", exp.get("mode", "both"), "--device", device])
            return                                    # one seed is enough for the video curve


# ——— table ———

def _mean_std(values):
    import numpy as np
    v = [x for x in values if x is not None]
    if not v:
        return None, None
    return float(np.mean(v)), float(np.std(v)) if len(v) > 1 else None


def _fmt(m, s, pct=False):
    if m is None:
        return "–"
    k = 100 if pct else 1
    return f"{m * k:.1f} ± {s * k:.1f}" if s is not None else f"{m * k:.1f}"


def collect_rows(cfg: dict) -> list:
    rows = []
    for eid in ORDER:
        exp = cfg["experiments"].get(eid)
        if not exp or not (OUT / eid).is_dir():
            continue
        variants = [f"eval_{m}" for m in exp.get("modes", [])] if exp["kind"] == "inference" else ["eval_all"]
        for var in variants:
            runs = [json.loads(p.read_text()) for p in sorted((OUT / eid).glob(f"seed*/{var}.json"))]
            own = [json.loads(p.read_text()) for p in sorted((OUT / eid).glob("seed*/eval_own.json"))] if var == "eval_all" else []
            if not runs:
                continue
            label = eid if exp["kind"] != "inference" else f"{eid} {var[5:]}"

            def pick(rs, *path):
                out = []
                for r in rs:
                    v = r
                    for key in path:
                        v = (v or {}).get(key) if isinstance(v, dict) else None
                    out.append(v)
                return out

            rows.append({
                "id": label, "title": exp["title"], "seeds": len(runs),
                "mAP50": _mean_std(pick(runs, "mAP50")),
                "mAP50_95": _mean_std(pick(runs, "mAP50_95")),
                "agnostic_AP50": _mean_std(pick(runs, "agnostic_AP50")),
                "own_AP50": _mean_std(pick(own, "agnostic_AP50")),
                "recall_tiny": _mean_std(pick(runs, "recall_by_size", "tiny <16px", "recall")),
                "recall_small": _mean_std(pick(runs, "recall_by_size", "small 16-32px", "recall")),
                "fa_image_rate": _mean_std(pick(runs, "at_conf", "false_alarm_image_rate")),
                "ms": _mean_std(pick(runs, "ms_per_frame")),
            })
    return rows


def video_rows() -> list:
    out = []
    for p in sorted(OUT.glob("E7/seed*/video/sweep.json")):
        out.extend(json.loads(p.read_text())["rows"])
    return out


def write_table(cfg: dict) -> Path:
    rows = collect_rows(cfg)
    OUT.mkdir(parents=True, exist_ok=True)
    head = ["#", "Setup", "seeds", "mAP50 %", "mAP50-95 %", "any-weapon AP50 %", "own footage AP50 %",
            "recall <16px %", "recall 16-32px %", "weapon-free frames with a box %", "ms/frame"]
    lines = ["# Weapon detector results", "",
             f"Test set: test split of `{cfg['paths']['bench']}` (never trained on, no synthetic images). "
             f"Recall and false alarms at conf {cfg.get('conf', 0.4)}; mean ± std over seeds.", "",
             "| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    csv_rows = []
    for r in rows:
        cells = [r["id"], r["title"], r["seeds"], _fmt(*r["mAP50"], pct=True), _fmt(*r["mAP50_95"], pct=True),
                 _fmt(*r["agnostic_AP50"], pct=True), _fmt(*r["own_AP50"], pct=True),
                 _fmt(*r["recall_tiny"], pct=True), _fmt(*r["recall_small"], pct=True),
                 _fmt(*r["fa_image_rate"], pct=True), _fmt(*r["ms"])]
        lines.append("| " + " | ".join(str(c) for c in cells) + " |")
        csv_rows.append(dict(zip(head, cells)))
    vr = video_rows()
    if vr:
        lines += ["", "## E7: temporal confirmation on video", "",
                  "| conf | rule (hits/window) | false alarms / hour | weapon events alerted | median time to alert (s) |",
                  "|---|---|---|---|---|"]
        for r in vr:
            fa = r["false_alarms_per_hour"]
            rec = r["event_recall"]
            lines.append(f"| {r['conf']} | {r['min_hits']}/{r['window']} | {'–' if fa is None else f'{fa:.1f}'} | "
                         f"{'–' if rec is None else f'{rec * 100:.0f} %'} | {r['median_time_to_alert_s'] or '–'} |")
    md = OUT / "results.md"
    md.write_text("\n".join(lines) + "\n")
    if csv_rows:
        with open(OUT / "results.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=head)
            w.writeheader()
            w.writerows(csv_rows)
    charts(rows)
    print(md.read_text())
    return md


def charts(rows: list) -> None:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return
    rows = [r for r in rows if r["agnostic_AP50"][0] is not None]
    if not rows:
        return
    ids = [r["id"] for r in rows]
    fig, ax = plt.subplots(figsize=(max(5, 0.7 * len(ids) + 2), 3.4), dpi=150)
    vals = [r["agnostic_AP50"][0] * 100 for r in rows]
    errs = [(r["agnostic_AP50"][1] or 0) * 100 for r in rows]
    ax.bar(ids, vals, yerr=errs, color="#3b6ea8", capsize=3)
    ax.set_ylabel("any-weapon AP50 (%)")
    ax.set_title("Ablation: what each step adds")
    for i, v in enumerate(vals):
        ax.text(i, v + 1, f"{v:.1f}", ha="center", fontsize=7)
    fig.tight_layout()
    fig.savefig(OUT / "ablation_ap50.png")
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(max(5, 0.7 * len(ids) + 2), 3.4), dpi=150)
    width = 0.38
    tiny = [(r["recall_tiny"][0] or 0) * 100 for r in rows]
    small = [(r["recall_small"][0] or 0) * 100 for r in rows]
    xs = range(len(ids))
    ax.bar([x - width / 2 for x in xs], tiny, width, label="<16 px", color="#c2553a")
    ax.bar([x + width / 2 for x in xs], small, width, label="16-32 px", color="#e0a43a")
    ax.set_xticks(list(xs))
    ax.set_xticklabels(ids)
    ax.set_ylabel("recall at deployment threshold (%)")
    ax.set_title("Small-weapon recall by size")
    ax.legend(fontsize=7)
    fig.tight_layout()
    fig.savefig(OUT / "recall_by_size.png")
    plt.close(fig)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["list", "build", "run", "table"])
    ap.add_argument("ids", nargs="*", help="experiment ids for `run`, or all")
    ap.add_argument("--seeds", nargs="*", type=int, default=None)
    ap.add_argument("--config", default=str(CONFIG))
    ap.add_argument("--device", default="cpu", help="for scoring; training picks cuda/mps itself")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    cfg = load(Path(args.config))
    if args.cmd == "list":
        for eid in ORDER:
            e = cfg["experiments"].get(eid)
            if e:
                print(f"{eid:3s} {e['kind']:9s} {e['title']}" + (f"  [needs {e['needs']}]" if e.get("needs") else ""))
        return
    if args.cmd == "build":
        return build_datasets(cfg, args.dry_run)
    if args.cmd == "table":
        return write_table(cfg)
    ids = ORDER if args.ids in (["all"], []) else args.ids
    unknown = [i for i in ids if i not in cfg["experiments"]]
    if unknown:
        sys.exit(f"unknown experiment(s): {unknown}")
    seeds = args.seeds or cfg.get("seeds", [13])
    failed = {}
    for eid in ids:
        try:
            run_one(cfg, eid, seeds, args.dry_run, args.device)
        except (Exception, SystemExit) as e:          # one broken experiment must not stop the rest
            if len(ids) == 1:
                raise
            failed[eid] = f"{type(e).__name__}: {e}"
            print(f"[{eid}] FAILED: {failed[eid]}")
    if failed:
        sys.exit("failed: " + "; ".join(f"{k} ({v})" for k, v in failed.items()))


if __name__ == "__main__":
    main()
