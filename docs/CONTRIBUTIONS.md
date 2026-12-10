# Original contributions: what is built, how to run each experiment

Plan: "Aegis — Original Contribution Plan (FYDP)". Every item below is code in this repo with a
baseline-vs-modified experiment. **None of the experiments has been run on real data yet**: they
need the datasets (own recordings, public sets) and a GPU (Kaggle / Colab T4). The column "needs"
says what.

Rule for every experiment: test split by whole session / camera / video, 3 seeds (mean ± std),
baseline run on the same test set, numbers reported even when the change does not help.

| ID | Contribution | Code | Baseline → modified | Needs |
|---|---|---|---|---|
| W1 | Weapon detector ablation (B1-B2, E1-E8) | `training/experiments.py`, `docs/WEAPON_DETECTOR.md` | YOLO-World / public gun-knife / deshi-only → + data → + P2 → + CBAM | own sessions, T4 |
| W2 | Temporal confirmation on video (E6, E7) | `training/eval_video.py`, `training/eval_detector.py --mode` | per-frame → N-of-W; full / tiles / person crops | 30+ pos / neg DVR clips |
| S1 | Alert-chain ablation | `training/eval_alert_chain.py` (guards shared with the pipeline: `weapon_confirm.weapon_guards`) | L0 detector → L1 size → L2 person/hand → L3 N-of-W → L4 fixtures | same clips as W2 |
| P1 | Plate detector | `training/train_detector.py --config training/configs/plate.yaml` | whole-vehicle OCR → plate-crop OCR | 300-500 boxed frames |
| P2 | Layout-aware BD plate reader (PlateNet) + synthetic BRTA plates | `training/synth_plates.py`, `training/train_plate_ocr.py`, `core/analysis/plate_reader.py`, `training/eval_plates.py` | EasyOCR → PlateNet (synthetic) → PlateNet (+ real), each ± PlateVoter | real labelled crops, T4 ~1-2 h |
| F1 | Quality-aware track aggregation for watchlist faces | `core/recognition/track_aggregate.py`, `scripts/eval_face_tracks.py` | per-frame 2-vote → quality-weighted top-k template | consented volunteer walks at 2/4/6 m |
| F2 | AdaFace embedder | `core/recognition/embedder.py` (`FACE_EMBEDDER=adaface`) | SFace → ArcFace → AdaFace (same eval as F1) | `models/face_adaface.onnx`; re-embed watchlist (`scripts/reembed_faces.py`) |
| A1 | Fight classifier: ST-GCN fine-tuned on CCTV fights | `training/train_fight.py`, `core/analysis/fight.py FightClassifier` (`fight.method: stgcn`) | heuristic → NTU-60 pretrained → fine-tuned (video level) | RWF-2000, SCFD, 40 own clips; T4 minutes |
| A2 | Camera-view skeleton augmentation | `training/train_fight.py --augment` | A1 without → with | as A1 |
| R1 | Person re-ID fine-tune | `training/train_reid.py --format market --config training/configs/reid_person.yaml --baseline` | YouTu (deployed) → Market-1501 → + own cameras | Market-1501, own multi-camera IDs |
| R2 | Tracker comparison | `training/eval_tracking.py` | DeepSORT (hist / reid) → ByteTrack → BoT-SORT | 5 min of CVAT-labelled ids (MOT 1.1) |
| D1 | BD vehicle classes | `training/convert_bd_vehicles.py` → `train_detector.py` | COCO classes → + CNG / leguna / easy-bike / rickshaw | DhakaAI / Poribohon-BD |
| D2 | Night robustness | `training/lowlight.py augment / night` | baseline → + low-light copies, scored on the night split | as D1 |
| C1 | Score calibration | `training/calibration.py`, `weapon.score_temperature` | raw → temperature-scaled (ECE, reliability diagram) | E3 val / test |
| E1 | INT8 edge models | `scripts/quantize_models.py` | FP32 → INT8 dynamic → INT8 static (ms, size, agreement, mAP) | 100-300 own frames |
| E2 | Distillation to nano | `training/distill_detector.py` + `training/models/yolov8n-p2-weapon.yaml` | n-P2 alone → n-P2 + teacher labels → s-P2 teacher | E4 model, unlabelled frames |
| PR | Bystander face pixelation | `utils/privacy.py` (`PRIVACY_BLUR=stream|all`), `scripts/eval_privacy_blur.py` | clear → Gaussian → pixelated: re-identification rate | volunteer photos |
| PO | Pose reliability vs person size | `scripts/measure_pose.py` | (measurement, pose stays pretrained) | DVR clips |
| L | Load test | `scripts/loadtest/ingest_bench.py`, `docs/LOAD_TEST.md` | 1 / 4 / 16 / 64 cameras | test deployment |

## Smoke-checked here (8 GB Mac, no real data)

- `synth_plates` renders correct Bangla conjuncts (Pillow + libraqm) and degrades plates to 20-64 px;
  `train_plate_ocr` trains, exports ONNX (onnxruntime vs torch max diff 2e-7) and `PlateNetReader` reads it.
- `quantize_models` on the deployed re-ID model: 107 MB → 27 MB; 247 → 17 ms per crop (static INT8,
  all threads); cosine to FP32 0.997. Calibration frames were not camera frames: redo with real ones.
- Unit tests: `tests/unit/test_contributions.py` (metrics, decoders, converters, guards, privacy).

## Order (6 weeks)

Weeks 1-2 record and label (weapon sessions, plate boxes, volunteer walks, fight clips); weeks 3-4
train on Kaggle; end of week 4 numbers freeze; weeks 5-6 video evaluation, failure analysis, report.
