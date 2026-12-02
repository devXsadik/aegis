"""Contact with a red-alert subject: who meets a watchlisted (or armed) person, and for how long.

CCTV has no sound, so "talking" is what the camera can see of it: two people standing close
together, at the same distance from the camera, for a long time. Per pair (subject, other person)
the time spent together is added up; short breaks (someone steps aside, a passer-by blocks the
view) are bridged, a long separation starts the count again.

    together >= suspicious_seconds  → level 1: ASSOCIATE_SUSPICIOUS (high) — "met <subject> for 2 min"
    together >= criminal_seconds    → level 2: ASSOCIATE_CRIMINAL (critical, operator must verify) —
                                      the person is captured and followed on other cameras like the
                                      subject (core/tracking/cross_camera.py)

Both times are admin settings (Settings → Live thresholds; `threshold.associate_*` in
backend/api/config_routes.py), applied to running cameras within 30 s. Defaults: 2 min / 5 min.

What it is not: proof of anything. A queue, a shop counter or a bus stop puts strangers next to
each other for minutes. The alert is a lead for the operator, nothing leaves the command centre
before they confirm it, and nobody is added to a watchlist by it (that needs two people's approval).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

NOSE, L_SH, R_SH = "nose", "left_shoulder", "right_shoulder"

LEVEL_SUSPICIOUS = 1
LEVEL_CRIMINAL = 2
ALERT_TYPES = {LEVEL_SUSPICIOUS: "ASSOCIATE_SUSPICIOUS", LEVEL_CRIMINAL: "ASSOCIATE_CRIMINAL"}


def _feet(box) -> Tuple[float, float, float]:
    """Bottom centre and height of a person box (x1, y1, x2, y2)."""
    x1, y1, x2, y2 = box
    return (x1 + x2) / 2.0, float(y2), max(1.0, float(y2 - y1))


def close_together(a, b, near: float = 1.0, depth_ratio: float = 1.6, ground: float = 0.35) -> bool:
    """Two people side by side: feet within `near` body-heights across, on about the same ground
    line (`ground` body-heights apart vertically), and about the same size (a person far behind
    someone looks close in the picture but is much smaller)."""
    ax, ay, ah = _feet(a)
    bx, by, bh = _feet(b)
    h = (ah + bh) / 2.0
    if max(ah, bh) / min(ah, bh) > depth_ratio:
        return False
    return abs(ax - bx) <= near * h and abs(ay - by) <= ground * h


def facing(kpts: Optional[dict], towards_right: bool) -> Optional[bool]:
    """Whether a person's face points to the right (or left) of the picture, from the nose against
    the middle of the shoulders. None when the pose does not show it (back to the camera, no pose)."""
    if not kpts or NOSE not in kpts or L_SH not in kpts or R_SH not in kpts:
        return None
    nose_x = kpts[NOSE][0]
    mid = (kpts[L_SH][0] + kpts[R_SH][0]) / 2.0
    width = abs(kpts[L_SH][0] - kpts[R_SH][0])
    if width < 2:
        return None
    offset = (nose_x - mid) / width              # ~0 facing the camera, ±0.5 and more in profile
    if abs(offset) < 0.15:
        return None
    return (offset > 0) == towards_right


@dataclass
class Contact:
    """One person's time next to one subject on this camera."""

    subject_key: str
    subject_label: str
    track_id: int
    first: float
    together: float = 0.0
    last_near: float = 0.0
    last_update: float = 0.0
    level: int = 0
    facing_frames: int = 0
    pose_frames: int = 0

    @property
    def facing_share(self) -> Optional[float]:
        return self.facing_frames / self.pose_frames if self.pose_frames >= 5 else None

    def describe(self) -> str:
        m, s = divmod(int(self.together), 60)
        text = f"with {self.subject_label} for {m}m {s:02d}s"
        share = self.facing_share
        if share is not None and share >= 0.3:
            text += f" (facing each other {round(share * 100)}% of the time)"
        return text


@dataclass
class AssociateMonitor:
    """Per camera. `update` once per processed frame with the subjects and everyone else in view."""

    suspicious_seconds: float = 120.0
    criminal_seconds: float = 300.0
    near: float = 1.0                  # body-heights between the two people's feet
    depth_ratio: float = 1.6           # size ratio above which they are at different distances
    reset_seconds: float = 90.0        # apart this long: the count starts again (level kept)
    max_step: float = 2.0              # longest frame gap counted (a stalled camera adds nothing)
    enabled: bool = True
    _pairs: Dict[Tuple[str, int], Contact] = field(default_factory=dict)

    def set_times(self, suspicious: Optional[float] = None, criminal: Optional[float] = None) -> None:
        """Admin change from the dashboard. The criminal time is never below the suspicious one."""
        if suspicious is not None and suspicious > 0:
            self.suspicious_seconds = float(suspicious)
        if criminal is not None and criminal > 0:
            self.criminal_seconds = float(criminal)
        self.criminal_seconds = max(self.criminal_seconds, self.suspicious_seconds)

    def _level(self, together: float) -> int:
        if together >= self.criminal_seconds:
            return LEVEL_CRIMINAL
        if together >= self.suspicious_seconds:
            return LEVEL_SUSPICIOUS
        return 0

    def update(self, now: float, subjects: Iterable[tuple], others: Iterable[tuple],
               poses: Optional[dict] = None) -> Dict[int, Contact]:
        """`subjects`: [(track_id, box, key, label)] red-alert people in view.
        `others`: [(track_id, box)] everyone else.
        Returns {track_id: Contact} for each other person with a level (1 or 2), strongest first;
        a level reached is kept while that track lives, even after the two part."""
        if not self.enabled:
            return {}
        subjects, others = list(subjects), list(others)
        poses = poses or {}
        live_others = {tid for tid, _ in others}
        for k in [k for k, c in self._pairs.items()
                  if k[1] not in live_others and now - c.last_near > self.reset_seconds]:
            del self._pairs[k]

        for s_tid, s_box, key, label in subjects:
            for o_tid, o_box in others:
                if o_tid == s_tid:
                    continue
                c = self._pairs.get((key, o_tid))
                near = close_together(s_box, o_box, self.near, self.depth_ratio)
                if c is None:
                    if not near:
                        continue
                    c = self._pairs[(key, o_tid)] = Contact(key, label, o_tid, first=now, last_near=now,
                                                             last_update=now)
                step = min(max(0.0, now - c.last_update), self.max_step)
                c.last_update = now
                if near:
                    c.together += step
                    c.last_near = now
                    c.subject_label = label
                    self._count_facing(c, s_tid, s_box, o_box, poses)
                elif now - c.last_near > self.reset_seconds and c.level == 0:
                    c.together, c.first = 0.0, now
                c.level = max(c.level, self._level(c.together))

        best: Dict[int, Contact] = {}
        for (_key, tid), c in self._pairs.items():
            if c.level and tid in live_others and (tid not in best or (c.level, c.together) > (best[tid].level, best[tid].together)):
                best[tid] = c
        return dict(sorted(best.items(), key=lambda kv: (-kv[1].level, -kv[1].together)))

    @staticmethod
    def _count_facing(c: Contact, s_tid: int, s_box, o_box, poses: dict) -> None:
        s_pose, o_pose = poses.get(s_tid, {}).get("kpts"), poses.get(c.track_id, {}).get("kpts")
        subject_left = (s_box[0] + s_box[2]) < (o_box[0] + o_box[2])
        a = facing(s_pose, towards_right=subject_left)
        b = facing(o_pose, towards_right=not subject_left)
        if a is None and b is None:
            return
        c.pose_frames += 1
        if (a is not False) and (b is not False):
            c.facing_frames += 1

    def contacts(self) -> List[Contact]:
        return list(self._pairs.values())

    @classmethod
    def from_config(cls, cfg: Optional[dict]) -> "AssociateMonitor":
        cfg = cfg or {}
        m = cls(suspicious_seconds=float(cfg.get("suspicious_seconds", 120)),
                criminal_seconds=float(cfg.get("criminal_seconds", 300)),
                near=float(cfg.get("near", 1.0)), depth_ratio=float(cfg.get("depth_ratio", 1.6)),
                reset_seconds=float(cfg.get("reset_seconds", 90)), enabled=bool(cfg.get("enabled", True)))
        m.set_times()
        return m
