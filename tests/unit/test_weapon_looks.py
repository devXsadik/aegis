"""WeaponDetector looks added on top of person crops (tests/unit/test_weapon_detector.py): pose-guided
hand crops, tiles for 1080p+, a crowd looked at in turns — every box mapped back to the frame."""

import numpy as np

from core.detectors.weapon_detector import (
    WeaponDetector, hand_region, tile_regions, wrists_from_poses,
)


class _Arr:
    def __init__(self, a):
        self._a = np.asarray(a, np.float32)

    def cpu(self):
        return self

    def numpy(self):
        return self._a


class _Boxes:
    def __init__(self, rows):
        rows = np.asarray(rows, np.float32).reshape(-1, 6)
        self.xyxy, self.conf, self.cls = _Arr(rows[:, :4]), _Arr(rows[:, 4]), _Arr(rows[:, 5])

    def __len__(self):
        return len(self.conf.numpy())


class FakeYOLO:
    """Finds a 'knife' wherever the frame has bright pixels: boxes are where the knife is in each
    image it is given, so the test checks the mapping back from crops."""

    names = {0: "churi", 8: "pistol"}

    def __init__(self):
        self.calls = []

    def __call__(self, images, **kw):
        self.calls.append([im.shape[:2] for im in images])
        out = []
        for im in images:
            ys, xs = np.where(im[..., 0] > 200)
            rows = [] if len(xs) == 0 else [[xs.min(), ys.min(), xs.max() + 1, ys.max() + 1, 0.8, 0]]
            out.append(type("R", (), {"boxes": _Boxes(rows)})())
        return out


def frame_with_knife(h=720, w=1280, box=(600, 400, 612, 430)):
    f = np.zeros((h, w, 3), np.uint8)
    f[box[1]:box[3], box[0]:box[2]] = 255
    return f


def det(**kw):
    return WeaponDetector("unused.pt", model=FakeYOLO(), **kw)


def test_person_crop_finds_it_and_maps_back_to_the_frame():
    d = det(mode="person_crop", crop_size=640)
    person = ((560, 300, 660, 560), 0.9, 0)
    (w,) = d.detect(frame_with_knife(), people=[person])
    x1, y1, x2, y2 = w["bbox"]
    assert abs(x1 - 600) <= 2 and abs(y1 - 400) <= 2 and abs(x2 - 612) <= 2 and abs(y2 - 430) <= 2
    assert w["class_name"] == "churi"
    assert d.model.calls[0][0][0] > 260                     # the crop was enlarged (260 px person → ~640)


def test_both_merges_the_same_knife_seen_twice():
    d = det(mode="both")
    dets = d.detect(frame_with_knife(), people=[((560, 300, 660, 560), 0.9, 0)])
    assert len(dets) == 1 and len(d.model.calls[0]) == 2   # whole frame + one crop, one batched call


def test_hand_crops_around_wrists():
    d = det(mode="full", hand_crops=True, hand_crop_size=320)
    poses = {7: {"bbox": (560, 300, 660, 560), "kpts": {"right_wrist": (606, 415, 0.9), "left_wrist": (580, 450, 0.1)}}}
    hands = wrists_from_poses(poses)
    assert hands == [((606.0, 415.0), 260.0)]                # the low-confidence wrist is skipped
    dets = d.detect(frame_with_knife(), people=[], hands=hands)
    assert len(dets) == 1 and abs(dets[0]["bbox"][0] - 600) <= 2
    shapes = d.model.calls[0]
    assert len(shapes) == 2 and max(shapes[1]) == 320       # whole frame + one enlarged hand crop
    r = hand_region((606, 415), 260, (720, 1280))
    assert r[2] - r[0] == r[3] - r[1] == 156                 # 0.6 x person height, square


def test_tiles_cover_the_frame_with_overlap():
    tiles = tile_regions((1080, 1920), 2, 0.2)
    assert len(tiles) == 4
    assert tiles[0][:2] == (0, 0) and tiles[-1][2:] == (1920, 1080)
    assert tiles[1][0] < tiles[0][2]                          # neighbours overlap
    d = det(mode="full", tiles=2)
    dets = d.detect(frame_with_knife(1080, 1920, (1000, 600, 1012, 630)))
    assert len(d.model.calls[0]) == 5 and len(dets) == 1   # frame + 4 tiles, one knife after merging
    small = det(mode="full", tiles=2)
    small.detect(frame_with_knife())
    assert len(small.model.calls[0]) == 1                    # 720p: tiles add nothing, not used


def test_a_crowd_is_looked_at_in_turns():
    d = det(mode="person_crop", max_crops=2)
    people = [((100 * i, 100, 100 * i + 60, 300 + i), 0.9 - i * 0.01, 0) for i in range(5)]
    seen = set()
    for _ in range(3):
        seen |= {p[0] for p in d._pick(people)}
    assert len(seen) == 5                                    # everyone within three frames
    assert len(d._pick(people[:2])) == 2 and d._pick(people[:2]) == d._pick(people[:2])


def test_tta_passes_augment_to_the_model():
    calls = []

    class M:
        names = {0: "churi"}

        def __call__(self, imgs, **kw):
            calls.append(kw)
            return []

    import numpy as np
    from core.detectors.weapon_detector import WeaponDetector
    frame = np.zeros((360, 640, 3), np.uint8)
    WeaponDetector("x", mode="full", tta=True, model=M()).detect(frame)
    WeaponDetector("x", mode="full", model=M()).detect(frame)
    assert calls[0].get("augment") is True and "augment" not in calls[1]
