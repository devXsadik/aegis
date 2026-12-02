"""Meeting a red-alert subject: time next to them → suspicious (2 min) → criminal associate (5 min)."""

from core.analysis.association import (
    LEVEL_CRIMINAL, LEVEL_SUSPICIOUS, AssociateMonitor, close_together, facing,
)

SUBJECT = (1, (100, 100, 160, 300), "name:P-001", "Rakib")      # 200 px tall, feet at (130, 300)
BESIDE = (2, (180, 105, 240, 302))                              # next to them, same size
FAR = (3, (500, 100, 560, 300))                                 # same size, other side of the frame
BEHIND = (4, (170, 150, 200, 240))                              # looks close, but far behind (half the size)


def run(m, seconds, others=(BESIDE,), start=0.0, step=0.5, subjects=(SUBJECT,), poses=None):
    out, t = {}, start
    while t <= start + seconds:
        out = m.update(t, list(subjects), list(others), poses)
        t += step
    return out, t


def test_side_by_side_only_at_the_same_distance_from_the_camera():
    assert close_together(SUBJECT[1], BESIDE[1])
    assert not close_together(SUBJECT[1], FAR[1])
    assert not close_together(SUBJECT[1], BEHIND[1])        # overlaps in the picture, not in the room


def test_two_minutes_together_is_suspicious_five_is_criminal():
    m = AssociateMonitor(suspicious_seconds=120, criminal_seconds=300)
    out, t = run(m, 60)
    assert out == {}                                         # a minute: nothing
    out, t = run(m, 65, start=t)
    assert out[2].level == LEVEL_SUSPICIOUS and out[2].subject_label == "Rakib"
    assert "with Rakib for 2m" in out[2].describe()
    out, _ = run(m, 185, start=t)
    assert out[2].level == LEVEL_CRIMINAL


def test_people_far_away_or_passing_by_never_count():
    m = AssociateMonitor(suspicious_seconds=120, criminal_seconds=300)
    out, t = run(m, 400, others=(FAR, BEHIND))
    assert out == {}
    out, _ = run(m, 20, start=t)                             # a passer-by beside them for 20 s
    assert out == {}


def test_short_breaks_are_bridged_long_ones_start_again():
    m = AssociateMonitor(suspicious_seconds=120, criminal_seconds=300, reset_seconds=90)
    _, t = run(m, 100)
    _, t = run(m, 30, others=(FAR,), start=t)                # stepped aside for 30 s
    out, t = run(m, 25, start=t)
    assert out[2].level == LEVEL_SUSPICIOUS                  # 100 + 25 s together
    m2 = AssociateMonitor(suspicious_seconds=120, criminal_seconds=300, reset_seconds=90)
    _, t = run(m2, 100)
    _, t = run(m2, 120, others=(FAR,), start=t)              # apart for 2 min: a new meeting
    out, _ = run(m2, 60, start=t)
    assert out == {}


def test_a_stalled_camera_adds_no_time():
    m = AssociateMonitor(suspicious_seconds=120, criminal_seconds=300)
    m.update(0, [SUBJECT], [BESIDE])
    out = m.update(1000, [SUBJECT], [BESIDE])                # 16 min between two frames
    assert out == {}


def test_level_is_kept_while_the_person_is_in_view_after_the_subject_left():
    m = AssociateMonitor(suspicious_seconds=10, criminal_seconds=20)
    _, t = run(m, 25)
    out = m.update(t + 1, [], [BESIDE])
    assert out[2].level == LEVEL_CRIMINAL
    assert m.update(t + 200, [], []) == {}                   # gone from view: forgotten


def test_admin_times_apply_and_stay_ordered():
    m = AssociateMonitor()
    m.set_times(30, 60)
    assert (m.suspicious_seconds, m.criminal_seconds) == (30, 60)
    m.set_times(suspicious=90)                               # above the criminal time: raised with it
    assert m.criminal_seconds == 90
    out, _ = run(m, 95)
    assert out[2].level == LEVEL_CRIMINAL


def test_facing_each_other_is_reported():
    left = {"nose": (150, 120, 0.9), "left_shoulder": (120, 150, 0.9), "right_shoulder": (140, 150, 0.9)}
    right = {"nose": (190, 120, 0.9), "left_shoulder": (200, 150, 0.9), "right_shoulder": (220, 150, 0.9)}
    assert facing(left, towards_right=True) is True
    assert facing(right, towards_right=False) is True
    assert facing({}, towards_right=True) is None
    m = AssociateMonitor(suspicious_seconds=10, criminal_seconds=60)
    out, _ = run(m, 12, poses={1: {"kpts": left}, 2: {"kpts": right}})
    assert "facing each other 100%" in out[2].describe()


def test_off_means_off_and_from_config():
    assert AssociateMonitor(enabled=False).update(0, [SUBJECT], [BESIDE]) == {}
    m = AssociateMonitor.from_config({"suspicious_seconds": 400, "criminal_seconds": 100})
    assert m.criminal_seconds == 400                         # never below the suspicious time
