# Aegis — full-system review (2026-12-02)

Scope: the whole repository (pipeline, API, dashboard, CI), with a focus on weapon detection,
vehicle / number-plate reading, the maps, and a new "meeting a watchlisted person" rule.
Everything listed under *Fixed* and *Added* is in this branch with tests; *Next* is what is left.

## 1. Errors found and fixed

| # | Problem | Effect | Fix |
|---|---|---|---|
| 1 | **CI red on every commit since October.** 4 test modules hard-coded `INTERNAL_API_KEY=test-internal-key-for-ci`; CI sets its own key | 18 integration tests failed ("Unknown camera or bad token") | Tests read the key from the environment |
| 2 | `test_copy_database` copied the developer's `data/ai_sss.db` | Fails anywhere that file is missing (CI) | Copies the suite's own temp database |
| 3 | BoT-SORT re-ID test assumed `models/person_reid_youtu_2021nov.onnx` exists | Silent fallback to histograms → assertion failed in CI | Test provides a stand-in model file |
| 4 | OpenCV H.264 fallback test assumed an encoder PyPI wheels don't ship | Failed in CI | Skips when this OpenCV cannot encode H.264 |
| 5 | **`easyocr` pulled unpinned `opencv-python-headless` 5.x over the pinned 4.12** | OpenCV silently changed major version; the headless build has no `imshow`, so the local camera window (`S`/`T`/`Q`) breaks depending on install order | Headless pinned to the same 4.12; `setup.sh` re-installs the GUI build last |
| 6 | **Every complete Bangladeshi plate was discarded by ANPR.** `plausible_plate` capped plates at 12 characters; "ঢাকা মেট্রো-গ ১২-৩৪৫৬" is 17 once normalised (Chattogram plates 22) | Only a separately read number line could ever be confirmed; city / class letter were lost | Long reads pass when they parse as a BD plate |
| 7 | English OCR of a BD plate arrives without spaces (`DHAKAMETROGA123456`) and did not parse | Never matched the watchlist even when exact | `bd_plate.parse` splits glued city / METRO / class |
| 8 | `alerts.plate_number`, `events.plate_number`, `vehicle_detections.license_plate` were `VARCHAR(20)` | With #6 fixed, PostgreSQL would refuse the insert and the alert would be lost | 40 characters (migration 0023) |
| 9 | **Pipeline alerts never reached cross-camera tracking.** Only the national ingest matchers called `tracking.on_sighting`; `CRIMINAL_DETECTED` / `PERSON_TRACKED` from `main.py` did not | A watchlisted person seen on camera A then B was two unrelated alerts and two incidents; no line on any map | Alerts carry the subject key; see 3.1 |
| 10 | The command map drew a trail only for tracks with an incident, merging all tracks of that incident | Tracks without an incident had no trail; two subjects on one incident were drawn as one line | Each track draws its own hops |
| 11 | Weapon alert text said "WEAPON DETECTED" only, and the operator help said 3-of-5 frames while the config is 4-of-6 | Operators could not tell a pistol from a rod without opening the snapshot | Alert names the kind (FIREARM / blade / blunt + class), in hand, raised; help text corrected |
| 12 | Weapon person crops always went to the same `max_crops` people | In a crowd of 6, two people were never looked at closely | Crops rotate through everyone (confidence order kept) |
| 13 | A rejected (false) weapon alert left nothing for retraining | The model kept making the same mistake on the same camera | Rejected-as-false-detection stills go to the review queue as negatives |

CI result after the fixes, with CI's own environment: **all backend tests pass, 82 % coverage**
(gate 75 %), `alembic upgrade / check / downgrade` clean, lint clean, 30 frontend unit tests, 19
browser e2e tests. The workflow also runs on `claude/**` branches and by hand, cancels superseded
runs, and installs CPU-only PyTorch (as the Dockerfile does) instead of ~3 GB of CUDA wheels per job.

## 2. Weapon detection

### How it works now

```
frame ─┬─ whole frame ───────────────┐
       ├─ tiles (1080p+, optional) ──┤   one batched YOLO call, boxes mapped back, merged (NMS)
       ├─ person crops (rotating) ───┤
       └─ hand crops (optional) ─────┘
             │
WeaponScreen: tiny / body-sized / frame-sized boxes out; per-class minimum; not-in-hand needs 0.65,
              hands hidden 0.55; adds held (wrist on it) and raised (wrist above the shoulders)
             │
StaticObjectFilter: an unheld hit that sits still in one spot for 20 s is a fixture → ignored
             │
WeaponConfirmer: 4 of the last 6 frames on the same person; the alert names the class seen most
             │
alert: "WEAPON DETECTED: FIREARM (pistol) (in hand) — RAISED", subject armed:<cam>:<track>,
       captured, followed to other cameras, a line on the map
```

### What was added (all config under `weapon:` in `config/config.yaml`)

* **Hand crops** (`hand_crops`, off by default): a square around each visible wrist of the last pose
  pass, enlarged to `hand_crop_size`. A blade held at CCTV distance is 15-40 px; the whole-person
  crop enlarges it ~2x, a hand crop ~3-5x. Cost: a few small images in the same batch.
* **Tiles** (`tiles: 2`, off by default): SAHI-style 2x2 overlapping tiles for 1080p+ cameras, so
  the model sees each quarter at its own resolution. Catches weapons on people the person model
  missed. ~4x the full-frame cost: use on a GPU.
* **Fixtures** (`fixture_still_seconds`, `fixture_forget_seconds`): the main source of repeat false
  alarms on fixed cameras (a rod on a wall, a coat on a hook named "ramda") now alerts at most once.
* **Majority class + raised posture** in the alert; class kinds in `utils/alerts/notification_hub.py`.
* **Hard negatives from operators**: rejecting a weapon alert with reason "False detection" puts up
  to 3 capture stills in *Models & data → Review queue* (kind `weapon`). Added to a weapon dataset
  they export as empty-label images.

### How to make it better (in order of payoff)

1. **There is no weapon model in the repository** (custom-trained, not public), so weapon alerts are
   off on a fresh install. Train one: `training/configs/weapon_neg.yaml` (10 classes + ~250 no-weapon
   images). Without negatives the model calls seated people "churi".
2. **Measure before tuning.** Label 10-20 clips from your own cameras (`data/eval/clips/`), run
   `python -m training.evaluate_weapons` and `scripts/evaluate_accuracy.py`. Tune `class_min_score`
   and `confirm_hits` against a false-alert budget (e.g. ≤ 1 per camera per day).
3. **Feed back the review queue every week**: false-weapon stills → negatives; retrain; promote in
   the model registry (rollback is one click).
4. **Train for CCTV distance**: `training/synth_weapons.py` + `configs/weapon_cctv.yaml` (weapons
   pasted small into your own frames, and as enlarged person crops). Then switch `mode: both` and
   try `hand_crops: true`.
5. On a GPU: `yolov8s-p2.yaml` (extra small-object head) at `imgsz` 960-1280, and `tiles: 2`.
6. Fewer classes generalise better at distance: the 3-class set (blade / firearm / blunt) in
   `weapon_cctv.yaml` is the better production choice than 10 local blade names.

## 3. Maps

### 3.1 A subject seen on camera A, then B: one line on the map

Pipeline alerts now carry who they are about (`target_key`, the same keys the appearance tracker
uses): `name:<person_id>` for a watchlist match, `armed:<camera>:<track>` for an armed person,
`assoc:<camera>:<track>` for a criminal associate; plates for vehicles. The API records each
alert as a sighting on that subject's cross-camera track (the same tracking the national system
uses: direction, plausibility of the travel time, lookouts on the next cameras), and a sighting
of a subject that already has an incident is added to **that** incident (HANDOFF on its timeline)
instead of opening a new one.

* **Map → Paths** layer (`GET /map/paths?hours=`): one line per subject, coloured by kind
  (watchlist red, associate orange, armed purple, vehicle amber), an arrow on each leg for the
  direction of travel, numbered square pins in the order the cameras saw them (alert counts stay
  round, so the two never look alike), dashed legs for implausible travel times, the newest leg
  animated while the subject is live. Side card: every stop with time, method (face / appearance /
  weapon / plate) and travel time between cameras; "Zoom to path", "Open incident".
* **Command map** draws each track's own hops.

### 3.2 Map — what to do next

* Road-snapped paths (OSRM is already used for ETAs: `services/routing.py`) instead of straight lines.
* A time slider that replays one subject's path (the alert replay exists; extend it to paths).
* Officers' live positions on the operations map (they are on the command map).
* Tile server: OpenStreetMap tiles need internet; set `VITE_MAP_TILES` to a self-hosted server for
  a command centre without it.

## 4. Vehicles and number plates

Fixed: whole BD plates (#6-#8 above). Added:

* **Character fusion across frames**: OCR often slips on a different digit each read, so no two
  reads match and the plate never confirmed. Now 3 reads that are each within one character of
  the plate they agree on most confirm that plate (`fuse_reads`).
* **Two-line plates without a plate detector**: the city / class line and the number line come
  back from OCR as two fragments; they are joined when one sits just above the other.
* **Second look** (sharpened, Otsu black-and-white) when the first read of a plate crop finds nothing.
* **"Possible" matches**: a plate one character (or one OCR look-alike, 0/8, 5/6 …) away from a
  watchlisted one alerts as *possible*, with both plates in the message.
* **Cheaper**: no OCR on vehicles narrower than `anpr.min_vehicle_px` (80); at most
  `max_reads_per_frame` (2) OCR calls per frame, nearest vehicles first.
* A watchlisted vehicle seen on several cameras is a path on the map too.

Next: train the plate detector (`training/configs/plate.yaml`; without it OCR scans the whole
vehicle), add Bangla to `anpr.languages`, and train a dedicated BD plate recogniser — EasyOCR is the
weakest link. Turn on `vehicle_detection: accurate` (YOLOv8l) for small / far vehicles if the CPU allows.

## 5. Meeting a watchlisted person (new)

`core/analysis/association.py`. CCTV has no sound: "talking" is two people standing side by side
(feet within a body-height, same distance from the camera) for a long time. Short breaks are
bridged, 90 s apart restarts the count. Facing each other (from pose) is reported, not required.

| Time together | Alert | What happens |
|---|---|---|
| ≥ 2 min (`associate_suspicious_seconds`) | `ASSOCIATE_SUSPICIOUS`, high | Orange "MET <name> 2:04" box on the video; captured if the basket includes suspicious |
| ≥ 5 min (`associate_criminal_seconds`) | `ASSOCIATE_CRIMINAL`, critical | Red "ASSOCIATE" box; captured; followed on other cameras like the subject; a path on the map |

**Admin can change both times**: *Settings → Live thresholds* (30 s - 30 min and 1 - 60 min; the
API keeps suspicious < criminal; every change audit-logged; cameras pick it up within 30 s).

Safeguards, consistent with the rest of the system: the critical alert is *held for operator
review* (no webhook, SMS or officer dispatch before a person confirms), its text says "unverified",
and nobody is added to a watchlist by it — that still needs a case number and a second person's
approval. Queues, shop counters and bus stops put strangers side by side for minutes: treat it as
a lead. Measure it on your own clips before relying on it, as with the fight heuristic.

## 6. Demo data

`make tour` (`scripts/seed_feature_tour.py`) writes a small morning through the real dispatch
code: 10 cameras, a watchlisted person across 4 cameras (one incident), an associate who met him
for 5 minutes and left by another exit, an armed person, a watchlisted car on 3 road cameras plus a
"possible" read, every other alert type, 40 plate reads. Outside channels are forced off; every
row is `tour_*`; `make tour-reset` removes it. `tests/integration/test_feature_tour.py` keeps it working.

## 7. Next, by priority

1. **Train and install the weapon model** (2.1-2.4); it is the only red-alert detector that is off by default.
2. **Labelled evaluation clips** from your own cameras; every heuristic here (associates, fight,
   abandoned bag, fixtures) needs numbers before it is trusted.
3. **Plate detector + Bangla OCR** (section 4).
4. **Associate alert → the subject's incident**: today the associate opens its own incident; link it
   to the subject's (the pipeline knows the pair) so the case file shows both.
5. **Test hygiene**: `test_face_matching`, `test_vehicle_matching`, `test_tracking_handoff` set
   `ALERT_DEDUPE_SECONDS=0` for the whole process; move them to `monkeypatch`.
6. **Pydantic `class Config`** (13 deprecation warnings): move to `ConfigDict` before Pydantic 3.
7. Road-snapped paths and path replay on the map (3.2).
