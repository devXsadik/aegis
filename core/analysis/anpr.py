import re
import time
from collections import Counter, defaultdict, deque
from typing import Callable, Optional, Set

_BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
_NOT_PLATE = re.compile(r"[^A-Z0-9ঀ-৿]")
MIN_PLATE_LEN, MAX_PLATE_LEN = 4, 12
MAX_BD_PLATE_LEN = 32          # "চট্টগ্রামমেট্রোখ112233" is 22 characters once normalised


def normalize_plate(text: str) -> str:
    """Canonical plate text: upper-case Latin, Bengali letters kept, Bengali digits → ASCII,
    everything else (spaces, dashes, OCR noise) dropped. Used for both OCR reads and the
    watchlist, so "ঢাকা মেট্রো-গ ১২-৩৪৫৬" and "ঢাকামেট্রোগ123456" compare equal."""
    return _NOT_PLATE.sub("", (text or "").upper().translate(_BN_DIGITS))


def plausible_plate(plate: str) -> bool:
    """Cheap filter for OCR hits that are not plates (bumper stickers, shop signs).

    A whole Bangladeshi plate (city, metro, class, 6 digits) is longer than the 12 characters
    allowed for other text: it passes when it parses as one (a city or class letter in front of a
    2+4 digit number). Before, every complete Bangla plate was dropped here."""
    if not plate or not any(c.isdigit() for c in plate):
        return False
    if MIN_PLATE_LEN <= len(plate) <= MAX_PLATE_LEN:
        return True
    if len(plate) <= MAX_BD_PLATE_LEN:
        from core.analysis.bd_plate import parse
        p = parse(plate)
        return bool(p and (p.city or p.cls))
    return False


class PlateDetector:
    """YOLO plate detector (one class: plate), run on a vehicle crop. Weights from training/
    (models/plate_yolo.pt); without them the recogniser falls back to OCR over the whole crop."""

    def __init__(self, model_path: str, conf: float = 0.35, device: str = "cpu"):
        from ultralytics import YOLO

        from core.detectors.device import lock_for, read_boxes
        self._read_boxes = read_boxes
        self.model = YOLO(model_path)
        self.conf = conf
        self.device = device
        self._lock = lock_for(device)

    def detect(self, roi) -> list:
        with self._lock:
            res = self.model(roi, conf=self.conf, verbose=False, device=self.device)
            boxes = self._read_boxes(res)
        return [((int(x1), int(y1), int(x2), int(y2)), float(c)) for x1, y1, x2, y2, c, _ in boxes]


def prepare_plate(crop):
    """Plate crop → OCR input: at least 64 px tall, grey, contrast-equalised (night, glare)."""
    import cv2
    h = crop.shape[0]
    if h and h < 64:
        f = 64 / h
        crop = cv2.resize(crop, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC)
    grey = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop
    return cv2.createCLAHE(clipLimit=2.0, tileGridSize=(4, 4)).apply(grey)


def binarize_plate(crop):
    """Second look for a plate the first one could not read (glare, dirt, night IR): grey,
    upscaled, sharpened, then black-and-white by Otsu's threshold."""
    import cv2
    grey = prepare_plate(crop)
    blur = cv2.GaussianBlur(grey, (0, 0), 1.2)
    sharp = cv2.addWeighted(grey, 1.6, blur, -0.6, 0)
    _, bw = cv2.threshold(sharp, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return bw


def _box_of(points):
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def two_line_candidates(reads, min_conf: float = 0.2) -> list:
    """OCR over a whole vehicle returns a Bangladeshi plate as two fragments ("ঢাকা মেট্রো-গ" over
    "১২-৩৪৫৬"). Each fragment holding the number (4+ digits) is joined with the fragments just
    above it that overlap it horizontally → [(text, conf, (x1, y1, x2, y2))]."""
    frags = [(_box_of(b), t, float(c)) for b, t, c in reads if float(c) >= min_conf]
    out = []
    for box, text, conf in frags:
        if sum(ch.isdigit() for ch in normalize_plate(text)) < 4:
            continue
        h = max(1.0, box[3] - box[1])
        above = [(b, t, c) for b, t, c in frags
                 if b is not box and b[3] <= box[1] + 0.5 * h and box[1] - b[3] <= 1.6 * h
                 and min(b[2], box[2]) - max(b[0], box[0]) > 0]
        if not above:
            continue
        parts = above + [(box, text, conf)]
        joined, jconf = join_lines([([(b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3])], t, c)
                                    for b, t, c in parts])
        union = (min(b[0] for b, _, _ in parts), min(b[1] for b, _, _ in parts),
                 max(b[2] for b, _, _ in parts), max(b[3] for b, _, _ in parts))
        out.append((joined, jconf, tuple(int(v) for v in union)))
    return out


def join_lines(reads) -> tuple:
    """Bangladeshi plates have two lines (city-class over the number): order the OCR fragments
    top-to-bottom, left-to-right and join them. reads: [(bbox_points, text, conf)]."""
    if not reads:
        return "", 0.0
    boxes = []
    for r in reads:
        ys = [p[1] for p in r[0]]
        xs = [p[0] for p in r[0]]
        boxes.append(((min(ys) + max(ys)) / 2, max(1.0, max(ys) - min(ys)), min(xs), r))
    boxes.sort(key=lambda b: b[0])
    lines, last = [], None
    for cy, hgt, x, r in boxes:           # a new line starts half a text-height below the last
        if last is None or cy - last > 0.5 * hgt:
            lines.append([])
            last = cy
        lines[-1].append((x, r))
    ordered = [r for line in lines for _, r in sorted(line, key=lambda t: t[0])]
    text = "".join(normalize_plate(t) for _, t, _ in ordered)
    conf = min(float(c) for _, _, c in ordered)
    return text, conf


class LicensePlateRecognizer:
    def __init__(self, languages: list = None, gpu: bool = False, plate_detector: "PlateDetector" = None,
                 plate_reader=None):
        self.languages = languages or ["en"]
        self.gpu = gpu
        self._reader = None
        self.plate_detector = plate_detector
        # PlateNet (core/analysis/plate_reader.py): layout-aware reader for tight plate crops.
        # Tried first on detector crops; EasyOCR reads only what it is not sure of.
        self.plate_reader = plate_reader

    @property
    def reader(self):
        if self._reader is None:
            import easyocr
            self._reader = easyocr.Reader(self.languages, gpu=self.gpu)
        return self._reader

    def detect_plates(self, roi):
        if self.plate_detector is not None:
            return self._detect_with_detector(roi)
        return self._ocr_whole(roi)

    def _detect_with_detector(self, roi):
        plates = []
        h, w = roi.shape[:2]
        for (x1, y1, x2, y2), det_conf in self.plate_detector.detect(roi):
            px, py = int((x2 - x1) * 0.06), int((y2 - y1) * 0.1)
            x1, y1, x2, y2 = max(0, x1 - px), max(0, y1 - py), min(w, x2 + px), min(h, y2 + py)
            crop = roi[y1:y2, x1:x2]
            if crop.size == 0:
                continue
            text, conf = "", 0.0
            if self.plate_reader is not None:
                read, rconf = self.plate_reader.read(crop)
                if read and rconf >= self.plate_reader.min_conf:
                    plates.append({"bbox": (x1, y1, x2, y2), "plate_number": normalize_plate(read),
                                   "confidence": round(rconf * det_conf, 4), "reader": "platenet"})
                    continue
            for variant in (prepare_plate, binarize_plate):         # second look only if needed
                reads = [r for r in self.reader.readtext(variant(crop)) if r[2] >= 0.2]
                text, conf = join_lines(reads)
                if plausible_plate(text):
                    break
            if not plausible_plate(text):
                continue
            plates.append({"bbox": (x1, y1, x2, y2), "plate_number": text,
                           "confidence": round(conf * det_conf, 4)})
        return plates

    def _ocr_whole(self, roi):
        results = self.reader.readtext(roi)
        plates = []
        for text, conf, box in two_line_candidates(results):
            cleaned = normalize_plate(text)
            if conf >= 0.3 and plausible_plate(cleaned):
                plates.append({"bbox": box, "plate_number": cleaned, "confidence": float(conf)})
        for bbox, text, conf in results:
            if conf < 0.3:
                continue
            cleaned = normalize_plate(text)
            if not plausible_plate(cleaned):
                continue
            if any(cleaned in p["plate_number"] for p in plates):
                continue                     # already part of a joined two-line read
            x_coords = [int(p[0]) for p in bbox]
            y_coords = [int(p[1]) for p in bbox]
            plates.append({
                "bbox": (min(x_coords), min(y_coords), max(x_coords), max(y_coords)),
                "plate_number": cleaned,
                "confidence": float(conf),
            })
        # A complete Bangladeshi plate (city, class, 6 digits) beats a fragment of one.
        from core.analysis.bd_plate import parse
        plates.sort(key=lambda p: (bool((pp := parse(p["plate_number"])) and pp.complete), p["confidence"]), reverse=True)
        return plates


def fuse_reads(texts) -> tuple:
    """Several OCR reads of one plate, none twice the same ("DHAKA-METRO-GA-12-3456",
    "...12-3486", "...17-3456"): the plate each character agrees on most → (plate, support), where
    support is how many reads are at most one character off it. Bangladeshi plates are fused part by
    part on their canonical form; other plates character by character among same-length reads."""
    from core.analysis import bd_plate
    texts = [t for t in texts if t]
    if not texts:
        return None, 0
    parsed = [p for p in (bd_plate.parse(t) for t in texts) if p and len(p.digits) == 6]
    if len(parsed) >= max(2, len(texts) // 2):
        def vote(values):
            vals = Counter(v for v in values if v)
            return vals.most_common(1)[0][0] if vals else None
        digits = "".join(vote(p.digits[i] for p in parsed) for i in range(6))
        fused = bd_plate.Plate(city=vote(p.city for p in parsed),
                               metro=Counter(p.metro for p in parsed if p.city).most_common(1)[0][0] if any(p.city for p in parsed) else False,
                               cls=vote(p.cls for p in parsed), series=digits[:2], number=digits[2:])
        support = sum(1 for p in parsed if bd_plate.plate_distance(p, fused) <= 1.0)
        return fused.canonical, support
    norm = [normalize_plate(t) for t in texts]
    length = Counter(len(n) for n in norm).most_common(1)[0][0]
    same = [n for n in norm if len(n) == length]
    fused = "".join(Counter(n[i] for n in same).most_common(1)[0][0] for i in range(length))
    support = sum(1 for n in same if sum(a != b for a, b in zip(n, fused)) <= 1)
    return fused, support


class PlateVoter:
    """Multi-read plate voting per vehicle track: one OCR read is never trusted on its own.

    A plate is confirmed when the same text was read `min_votes` times in the last `window` reads
    of that vehicle (compared in canonical form, so Bangla and English reads of one plate agree).
    When OCR keeps slipping on one character so that no two reads are identical, the reads are
    fused character by character and the result is confirmed once `fuse_votes` reads are at most
    one character off it.
    """

    def __init__(self, window: int = 5, min_votes: int = 2, fuse_votes: int = 3):
        self.window = window
        self.min_votes = min_votes
        self.fuse_votes = fuse_votes
        self._reads = defaultdict(lambda: deque(maxlen=window))

    def add(self, key, plate: Optional[str]) -> None:
        self._reads[key].append(plate)

    def confirmed(self, key) -> Optional[str]:
        reads = [r for r in self._reads.get(key, ()) if r]
        if not reads:
            return None
        by_key = Counter(LicensePlateDatabase.key(r) for r in reads)
        best_key, n = by_key.most_common(1)[0]
        if n >= self.min_votes:
            same = [r for r in reads if LicensePlateDatabase.key(r) == best_key]
            return Counter(same).most_common(1)[0][0]
        if len(reads) >= self.fuse_votes:
            fused, support = fuse_reads(reads)
            if fused and support >= self.fuse_votes:
                return fused
        return None

    def prune(self, live_keys) -> None:
        for k in [k for k in self._reads if k not in live_keys]:
            del self._reads[k]


class LicensePlateDatabase:
    """Watchlisted plates from an injected loader, refreshed every `cache_ttl` seconds."""

    def __init__(self, loader: Optional[Callable[[], Set[str]]] = None, cache_ttl: float = 60.0):
        self.loader = loader or (lambda: set())
        self.cache_ttl = cache_ttl
        self._cached = None
        self._loaded_at = 0.0

    @staticmethod
    def key(plate: str) -> str:
        """Compare by the canonical BD form when the text parses (Bangla and English agree),
        else by the plain normalized string."""
        from core.analysis.bd_plate import canonical
        return canonical(plate) or normalize_plate(plate)

    def _load_watchlist(self):
        if self._cached is None or time.time() - self._loaded_at > self.cache_ttl:
            self._cached = {self.key(p) for p in self.loader()}
            self._loaded_at = time.time()
        return self._cached

    def is_watchlisted(self, plate_number: str) -> bool:
        return self.key(plate_number) in self._load_watchlist()

    def match(self, plate_number: str):
        """("exact", listed) | ("fuzzy", listed) | None. Fuzzy: a Bangladeshi plate one character
        (or one OCR look-alike) away from a listed one; the alert says so, since it may be another car."""
        listed = self._load_watchlist()
        k = self.key(plate_number)
        if k in listed:
            return "exact", k
        from core.analysis.bd_plate import compare
        for entry in listed:
            how = compare(plate_number, entry)
            if how != "none":
                return how, entry
        return None

    def invalidate_cache(self):
        self._cached = None
