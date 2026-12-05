from core.detectors.device import lock_for, read_boxes

import numpy as np
from ultralytics import YOLO

# COCO ids the person model also knows. Asking for them in the same pass costs next to nothing,
# against a second model (YOLOv8l: about twice the person model's time) for vehicles alone.
VEHICLE_CLASSES = {2: "car", 3: "motorcycle", 5: "bus", 7: "truck"}
BAG_CLASSES = {24: "backpack", 26: "handbag", 28: "suitcase"}       # unattended-bag alerts
# A second weapon source next to the custom weapon model (config weapon.coco_knife): COCO's knife
# class was learnt from many real scenes with knives in hands, independent of our small dataset.
# It finds blades only (no firearms) and the same screening / confirmation applies.
KNIFE_CLASSES = {43: "knife"}


class HumanDetector:
    def __init__(self, model_path: str, conf_threshold: float = 0.5, device: str = "cpu",
                 imgsz: int | None = None):
        self.model = YOLO(model_path)
        self.imgsz = imgsz
        self.conf_threshold = conf_threshold
        self.device = device
        self._lock = lock_for(device)   # one model instance is shared by all cameras

    def detect(self, frame: np.ndarray):
        return self.detect_with_vehicles(frame, vehicles=False)[0]

    def detect_with_vehicles(self, frame: np.ndarray, vehicles: bool = True):
        """One pass: (people as [([x1, y1, x2, y2], conf, 0)], vehicles as VehicleDetector returns them)."""
        people, cars, _ = self.detect_scene(frame, vehicles=vehicles, bags=False)
        return people, cars

    def detect_scene(self, frame: np.ndarray, vehicles: bool = True, bags: bool = False):
        """One pass: people, vehicles and (optionally) bags, all from the person model."""
        people, cars, found_bags, _ = self.detect_all(frame, vehicles=vehicles, bags=bags)
        return people, cars, found_bags

    def detect_all(self, frame: np.ndarray, vehicles: bool = True, bags: bool = False,
                   knife_conf: float | None = None):
        """One pass: people, vehicles, bags and (with knife_conf) COCO knives in weapon-detection form.
        Knives get their own floor; everything else keeps conf_threshold, so people are unchanged."""
        classes = [0, *(VEHICLE_CLASSES if vehicles else ()), *(BAG_CLASSES if bags else ()),
                   *(KNIFE_CLASSES if knife_conf is not None else ())]
        floor = min(self.conf_threshold, knife_conf) if knife_conf is not None else self.conf_threshold
        with self._lock:
            results = self.model(frame, conf=floor, classes=classes, verbose=False, device=self.device,
                                 **({"imgsz": self.imgsz} if self.imgsz else {}))
            boxes = read_boxes(results)                  # tensor reads are GPU work: keep them in the lock
        knives = [{"bbox": (x1, y1, x2, y2), "score": conf, "class_id": cls, "class_name": KNIFE_CLASSES[cls],
                   "source": "coco"}
                  for x1, y1, x2, y2, conf, cls in boxes if cls in KNIFE_CLASSES and conf >= (knife_conf or 1.0)]
        boxes = [b for b in boxes if b[5] not in KNIFE_CLASSES and b[4] >= self.conf_threshold]
        people = [([x1, y1, x2, y2], conf, 0) for x1, y1, x2, y2, conf, cls in boxes if cls == 0]
        cars = [{"bbox": (x1, y1, x2, y2), "score": conf, "class_id": cls, "class_name": VEHICLE_CLASSES[cls]}
                for x1, y1, x2, y2, conf, cls in boxes if cls in VEHICLE_CLASSES]
        found_bags = [{"bbox": (x1, y1, x2, y2), "score": conf, "class_id": cls, "class_name": BAG_CLASSES[cls]}
                      for x1, y1, x2, y2, conf, cls in boxes if cls in BAG_CLASSES]
        return people, cars, found_bags, knives
