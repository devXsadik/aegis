# Weapon detector: dataset, model, experiments

The project's own ML contribution. Public models do not know Bangladeshi deshi weapons (ramda,
chapati, boti, churi) and miss weapons at CCTV size (15-40 px on a 1080p frame). This document is
the procedure: collect and label a dataset, train a small-object model, and measure every step
against baselines on the same held-out footage.

| Step | Code | Output |
| --- | --- | --- |
| 1. Record staged sessions | phone / CCTV camera, protocol below | `.mp4` per session |
| 2. Cut into frames | `training/weapon_sessions.py extract` | `datasets/weapons_own/<session>/` |
| 3. Label | CVAT or Roboflow, then `weapon_sessions.py import-labels` | YOLO labels per session |
| 4. Build datasets + card | `training/experiments.py build` | `datasets/exp/E2`, `E3`, `DATASET_CARD.md` |
| 5. Train + score | `training/experiments.py run …` | `runs/experiments/<ID>/seed<k>/` |
| 6. Video false alarms | `training/eval_video.py` (E7) | false alarms/hour vs time-to-alert |
| 7. Table + charts | `training/experiments.py table` | `runs/experiments/results.md`, `.csv`, `.png` |

## 1. Recording protocol

- **20-30 sessions**, each a separate `.mp4` of 1-3 minutes. One session = one camera position, one
  place, one light, the same people and props. Vary between sessions: day / evening / night (IR),
  2-3 cameras or mounting heights (2.5-4 m, looking down like CCTV), distance 3-10 m, 1-3 people,
  indoor / outdoor.
- **Props only** (wooden / plastic / blunted replicas, toy guns), filmed by the team in a private
  place or with permission. Everyone on camera signs a consent form for research use and
  publication. Tell the supervisor before filming.
- In each positive session people walk, turn, raise and lower the weapon, hold it against the body,
  and hide it for a while (hidden frames get empty labels: that teaches "not visible = no box").
- Record **negative sessions** too: the same places with phones, umbrellas, bottles, bags, sticks
  that are not weapons (e.g. a broom), empty hands. They are both training negatives and the
  weapon-free video for E7.
- Keep the camera settings of the deployment (1080p, H.264). No zooming in.

Target after labelling: 500+ boxes per class (blade, firearm, blunt) across sessions, and about as
many weapon-free frames.

## 2-3. Frames and labels

```sh
python -m training.weapon_sessions extract clips/s01.mp4 --session s01_day_cam1_ramda \
    --label positive --camera cam1 --light day --distance 6 --people 2 --props ramda,churi
python -m training.weapon_sessions extract clips/n01.mp4 --session n01_day_cam1 --label negative
```

Frames every 0.5 s; near-identical frames are dropped. Upload `datasets/weapons_own/<session>/images`
to CVAT (one task per session) or Roboflow. Classes: `blade`, `firearm`, `blunt` (local names such
as ramda / pistol / rod are mapped automatically). Box rule: the visible weapon only, not the hand;
a partly hidden weapon gets a box around the visible part; a fully hidden one gets none. Export
"YOLO 1.1" (CVAT) or "YOLOv8" (Roboflow) and import:

```sh
python -m training.weapon_sessions import-labels datasets/weapons_own/s01_day_cam1_ramda export.zip
python -m training.weapon_sessions summary
```

A session is used only when every frame has a label file (`needs_check.txt` is then removed).

To choose the test sessions yourself (recommended: one camera or one day never seen in training),
create `training/configs/weapon_splits.yaml`:

```yaml
s07_night_cam3_boti: test
s12_day_cam3_pistol: test
n04_night_cam3: test
s05_evening_cam2_rod: val
```

Unlisted sessions are split automatically, whole sessions per split.

## 4. Datasets

```sh
python -m training.experiments build
```

builds `datasets/exp/E2` (real photos + synthetic) and `datasets/exp/E3` (real + own + negatives +
synthetic) with `training/build_weapon_dataset.py`, and writes `DATASET_CARD.md`, `card.json` and
`size_histogram.png` next to each. Fill in the TODO lines of the card (who filmed, consent, licence).
Synthetic composites (`training/synth_weapons.py`, see `training/README.md`) are only ever in
train / val. The **test split of E3 is the benchmark for every experiment**.

## 5. Model

`training/models/yolov8s-p2-weapon.yaml`: YOLOv8s with an extra **stride-4 (P2) detection head**.
The stock head predicts at strides 8/16/32; a 20 px blade covers 2-3 cells of the stride-8 grid and
most of it is gone after downsampling. The P2 branch upsamples the neck once more and joins the
stride-4 backbone feature, so Detect gets four scales. Backbone weights come from COCO `yolov8s.pt`;
the neck and head are trained on our data. Cost: 28.6 → 36.9 GFLOPs at 640 px (3 classes).

`training/models/yolov8s-p2-cbam-weapon.yaml` (E8) adds CBAM attention (channel + spatial) on the
four maps that enter the head.

## 6. Experiments

| # | Setup | Shows |
| --- | --- | --- |
| B1 | YOLO-World zero-shot ("knife", "machete", "gun", …) | what a pretrained open-vocabulary model does without our data |
| B2 | YOLOv8s on a public gun/knife dataset | whether foreign weapon data transfers to deshi weapons |
| E1 | YOLOv8s, BD_Deshi photos only, 10 classes | the old approach |
| E2 | + 3 classes + synthetic CCTV composites | data engineering |
| E3 | + own staged footage + hard negatives | real domain data |
| E4 | + P2 head, imgsz 960 | the architecture change |
| E5 | YOLO26s on the E3 data, imgsz 960 | a modern baseline (small-target-aware label assignment) |
| E6 | E4 model: full frame vs SAHI-style tiles vs person crops vs both | inference strategy, accuracy vs ms/frame |
| E7 | E4 model on video: N-of-W temporal confirmation sweep | false alarms/hour vs time to alert |
| E8 | E4 + CBAM attention | whether attention adds anything (report it either way) |

Metrics (`training/detection_metrics.py`, `training/eval_detector.py`): mAP50, mAP50-95, per-class
AP, any-weapon AP50 (the alert does not use the kind), AP50 on own footage only, recall per object
size (<16, 16-32, 32-64, ≥64 px) at the deployment threshold, share of weapon-free frames with a box,
ms per frame. Training experiments run with seeds 13, 17, 42; the table shows mean ± std.

Definitions live in `training/configs/experiments.yaml`. B2 needs a public gun + knife dataset in YOLO
format at `datasets/public_gun_knife` (e.g. a Roboflow Universe weapon set; check its licence).
E7 needs `data/eval/weapon_video/negative/*.mp4`, `positive/*.mp4` and `positive.csv`
(`clip,start_s,end_s`: when the weapon is visible). Use sessions from the **test** split only.

## Running on Kaggle (free T4)

1. Upload the repo (or `git clone` it in the notebook) and the `datasets/` folder as a Kaggle dataset.
2. In a notebook with GPU T4 and Internet on:

```sh
pip install -r training/requirements-train.txt
python -m training.experiments build
python -m training.experiments run E1 E2 E3 E4 --seeds 13          # first pass, ~6-8 h
python -m training.experiments run B1 B2 E5 E6 E8 --seeds 13
python -m training.experiments run E3 E4 --seeds 17 42             # seeds for the key comparison
python -m training.experiments run E7                              # after the video clips exist
python -m training.experiments table
```

`run` skips seeds that already finished, so a session that times out can continue. Download
`runs/experiments/` at the end of each session (the Kaggle working folder is lost). Rough T4 times
with ~3,000 training images: 1 h per 640 px run, 2.5-3 h per 960 px P2 run; 3 seeds of everything
does not fit one week of Kaggle GPU quota, so 3 seeds go to E3 and E4 first.

Install the best model: copy its `best.pt` to `models/weapon_yolo_v3.pt`, set `weapon_model` in
`config/config.yaml`, and keep `weapon.mode: both`. The runtime's Ultralytics loads YOLOv8 P2 /
CBAM weights; check once with `python -m training.eval_detector --model models/weapon_yolo_v3.pt
--data datasets/exp/E3` on the laptop.

## The deployed model, scored fairly (2026-12-10)

`models/weapon_yolo.pt` is run `det-20261124-120822`: YOLOv8s fine-tuned 80 epochs on the 136 photos
of `datasets/weapons_all`, 10 classes. That dataset's val set is its train set, so its mAP50 0.85 is
memory. 13 of its training images are also in the test split of every other weapon dataset
(`weapons`, `weapons_neg`, `weapons_v2`, `weapons_cctv`): any score on those splits is inflated too.
With those 13 removed (scores in `runs/detector/20261124-120822/honest_eval/`, `training.eval_detector`,
conf 0.4, whole frame):

| Test set (leak-free) | Images | Weapons | Result |
| --- | --- | --- | --- |
| `weapons_cctv` test (synthetic CCTV-size composites + real photos) | 395 | 335 | mAP50 0.019, recall 1.8 % (6 of 335), precision 14 %; recall 0 below 64 px |
| `weapons_neg` test | 89 | 0 | a box on 19 % of weapon-free images |
| `weapons_v2` test | 67 | 0 | a box on 16 % of weapon-free images |

After removing the leak, `weapons_neg` and `weapons_v2` have **no weapon in their test split**: both own
sessions (`phone_ramda_1`, `phone_chapati_1`) went to train. There is no fair real-footage positive
test today; record more sessions and put whole sessions in `training/configs/weapon_splits.yaml` as
`test` before training v2 (`make train-weapon`), or its score cannot be trusted either. Score any model
with `--exclude-train <its training image folders>`: test images it trained on (by content) are left out.

## Honest limits

Staged props are not real crimes; the test set is small; synthetic data never counts in the score.
Write these in the report's limitations, together with any experiment that did not help.
