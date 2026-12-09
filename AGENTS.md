# Aegis — AI Smart Surveillance System


## Running the system

```bash
./run.sh                      # one command: backend + pipeline + frontend
# or: make run

./run.sh path/to/video.mp4    # custom video
./run.sh --no-pipeline        # API + dashboard only
make stop                     # kill :8000 and :5173

# First-time setup (once):
./scripts/setup.sh

# Manual:
uvicorn backend.main:app --reload --host 0.0.0.0 --port 8000
python main.py --video data/demo/clips/sample.mp4
cd frontend && npm run dev
```

## Architecture facts

- **Entrypoint**: `main.py` → `core/app/factory.py` → `SurveillancePipeline` (6 stages)
- **Pipeline stages**: Detection → Tracking → Recognition → Behavior → Analytics → Output
- **Auto alerts**: `utils/alerts/notification_hub.py` → `POST /api/v1/alerts/dispatch` → DB + audit + WebSocket + GPS
- **Config**: `config/config.yaml`, `config/cameras.yaml`, `config/models.yaml` (via `utils/config/`)
- **Paths**: `paths.py` — single source for `data/watchlist`, `data/demo/clips`, etc.
- **Face recognition**: `core/recognition/face_recognizer_db.py` + encodings stored in the DB (PostgreSQL or SQLite)
- **Dashboard**: `frontend/src/` — components, hooks, services
- **Reports API**: `GET /api/v1/reports/incident`
- **Tests**: `pytest tests/` (backend, 70% coverage gate in CI); `cd frontend && npm test` (Vitest, `src/lib`); `npm run e2e` (Playwright smoke against `scripts/e2e_server.py`: temp SQLite, outside channels blanked; first run `npx playwright install chromium` or `PW_CHANNEL=chrome`)
- **Docs**: `docs/ARCHITECTURE.md`, `docs/DEFENSE.md`

## Directory conventions

- `data/watchlist/` — watchlist face images (JPG/PNG; `scripts/convert_heic.py` for HEIC)
- `data/demo/clips/` — demo video files
- `core/pipeline/stages/` — modular CV stages
- `backend/services/alert_dispatcher.py` — central alert dispatch
- `scripts/` — setup, seed, evaluate, defense demo, deploy

## Quirks

- `INTERNAL_API_KEY` in `.env` must match between backend and pipeline
- Camera GPS in `config/cameras.yaml` or `config/config.yaml`
- Local webcams: prefer `source: device:<unique id>` over an index (`utils/media/devices.py`). OpenCV numbers cameras in unique-ID order, so plugging one in renumbers the others. The Cameras page lists connected devices (`GET /api/v1/cameras/devices`); a new one stays unused until an admin clicks "Use this camera". Pause/Resume is the `enabled` flag in `cameras.yaml`
- Press `S` for pipeline stats, `T` for thermal, `Q` to quit
- Face work runs in worker subprocesses (`core/recognition/face_worker.py`, `FACE_WORKERS`, default 1): dlib next to PyTorch/MPS in one process segfaults. Detector is YuNet (`models/face_detection_yunet_2023mar.onnx`, fetched by `ensure_local_env.py`; dlib is the fallback)
- Read model results (`read_boxes`) inside the model lock: MPS tensor reads outside it crash the process
- Dashboard stream: `STREAM_HUD=clean|full`, `STREAM_FPS`, `STREAM_WIDTH`, `STREAM_QUALITY` (clean = people boxes only; full = local-window HUD)
- Cross-camera tracking: red-alert subjects (watchlist match, armed) are remembered by whole-body appearance in `core/tracking/cross_camera.py` (one tracker shared by all camera threads of `main.py --multi`; model `models/person_reid_youtu_2021nov.onnx`). A lookalike on any camera becomes `ctx.tracked` → `PERSON_TRACKED` alert + captures + "TRACKING" box. `ctx.live_flags` rides the heartbeat (`flags`) to the Live page tile. Tune with `XCAM_MATCH_THRESHOLD`
- Capture basket: while a critical subject is in view the pipeline uploads a zoomed still every `CAPTURE_INTERVAL_SECONDS` (`utils/alerts/capture.py` → `POST /api/v1/captures/ingest` → `ALERT_CAPTURE` on the alerts WebSocket → `frontend/src/components/CaptureBasket.jsx`). A still is only kept if a critical alert for that camera exists in the last 15 min. The basket's "Criminals only / + Suspicious" toggle is the `capture.scope` config entry (`red`|`suspicious`, `PUT /api/v1/captures/scope`); with `suspicious`, people flagged for `SUSPICIOUS_BEHAVIOR` (a high alert) are captured too. The pipeline reads it from `/config/runtime` (polled every 30 s). Gender/age come from the optional `models/genderage.onnx` (`utils/face_attributes.py`) and are estimates
- Criminal evidence folders: the first `CRIMINAL_EVIDENCE_PER_ALERT` (3) basket stills of a `CRIMINAL_DETECTED` / `WEAPON_DETECTED` / `PERSON_TRACKED` / `ASSOCIATE_CRIMINAL` alert are filed as system snapshots on its incident (`backend/services/criminal_evidence.py`, called from `captures/ingest` after the capture commits), then face grouping puts the face in a People folder (Evidence page): the watchlist person's own folder, else the same face's folder or a new one named "Armed criminal" (status `armed`) / "Criminal associate". Pipeline `evidence` rows (save_evidence_db) are a separate table and never reached the folders
- Dev machine is an 8 GB MacBook: on battery / Low Power Mode or with Chrome+Cursor open it swaps and video stutters. Measure smoothness on AC power
- Action recognition: MMAction2's pretrained ST-GCN (NTU-60, COCO-17 2D joints) rebuilt without mmcv and exported to `models/action_stgcn_ntu60.onnx` by `scripts/export_action_model.py` (run by `ensure_local_env.py`). `core/analysis/action.py` classifies each person's last 3 s of YOLO-pose keypoints (plus the nearest other person) on a background thread via OpenCV DNN (~150 ms/clip CPU). Only staggering (→ `SUSPICIOUS_BEHAVIOR` reason) and falling (→ `FALL_SUSPECTED`) raise anything. Its fighting/pushing classes were dropped: they missed real CCTV fights and couldn't tell staged fights from normal clips (nor could the public VideoMAE fight models tried); there is no fight detector yet. Tune under `action:` in `config/config.yaml`

- Subject paths on the maps: pipeline alerts carry `target_key` (`name:<person_id>`, `armed:<cam>:<track>`, `assoc:<cam>:<track>`; the same keys as `core/tracking/cross_camera.py`). `/alerts/dispatch` turns them into a sighting on a `CrossCameraTrack` (`services/tracking.subject_from_alert` → `dispatch_alert(track_target=…)`); a later sighting of a subject with a running incident joins THAT incident. `GET /map/paths` → Map page "Paths" layer (`OpsMap`), and the Command map
- Meeting a red-alert subject: `core/analysis/association.py` (`AssociateMonitor`, in the output stage) adds up time two people stand side by side (same depth). `threshold.associate_suspicious_seconds` (120) → `ASSOCIATE_SUSPICIOUS`; `threshold.associate_criminal_seconds` (300) → `ASSOCIATE_CRIMINAL` (critical, review required) and the person becomes a cross-camera subject. Admin sets both in Settings → Live thresholds (kept ordered by the API); pushed to cameras through `/config/runtime`
- ANPR: full Bangladeshi plates are 17-22+ characters normalised; `plausible_plate` accepts them when they parse, `bd_plate.parse` splits glued English OCR (`DHAKAMETROGA123456`). `PlateVoter` fuses reads that each slip on a different character; `LicensePlateDatabase.match` returns exact / fuzzy (one character off → "possible" alert). Plate columns are 40 characters (migration 0023)
- Weapon sources: the trained model (`models/weapon_yolo.pt`) plus COCO "knife" from the person model's own pass (`weapon.coco_knife`, `core/detectors/detector.py detect_all`; knives get their own floor, people keep `confidence_threshold`); both go through the same WeaponScreen + 4-of-6 confirmation. The deployed model (run 20261124-120822, `datasets/weapons_all`) trained with val == train: its mAP is memory, and it fires on 18 of 24 no-weapon webcam captures (`datasets/weapons_neg/images/*/cap*`, hands hidden → "ramda" on the torso); thresholds cannot fix that, only retraining with negatives and more held weapons. `training/train_detector.py` now refuses a val/test split that leaks into train (`--allow-leak` to override). Fair checks: held-out `datasets/weapons_neg/images/test` (weapons + cap17-24)
- Retraining the weapon model: `scripts/capture_weapon_frames.py --label positive|negative --name <session>` records the laptop camera (default source; stop the pipeline first) into `datasets/weapons_own/<session>`, pre-labelled (check every box, then delete `needs_check.txt`); `python -m training.build_weapon_dataset --overwrite` → `datasets/weapons_v2` (3 classes, whole sessions per split, dedup by bytes, leak check); train with `training/configs/weapon_v2.yaml`
- Tests set `WATCHLIST_AUTO_ACTIVATE=0` (conftest): they check the two-person approval; dev auto-activation has its own test
- One pipeline per checkout: `main.py` takes an flock on `.run/pipeline.lock` (`utils/system/single_instance.py`) and exits 3 if another holds it; run.sh's supervisor does not restart on 3. `make stop` ends run.sh (`.run/run.pid`), the pipeline and the ports. Before this, ports-only `make stop` left pipelines running and each `./run.sh` added one: three `main.py --multi` on one webcam writing one SQLite file, and the dev DB corrupted (evidence + alert_captures). Never touch `data/ai_sss.db*` while anything holds it
- Incident titles: built from the alert message without its SMS parts (GPS, Maps link, camera, enrolment id) by `incident_service.incident_title` and, for older rows, `frontend/src/lib/incidentTitle.js`; the full message stays the description. Icons are bare SVGs: size every one placed inside text
- Track ids in the pipeline are strings (`"7"`, DeepSORT style; `UNASSIGNED` is int -1): never compare one with a number, use `notification_hub.track_number()`. A `track_id >= 0` in `weapon_detected` raised TypeError after every confirmed weapon, so no weapon alert ever reached the dashboard (evidence was saved, then the frame failed)
- Camera position: `cameras.geo_source` says where lat/lng came from (`manual` | `device` = this computer's browser location | `camera_ip` / `site_ip` = IP geolocation, city-level, km off | NULL = unverified, e.g. the config.yaml `camera_lat/lng` stand-in). A camera added without lat/lng is IP-located (`backend/services/camera_geo.py`; LAN cameras and webcams use the site's public IP); unverified stand-in cameras are located once per API process on the first camera list. "Detect location" (Cameras page / Map) = `POST /cameras/{id}/locate`; for a webcam the dashboard sends the browser position. `GEOIP_PROVIDER=ipwho|ipinfo|off` (tests set off). Re-run `make police` after a camera moves (station box is centred on it)
- Police for a camera: `make police` (`scripts/seed_police.py --camera <id>`): station + officers linked in `camera_officers`; criminal / weapon alerts page them, else the nearest on-duty officer of the camera's area (`officer_dispatch.officers_for_alert`)
- Demo data: `make tour` / `python scripts/seed_feature_tour.py [--reset]` (in-process, outside channels off, everything named `tour_*`)
- Tests: never hard-code `INTERNAL_API_KEY` or rely on files in `data/` or `models/` (CI has neither); set env per test with `monkeypatch` (several older modules set `ALERT_DEDUPE_SECONDS=0` process-wide)
- `requirements.txt` pins `opencv-python-headless` to the same version as `opencv-python` (easyocr pulls headless; unpinned it installed 5.x over 4.12); `scripts/setup.sh` reinstalls the GUI build last so the local window works

## National system (docs/NATIONAL_SYSTEM.md)

- Events from cameras / simulator → `POST /api/v1/ingest/{vendor}/{camera}` → `services/event_router.py` → matchers in `services/matching/` (vehicle, face) → alerts, `services/tracking.py` (lookouts, same-incident chain), `services/notify.py`
- Watchlist entries alert only when approved by a second person and unexpired (`services/watchlist_gov.py`); legacy adoption runs once
- `python scripts/simulate.py seed|run` drives the whole flow; `tests/integration/test_simulator.py` runs it in-process
- Tests never touch dev data: `tests/conftest.py` sets a temp DB and `AEGIS_CAMERAS_YAML`, `AEGIS_UPLOADS_DIR`, `AEGIS_DATASETS_DIR`, `AEGIS_MODEL_STORE`, `AEGIS_MODELS_DIR`; the e2e server does the same
- Request handlers must not open a second DB session (pool starvation); async routes take their connection on the event loop
- Modals are portalled to `<body>` (`components/ui.jsx`)
- Several API workers: needs `REDIS_URL`; shared state is in `backend/services/cluster.py` (WS fan-out, heartbeats via `system_routes.pipeline_cameras()`, frames, rate limits, `run_as_leader` for background loops, `startup_lock`). Read camera heartbeats through `pipeline_cameras()` / `pipeline_status()`, never `_pipeline_status` directly
- Tests run without Redis and with `APPEARANCE_INDEX=false` (conftest); `tests/integration/test_cluster.py` starts its own redis-server
- `alembic/env.py` must import every model module (same list as `init_db`), or `alembic check` fails on foreign keys
- WebSocket broadcasts on shared channels carry ids only for anything personal (e.g. `INCIDENT_MESSAGE`); clients re-fetch through the API, which applies visibility
- Production deployment: `docs/PRODUCTION.md`
- Weapon detection: `core/detectors/weapon_detector.py` `mode` (`config.yaml` `weapon.mode`: full | person_crop | both) also runs the model on enlarged person crops; it needs `people=` (ctx.human_detections). Train for CCTV distance with `training/synth_weapons.py` + `configs/weapon_cctv.yaml`, score with `training/evaluate_weapons.py`. Never validate on training images (`datasets/weapons_all` has val == train)
- An armed person is a criminal subject for the rest of their track (`OutputStage._update_armed` → `ctx.armed_criminals`, dropped `armed_forget_seconds` after the track is gone): red "CRIMINAL  ARMED" box, captures, evidence, cross-camera following, even with the weapon hidden. Not `CRIMINAL_DETECTED` (that is the watchlist type; the backend rejects it for names off the watchlist): alerts stay `WEAPON_DETECTED` with "person flagged as ARMED CRIMINAL"
- Weapon alerts and boxes say only "WEAPON" / "CRIMINAL  ARMED", never the type (user decision 2026-12-05: the model's type guesses were unreliable); the majority class (`WeaponConfirmer.confirmed_detection`) is still stored as `weapon_class` for the review queue. Alerts say whether it is in hand and raised above the shoulders. Unheld hits that sit still in one spot for `weapon.fixture_still_seconds` become scene fixtures and stop alerting (`StaticObjectFilter`; a held one always counts). Optional looks: `weapon.hand_crops` (wrists of the last pose pass, wired via `DetectionStage.pose_source`) and `weapon.tiles` (1080p+). With more people than `max_crops`, person crops rotate through the crowd. An alert rejected as `false_detection` sends its capture stills to the review queue as weapon negatives (`services/ml.py weapon_negatives`)
- Weapon latency is the model, not the pipeline: replaying DVR clips (`data/recordings/<cam>/continuous`) showed the phone-held weapon at 0.12-0.47 for ~15 s before it reached 0.55; the confirm step then took 1-2 frames. `weapon.strong_hits`/`strong_score` (2 hits ≥ 0.7) confirm sooner; `weapon.tta` lifts recall on some clips but raises false hits (off). When replaying with one YOLO object at several `imgsz`, results leak between calls: use one model object per setting
- Weapon model: train on `datasets/weapons_neg` (`training/configs/weapon_neg.yaml`): the 10-class photos plus ~250 no-weapon images (people, phones, rooms). A model trained without them (e.g. on `datasets/weapons_all`, whose val set is its train set) calls a seated person "churi" and hanging clothes "ramda". Runtime guards in `core/analysis/weapon_confirm.py` (`WeaponScreen`): box size vs frame/person, per-class minimum, hidden-hands minimum, 4-of-6-frame confirmation; person tracks need one detection ≥ `person_confirm_conf` (0.6). Tune under `weapon:` in `config/config.yaml`
- Pipeline stages fail alone: `PipelineStage.__call__` catches an exception, keeps the frame going to later stages, logs the trace at most every 30 s and counts it; counts ride the heartbeat (`stage_errors`) to System status ("output failed ×3"). `get_stats()` has `recent_ms`/`max_ms`/`errors` (press `S`)
- Alert video clips: `backend/services/alert_clip.py` (`alert_clip_loop`, leader-only, every `CLIP_LOOP_SECONDS`) cuts `CLIP_BEFORE_SECONDS`/`CLIP_AFTER_SECONDS` (10/10) around each critical alert that opened an incident from the continuous DVR segments (`RecordingClip`, registered only when the 60 s segment closes, so it waits up to `CLIP_GIVE_UP_SECONDS`) and files it as system video evidence. Timeline `CLIP` / `CLIP_UNAVAILABLE` marks it done
- Health alerts beyond offline: `maintenance.AIWatch` raises `AI_STUCK` (heartbeat `ai_age_s` > `AI_STUCK_SECONDS`, 60) / `AI_RESTORED`, and `STAGE_FAILING` when a stage's `stage_errors` grows by `STAGE_FAILING_MIN` (5), at most hourly per camera+stage
- Fights: `fight.enabled` (off) → `ctx.fight_tracks` → `FIGHT_SUSPECTED` (high, review required: a heuristic). Not a trained model
- Phone push (`frontend/public/sw.js`) shows the subject's capture (fetched with the session and embedded: the notification loads images without cookies) and a Directions action
- Find by clothing (Command map, `GET /captures/by-clothing`): searches capture-basket stills of red-alert subjects only, never live video; audit-logged (`CLOTHING_SEARCH`). Colour names are `utils/face_attributes._colour_name`'s; stored as `{name, hex}`
- Armed subjects never show a weapon type: `tracking.shown_label` maps old "Armed person (churi)" labels to "Armed criminal"
- `make train-weapon` (≈1 h, run in your own terminal) then `make weapon-compare` (old vs v2 on the v2 held-out split)
- Armed status vs tracker ID switches: DeepSORT can move a track id to another person (2026-12-05: armed man stepped back, a bystander walked up under track 23 and was boxed "CRIMINAL ARMED" + captured for 85 s). `OutputStage._update_armed` keeps up to 5 ReID looks of the armed person while the weapon is seen; with the weapon hidden, 2 checks in a row with median similarity < `ARMED_SAME_PERSON` (0.6; measured same 0.69-0.82, bystander median 0.49) end it. No ReID model → armed only 5 s after the weapon. The cross-camera gallery learns an armed subject only on frames the weapon is seen (`step(learn=…)`)
- Weapon detector experiments (`docs/WEAPON_DETECTOR.md`): staged sessions via `training/weapon_sessions.py` (extract / import-labels), `training/experiments.py build|run|table` (definitions in `training/configs/experiments.yaml`; every model scored on the test split of `datasets/exp/E3` by `training/eval_detector.py` + `training/detection_metrics.py`). P2 / CBAM model YAMLs in `training/models/` (`register_custom_modules()` before building CBAM). Training code takes class names from `training/weapon_classes.py`, not the backend (Kaggle has no backend deps); keep it in step with `notification_hub.WEAPON_KIND` (a test checks)
- FYDP contributions (`docs/CONTRIBUTIONS.md`): one table of every baseline-vs-modified experiment and its script. Plates: `training/synth_plates.py` (BRTA-layout renders; needs Pillow with libraqm for Bangla conjuncts) → `training/train_plate_ocr.py` → `models/plate_reader.onnx` (+ `.labels.json` city/class order); runtime `anpr.recognizer: platenet` reads detector crops first, EasyOCR only below `reader_min_conf`. Fight: `fight.method: stgcn` + `models/fight_stgcn.onnx` (`training/train_fight.py`, same `action.make_clip` input as the runtime), else the heuristic. Weapon guards are built in one place (`weapon_confirm.weapon_guards`) for the pipeline and `training/eval_alert_chain.py`. `weapon.score_temperature` (from `training/calibration.py`) rescales scores before every threshold. `PRIVACY_BLUR=stream|all` pixelates non-subject faces in the stream / capture stills (`utils/privacy.py`). `FACE_EMBEDDER=adaface` needs a re-embedded watchlist
