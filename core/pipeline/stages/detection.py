"""
Detection Stage
===============
Runs human, vehicle, and weapon detection on each frame.
"""

import logging
from core.pipeline.base import PipelineStage, FrameContext

logger = logging.getLogger("HumanAnalysis")


class DetectionStage(PipelineStage):
    """Runs YOLO-based detection for humans, vehicles, and weapons."""

    def __init__(self, human_detector, vehicle_detector=None,
                 weapon_detector=None, fire_detector=None, enabled: bool = True,
                 vehicles_from_people: bool = False, bags: bool = False,
                 coco_knife_conf: float | None = None):
        super().__init__(name="detection", enabled=enabled)
        self.human_detector = human_detector
        self.vehicle_detector = vehicle_detector
        # vehicle_detection: fast — the person model reports vehicles in the same pass.
        self.vehicles_from_people = vehicles_from_people
        self.bags = bags                    # scene_events.abandoned_object: bags in the same pass
        self.weapon_detector = weapon_detector
        self.fire_detector = fire_detector
        # Set by the factory to the behavior stage: its last pose pass gives the wrists for the
        # weapon model's hand crops (one frame old, close enough at the pipeline's frame rate).
        self.pose_source = None
        # weapon.coco_knife: knives from the person model's own pass, added to the weapon model's hits
        self.coco_knife_conf = coco_knife_conf

    def process(self, ctx: FrameContext) -> FrameContext:
        knives = []
        # Human detection (always enabled), vehicles too in fast mode
        if self.coco_knife_conf is not None and hasattr(self.human_detector, "detect_all"):
            people, cars, bags, knives = self.human_detector.detect_all(
                ctx.frame, vehicles=self.vehicles_from_people, bags=self.bags, knife_conf=self.coco_knife_conf)
            ctx.human_detections = people
            if self.vehicles_from_people:
                ctx.vehicle_detections = cars
            if self.bags:
                ctx.bag_detections = bags
        elif self.bags and hasattr(self.human_detector, "detect_scene"):
            people, cars, ctx.bag_detections = self.human_detector.detect_scene(
                ctx.frame, vehicles=self.vehicles_from_people, bags=True)
            ctx.human_detections = people
            if self.vehicles_from_people:
                ctx.vehicle_detections = cars
        elif self.vehicles_from_people:
            ctx.human_detections, ctx.vehicle_detections = self.human_detector.detect_with_vehicles(ctx.frame)
        else:
            ctx.human_detections = self.human_detector.detect(ctx.frame)

        # Vehicle detection (accurate mode: its own model)
        if self.vehicle_detector is not None:
            try:
                ctx.vehicle_detections = self.vehicle_detector.detect(ctx.frame)
            except Exception as e:
                logger.warning(f"Vehicle detection error: {e}")

        # Weapon detection
        if self.weapon_detector is not None:
            try:
                hands = None
                if getattr(self.weapon_detector, "hand_crops", False) and self.pose_source is not None:
                    from core.detectors.weapon_detector import wrists_from_poses
                    hands = wrists_from_poses(getattr(self.pose_source, "_last_poses", None))
                ctx.weapon_detections = self.weapon_detector.detect(ctx.frame, people=ctx.human_detections, hands=hands)
            except Exception as e:
                logger.warning(f"Weapon detection error: {e}")
        if knives:
            from core.detectors.weapon_detector import merge
            # One blade seen by both models is one hit (the more confident box wins).
            ctx.weapon_detections = merge(list(ctx.weapon_detections or []) + knives)
        ctx.weapon_present = len(ctx.weapon_detections or []) > 0

        if self.fire_detector is not None:
            try:
                ctx.fire_detections = self.fire_detector.detect(ctx.frame)
            except Exception as e:
                logger.warning(f"Fire/smoke detection error: {e}")

        return ctx
