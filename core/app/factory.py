"""Pipeline factory — builds SurveillancePipeline from config."""

import os
import threading

from core import (
    HumanDetector, WeaponDetector, HumanTracker, PoseAnalyzer, FireSmokeDetector,
    FaceRecognizerDB, VehicleDetector, VehicleTracker,
    LicensePlateRecognizer, LicensePlateDatabase, AnomalyDetector,
)
from core.pipeline import SurveillancePipeline
from core.pipeline.stages import (
    DetectionStage, TrackingStage, RecognitionStage,
    BehaviorStage, AnalyticsStage, OutputStage,
)
from utils.system import logger
from utils.live_names import live_criminal_names
from core.analysis.behavior import configure_behavior
from core.analysis.association import AssociateMonitor
from core.analysis.weapon_confirm import weapon_guards
from utils.config import model_path, model_setting, vehicle_mode


def play_alarm():
    """Plays an alarm sound on MacOS."""
    def _play():
        os.system("afplay /System/Library/Sounds/Ping.aiff")
    threading.Thread(target=_play, daemon=True).start()


# One instance of each heavy model is shared by every camera (detectors lock internally).
_SHARED: dict = {}
_SHARED_LOCK = threading.Lock()


def _shared(key, factory):
    with _SHARED_LOCK:
        if key not in _SHARED:
            _SHARED[key] = factory()
        return _SHARED[key]


def _face_matcher(cfg, face_tolerance, watchlist_store):
    """`face_matcher: dlib` (the 2-vote dlib matcher in worker processes) or `embedder` (the
    SFace / ArcFace / AdaFace model chosen by FACE_EMBEDDER, core/recognition/embed_matcher.py,
    optionally pooling each track's best faces: `face_track_aggregate`). One per process, shared
    by every camera thread."""
    kind = str(cfg.get("face_matcher", "dlib")).lower()
    if kind == "embedder":
        from core.recognition import embedder
        from core.recognition.embed_matcher import EmbedMatcher
        emb = embedder.get()
        if emb.available():
            aggregate = bool(cfg.get("face_track_aggregate", False))
            threshold = float(cfg.get("face_embed_threshold", 0.5))
            logger.info(f"Face matcher: {emb.name} (cosine >= {threshold}"
                        + (", track aggregation" if aggregate else "") + ")")
            return _shared(("face-embed", emb.name, threshold, aggregate), lambda: EmbedMatcher(
                emb, watchlist_store.load_face_embeddings, threshold=threshold,
                min_margin=float(cfg.get("face_embed_margin", 0.05)), aggregate=aggregate))
        logger.warning(f"Face matcher: {emb.name} model not installed, using dlib")
    return _shared(
        ("face", face_tolerance),
        lambda: FaceRecognizerDB(tolerance=face_tolerance, cache_ttl=30.0,
                                 loader=watchlist_store.load_face_encodings,
                                 out_of_process=os.getenv("FACE_OUT_OF_PROCESS", "true").lower() == "true"),
    )


def build_pipeline(cfg, base_dir, camera_location=None, zones=None, lines=None):
    """Build the surveillance pipeline from config + models.yaml.

    This is the composition root: the only place `core` is wired to backend storage.
    """
    from backend.services import watchlist_store
    from core.detectors.device import configure_inference_threads, resolve_device
    device = resolve_device(cfg.get("device", "auto"))
    threads = configure_inference_threads(device)
    # Smaller YOLO input on CPU: ~2x faster, still reliable for people at webcam distances.
    imgsz = int(cfg.get("inference_size", 480 if device == "cpu" else 640))
    model_dir = os.path.join(base_dir, cfg.get("model_dir", "models"))
    conf_threshold = cfg.get("confidence_threshold", 0.5)
    weapon_conf = cfg.get("weapon_conf_threshold", 0.4)
    face_tolerance = cfg.get(
        "face_tolerance",
        model_setting(base_dir, "face_recognizer", "tolerance", 0.45),
    )
    loc = camera_location or cfg.get("camera_location", "Camera_1")
    configure_behavior(cfg.get("behavior"))
    criminal_names = live_criminal_names(set(cfg.get("criminal_names", [])), watchlist_store.load_criminal_ids)

    human_model_path = model_path(
        base_dir, model_dir, "human_detector",
        cfg.get("human_model", "yolov8s.pt"),
    )
    weapon_model_path = model_path(
        base_dir, model_dir, "weapon_detector",
        cfg.get("weapon_model", "weapon_yolo.pt"),
    )
    vehicle_model_path = model_path(
        base_dir, model_dir, "vehicle_detector", "yolov8l.pt",
    )

    # if not os.path.exists(human_model_path):
    #     raise FileNotFoundError(f"Human model not found: {human_model_path}")

    human_detector = _shared(
        ("human", human_model_path),
        lambda: HumanDetector(human_model_path, conf_threshold, device, imgsz=imgsz),
    )
    logger.info(f"Inference device: {device} (cpu threads: {threads or 'n/a'}, imgsz: {imgsz})")

    weapon_detector = None
    weapon_opts = cfg.get("weapon") or {}
    if os.path.exists(weapon_model_path):
        try:
            weapon_detector = _shared(
                ("weapon", weapon_model_path),
                lambda: WeaponDetector(
                    weapon_model_path, weapon_conf, device,
                    mode=str(weapon_opts.get("mode", "both")),
                    crop_size=int(weapon_opts.get("crop_size", 640)),
                    max_crops=int(weapon_opts.get("max_crops", 4)),
                    min_person_px=int(weapon_opts.get("min_person_px", 40)),
                    hand_crops=bool(weapon_opts.get("hand_crops", False)),
                    hand_crop_size=int(weapon_opts.get("hand_crop_size", 320)),
                    max_hand_crops=int(weapon_opts.get("max_hand_crops", 4)),
                    tiles=int(weapon_opts.get("tiles", 0)),
                    tta=bool(weapon_opts.get("tta", False)),
                    score_temperature=float(weapon_opts.get("score_temperature", 1.0)),
                ),
            )
            logger.info(f"Weapon detector: ENABLED ({weapon_detector.mode})")
        except Exception as e:
            logger.warning(f"Weapon detector DISABLED: {e}")
    else:
        logger.warning(f"Weapon detector DISABLED: model not found at {weapon_model_path}")

    vehicle_detector = None
    mode = vehicle_mode(cfg)
    if mode == "off":
        logger.info("Vehicle detector: OFF (vehicle_detection: off)")
    elif mode == "fast":
        logger.info("Vehicle detector: FAST (person model, same pass)")
    elif os.path.exists(vehicle_model_path):
        # accurate: YOLOv8l, ~2x the person model's time, on every frame of every camera
        try:
            vehicle_detector = _shared(
                ("vehicle", vehicle_model_path),
                lambda: VehicleDetector(vehicle_model_path, conf_threshold, device),
            )
            logger.info("Vehicle detector: ENABLED")
        except Exception as e:
            logger.warning(f"Vehicle detector DISABLED: {e}")
    else:
        logger.warning(f"Vehicle detector DISABLED: model not found at {vehicle_model_path}")

    appearance = cfg.get("tracking", {}).get("appearance", "histogram")
    algorithm = cfg.get("tracking", {}).get("algorithm", "deepsort")
    human_tracker = HumanTracker(appearance, algorithm)
    vehicle_tracker = VehicleTracker(appearance, algorithm)
    logger.info(f"Tracker: {algorithm}" + ("" if algorithm == "bytetrack" else f" ({appearance})"))
    face_recognizer = _face_matcher(cfg, face_tolerance, watchlist_store)
    pose_cfg = cfg.get("pose", {})
    pose_analyzer = None
    if pose_cfg.get("enabled", True):
        pose_path = model_path(base_dir, model_dir, "pose_analyzer", "yolov8n-pose.pt")
        pose_analyzer = _shared(
            ("pose", pose_path),
            lambda: PoseAnalyzer(pose_path, device=device, auto_download=True, imgsz=imgsz),
        )
        if not pose_analyzer.enabled:
            logger.warning("Pose analysis DISABLED (model unavailable): no raised-arms / fall checks")

    # One per pipeline (camera): it keeps that camera's keypoint history.
    action_cfg = cfg.get("action", {})
    action_recognizer = None
    if pose_analyzer is not None and pose_analyzer.enabled and action_cfg.get("enabled", True):
        from core.analysis.action import ActionRecognizer
        action_recognizer = ActionRecognizer(
            window_seconds=action_cfg.get("window_seconds", 3.0),
            every_seconds=action_cfg.get("every_seconds", 1.0),
            min_confidence=action_cfg.get("min_confidence", 0.6),
        )
        if action_recognizer.enabled:
            logger.info("Action recognition (ST-GCN, NTU-60): ENABLED")
        else:
            logger.warning("Action recognition DISABLED: run scripts/export_action_model.py")
            action_recognizer = None

    from core.analysis.fight import FightDetector
    fight_detector = FightDetector.from_config(cfg.get("fight"), base_dir) if pose_analyzer is not None else None
    if fight_detector:
        logger.info(f"Fight detection: ENABLED ({type(fight_detector).__name__}; review required)")

    fire_detector = None
    fire_path = model_path(base_dir, model_dir, "fire_detector", "fire_smoke_yolo.pt")
    if os.path.exists(fire_path):
        try:
            fire_detector = _shared(
                ("fire", fire_path),
                lambda: FireSmokeDetector(fire_path, cfg.get("fire_conf_threshold", 0.5), device),
            )
            logger.info("Fire/smoke detector: ENABLED")
        except Exception as e:
            logger.warning(f"Fire/smoke detector DISABLED: {e}")
    else:
        logger.info(f"Fire/smoke detector off (no model at {fire_path})")
    anomaly_cfg = cfg.get("anomaly", {})
    anomaly_detector = AnomalyDetector(
        crowd_threshold=anomaly_cfg.get("crowd_threshold", 5),
        dwell_seconds=anomaly_cfg.get("dwell_seconds", 300),
        zones=zones if zones is not None else cfg.get("zones"),
        lines=lines if lines is not None else cfg.get("lines"),
    )
    # ANPR is opt-in: EasyOCR over whole vehicle crops is slow and noisy without a
    # dedicated plate detector. Enable with anpr.enabled: true in config.yaml.
    anpr_cfg = cfg.get("anpr", {})
    anpr = None
    plate_db = None
    if anpr_cfg.get("enabled", False):
        plate_path = model_path(base_dir, model_dir, "plate_detector", "plate_yolo.pt")
        plate_det = None
        if os.path.exists(plate_path):
            from core.analysis.anpr import PlateDetector
            plate_det = _shared(("plate", plate_path),
                                lambda: PlateDetector(plate_path, anpr_cfg.get("plate_conf", 0.35), device))
            logger.info(f"ANPR: plate detector {plate_path}")
        else:
            logger.warning("ANPR: no plate detector (models/plate_yolo.pt): OCR runs on whole vehicle crops")
        plate_reader = None
        if anpr_cfg.get("recognizer", "easyocr") == "platenet":
            from core.analysis.plate_reader import MODEL_PATH, PlateNetReader
            reader_path = os.path.join(base_dir, anpr_cfg["reader_model"]) if anpr_cfg.get("reader_model") else str(MODEL_PATH)
            if plate_det is None:
                logger.warning("ANPR: PlateNet needs the plate detector (tight crops): using EasyOCR")
            elif os.path.exists(reader_path):
                plate_reader = PlateNetReader(reader_path, float(anpr_cfg.get("reader_min_conf", 0.5)))
                logger.info(f"ANPR: PlateNet reader {reader_path} (EasyOCR fallback)")
            else:
                logger.warning(f"ANPR: no PlateNet model at {reader_path}: using EasyOCR")
        anpr = _shared(
            ("anpr", tuple(anpr_cfg.get("languages", ["en"])), plate_path if plate_det else None,
             plate_reader.model_path if plate_reader else None),
            lambda: LicensePlateRecognizer(
                languages=anpr_cfg.get(
                    "languages",
                    model_setting(base_dir, "anpr_ocr", "languages", ["en"]),
                ),
                gpu=anpr_cfg.get("gpu", model_setting(base_dir, "anpr_ocr", "gpu", False)),
                plate_detector=plate_det,
                plate_reader=plate_reader,
            ),
        )
        plate_db = LicensePlateDatabase(loader=watchlist_store.load_watchlisted_plates)
    else:
        logger.warning("ANPR disabled (anpr.enabled: false)")

    pipeline = SurveillancePipeline()
    scene_cfg = cfg.get("scene_events", {}) or {}
    ww_cfg, ab_cfg, cs_cfg = (scene_cfg.get(k, {}) or {} for k in ("wrong_way", "abandoned_object", "crowd_surge"))
    from core.analysis.scene_events import AbandonedObjectDetector, CrowdSurgeDetector, WrongWayDetector
    wrong_way = WrongWayDetector(ww_cfg.get("max_angle", 120), ww_cfg.get("min_travel", 0.06)) \
        if ww_cfg.get("enabled", True) and mode != "off" else None          # needs a one_way zone to do anything
    abandoned = AbandonedObjectDetector(ab_cfg.get("still_seconds", 60), ab_cfg.get("alone_seconds", 30),
                                        ab_cfg.get("owner_radius", 0.12)) if ab_cfg.get("enabled", False) else None
    crowd_surge = CrowdSurgeDetector(cs_cfg.get("window_seconds", 60), cs_cfg.get("min_people", 10),
                                     cs_cfg.get("factor", 2.0)) if cs_cfg.get("enabled", False) else None
    detection_stage = DetectionStage(
        human_detector=human_detector,
        vehicle_detector=vehicle_detector,
        weapon_detector=weapon_detector,
        fire_detector=fire_detector,
        vehicles_from_people=mode == "fast",
        bags=abandoned is not None,
        coco_knife_conf=(float((cfg.get("weapon") or {}).get("coco_knife_conf", 0.4))
                         if (cfg.get("weapon") or {}).get("coco_knife", True) else None),
    )
    if detection_stage.coco_knife_conf is not None:
        logger.info(f"Weapon source: COCO knife from the person model (conf >= {detection_stage.coco_knife_conf})")
    pipeline.add_stage(detection_stage)
    pipeline.add_stage(TrackingStage(
        human_tracker=human_tracker,
        vehicle_tracker=vehicle_tracker,
        person_confirm_conf=float(cfg.get("person_confirm_conf", 0.6)),
    ))
    recognition_stage = RecognitionStage(
        face_recognizer=face_recognizer,
        criminal_names=criminal_names,
        rerecognize_every=cfg.get("rerecognize_every", 30),
        use_pose_head=bool(cfg.get("face_pose_head", True)),
    )
    pipeline.add_stage(recognition_stage)
    behavior_stage = BehaviorStage(
        pose_analyzer=pose_analyzer,
        anomaly_detector=anomaly_detector,
        anpr=anpr,
        plate_db=plate_db,
        action_recognizer=action_recognizer,
        fight_detector=fight_detector,
        wrong_way=wrong_way,
        abandoned=abandoned,
        crowd_surge=crowd_surge,
        pose_every_n=pose_cfg.get("every_n_frames", 2),
        anpr_every_n=anpr_cfg.get("every_n_frames", 3),
        anpr_min_vehicle_px=int(anpr_cfg.get("min_vehicle_px", 80)),
        anpr_max_reads=int(anpr_cfg.get("max_reads_per_frame", 2)),
    )
    pipeline.add_stage(behavior_stage)
    detection_stage.pose_source = behavior_stage       # wrists for the weapon model's hand crops
    recognition_stage.pose_source = behavior_stage     # head crops for the face search
    pipeline.add_stage(AnalyticsStage())
    weapon_cfg = cfg.get("weapon") or {}
    pipeline.add_stage(OutputStage(
        camera_location=loc,
        evidence_throttle_seconds=cfg.get("evidence_throttle_seconds", 10.0),
        alarm_interval_seconds=cfg.get("alarm_interval_seconds", 5.0),
        alarm_callback=play_alarm,
        **dict(zip(("weapon_screen", "weapon_confirmer", "static_filter"), weapon_guards(weapon_cfg))),
        associates=AssociateMonitor.from_config(cfg.get("association")),
        ptz_follow=bool((cfg.get("ptz_follow") or {}).get("enabled", True)),
    ))

    return pipeline, criminal_names, loc
