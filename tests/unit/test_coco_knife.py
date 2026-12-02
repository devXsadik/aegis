"""weapon.coco_knife: knives from the person model's own pass join the weapon model's hits."""
import numpy as np

from core.detectors import detector as det_mod
from core.detectors.detector import HumanDetector
from core.pipeline.base import FrameContext
from core.pipeline.stages.detection import DetectionStage


def _ctx():
    return FrameContext(frame=np.zeros((480, 640, 3), np.uint8))


def _human(boxes, conf=0.5):
    """A HumanDetector whose model returns `boxes` ([x1, y1, x2, y2, score, cls]), recording the floor asked for."""
    h = HumanDetector.__new__(HumanDetector)
    h.conf_threshold, h.imgsz, h.device = conf, None, "cpu"
    import threading
    h._lock = threading.Lock()
    h.asked = {}

    def model(frame, conf, classes, **kw):
        h.asked = {"conf": conf, "classes": classes}
        return [b for b in boxes if b[4] >= conf and b[5] in classes]
    h.model = model
    return h


def test_knives_have_their_own_floor_and_people_keep_theirs(monkeypatch):
    monkeypatch.setattr(det_mod, "read_boxes", lambda results: results)
    h = _human([[10, 10, 100, 300, 0.45, 0],     # a person below the person threshold: dropped
                [200, 50, 300, 400, 0.8, 0],     # a person
                [250, 150, 270, 210, 0.42, 43],  # a knife above its own floor
                [400, 10, 420, 30, 0.2, 43]])    # a weak knife: dropped
    people, cars, bags, knives = h.detect_all(np.zeros((480, 640, 3), np.uint8), vehicles=False, knife_conf=0.4)
    assert h.asked["conf"] == 0.4 and 43 in h.asked["classes"]
    assert [p[1] for p in people] == [0.8]
    assert [(k["class_name"], k["score"], k["source"]) for k in knives] == [("knife", 0.42, "coco")]
    # without knife_conf nothing changes: person threshold, no knife class
    people, _, _, knives = h.detect_all(np.zeros((480, 640, 3), np.uint8), vehicles=False)
    assert h.asked["conf"] == 0.5 and 43 not in h.asked["classes"] and knives == []


class _People:
    def detect_all(self, frame, vehicles, bags, knife_conf):
        knife = {"bbox": (250, 150, 270, 210), "score": 0.7, "class_id": 43, "class_name": "knife", "source": "coco"}
        return [([200, 50, 300, 400], 0.9, 0)], [], [], [knife]


class _Weapons:
    hand_crops = False

    def __init__(self, dets):
        self.dets = dets

    def detect(self, frame, people=None, hands=None):
        return list(self.dets)


def test_stage_adds_knives_and_merges_the_same_blade():
    same = {"bbox": (251, 151, 271, 211), "score": 0.9, "class_id": 2, "class_name": "churi"}
    other = {"bbox": (10, 10, 40, 60), "score": 0.6, "class_id": 8, "class_name": "pistol"}
    ctx = DetectionStage(_People(), weapon_detector=_Weapons([same, other]), coco_knife_conf=0.4).process(_ctx())
    assert sorted(d["class_name"] for d in ctx.weapon_detections) == ["churi", "pistol"]   # knife merged into churi
    assert ctx.weapon_present

    ctx = DetectionStage(_People(), weapon_detector=None, coco_knife_conf=0.4).process(_ctx())
    assert [d["class_name"] for d in ctx.weapon_detections] == ["knife"] and ctx.weapon_present
