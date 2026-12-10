"""Face *detection* on person crops: old crop vs enlarged crop vs pose head crop, on real video.

For every sampled frame (shrunk by each --scales factor to imitate people further from the camera)
YOLO-pose finds the people; each person is searched three ways with the deployed YuNet:

  old       top 45 % of a tall person box, YuNet at the crop's own size (before 2026-12-10)
  enlarged  same crop, enlarged so its short side is FACE_YUNET_MIN_SIDE (utils/face_detect.py)
  pose      square around the pose's head points (core/pipeline/stages/recognition.head_region),
            enlarged; people seen from behind are skipped

A person counts as *found* when YuNet returns a face, *usable* when that face also passes the
recognizer's size/sharpness gate (min_face_px 40, Laplacian 20, in real pixels).
No labels: every person in view is counted, including people facing away, so the absolute rates
are a floor; compare the rows with each other.

    python scripts/eval_face_detect.py data/recordings/laptop/continuous/*/*.mp4 --every 1
"""

import argparse
import sys
import time
from pathlib import Path

import cv2

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.pipeline.stages.recognition import head_region  # noqa: E402
from utils import face_detect  # noqa: E402

MIN_FACE_PX, MIN_SHARP = int(__import__("os").getenv("EVAL_MIN_FACE_PX", "40")), 20.0


def frames(paths, every_s, limit):
    n = 0
    for p in paths:
        cap = cv2.VideoCapture(str(p))
        fps = cap.get(cv2.CAP_PROP_FPS) or 15
        step, i = max(1, int(round(fps * every_s))), 0
        while n < limit:
            ok, frame = cap.read()
            if not ok:
                break
            if i % step == 0:
                n += 1
                yield frame
            i += 1
        cap.release()


def search(rgb_crop, min_side):
    face_detect.YUNET_MIN_SIDE = min_side
    t = time.perf_counter()
    boxes = face_detect.yunet_boxes(rgb_crop) or []
    ms = (time.perf_counter() - t) * 1000
    usable = [b for b in boxes if face_detect.quality_ok(rgb_crop, b, MIN_FACE_PX, MIN_SHARP)]
    return bool(boxes), bool(usable), ms


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("videos", nargs="+")
    ap.add_argument("--every", type=float, default=1.0, help="seconds between sampled frames")
    ap.add_argument("--limit", type=int, default=400, help="frames in all")
    ap.add_argument("--scales", default="1,0.5,0.33")
    ap.add_argument("--min-side", type=int, default=160)
    ap.add_argument("--pose-model", default="models/yolov8n-pose.pt")
    args = ap.parse_args()

    from ultralytics import YOLO
    pose_model = YOLO(args.pose_model)
    names = ["nose", "left_eye", "right_eye", "left_ear", "right_ear", "left_shoulder", "right_shoulder"]
    scales = [float(s) for s in args.scales.split(",")]
    stats = {(s, m): {"people": 0, "found": 0, "usable": 0, "ms": 0.0, "calls": 0}
             for s in scales for m in ("old", "enlarged", "pose")}

    for frame in frames(args.videos, args.every, args.limit):
        for s in scales:
            img = frame if s == 1 else cv2.resize(frame, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
            fh, fw = img.shape[:2]
            rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
            r = pose_model(img, conf=0.4, verbose=False)[0]
            if r.boxes is None or r.keypoints is None:
                continue
            for box, kp in zip(r.boxes.xyxy.cpu().numpy(), r.keypoints.data.cpu().numpy()):
                x1, y1, x2, y2 = (int(v) for v in box)
                x1, y1, x2, y2 = max(0, x1), max(0, y1), min(fw, x2), min(fh, y2)
                crop = rgb[y1:y2, x1:x2]
                if crop.size == 0:
                    continue
                if y2 < fh - 2 and crop.shape[0] > 2 * crop.shape[1]:
                    crop = crop[: max(1, int(crop.shape[0] * 0.45))]
                pose = {"kpts": {n: (float(x), float(y), float(c))
                                 for n, (x, y, c) in zip(names, kp[:7]) if c >= 0.3}}
                head = head_region(pose, (x1, y1, x2, y2), img.shape)
                for mode, region, side in (("old", crop, 0), ("enlarged", crop, args.min_side),
                                           ("pose", head, args.min_side)):
                    st = stats[(s, mode)]
                    st["people"] += 1
                    if mode == "pose":
                        if head == "away":
                            continue
                        region = crop if head is None else rgb[head[1]:head[3], head[0]:head[2]]
                    found, usable, ms = search(region, side)
                    st["found"] += found
                    st["usable"] += usable
                    st["ms"] += ms
                    st["calls"] += 1

    print(f"{'scale':>5} {'mode':>9} {'people':>6} {'found':>7} {'usable':>7} {'calls':>6} {'ms/call':>7}")
    for (s, m), st in stats.items():
        p = max(1, st["people"])
        print(f"{s:>5} {m:>9} {st['people']:>6} {st['found'] / p:>7.1%} {st['usable'] / p:>7.1%} "
              f"{st['calls']:>6} {st['ms'] / max(1, st['calls']):>7.1f}")


if __name__ == "__main__":
    main()
