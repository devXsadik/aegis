"""Dev / local demos: a criminal enrolled in the Face Registry alerts at once (no second person);
production never skips the approval. WATCHLIST_AUTO_ACTIVATE overrides either way."""
import types

from backend.services import watchlist_gov as gov


def _person(**kw):
    base = dict(category="criminal", criminal_status="wanted", wl_status=None, needs_review=False, case_no=None,
                issuing_authority=None, legal_basis=None, starts_at=None, expires_at=None, approved_at=None,
                approved_by=None, requested_by=None, requested_at=None)
    return types.SimpleNamespace(**{**base, **kw})


def test_flag_and_environment(monkeypatch):
    monkeypatch.delenv("WATCHLIST_AUTO_ACTIVATE", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "development")
    assert gov.auto_activate_local()
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert not gov.auto_activate_local()
    monkeypatch.setenv("WATCHLIST_AUTO_ACTIVATE", "1")
    assert gov.auto_activate_local()
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("WATCHLIST_AUTO_ACTIVATE", "0")
    assert not gov.auto_activate_local()


def test_enrolled_criminal_is_armed_for_a_limited_time_and_flagged(monkeypatch):
    monkeypatch.setenv("WATCHLIST_AUTO_ACTIVATE", "1")
    p = _person()
    assert gov.arm_enrolled_criminal(p, types.SimpleNamespace(id=7))
    assert p.wl_status == "active" and p.needs_review and p.approved_by == 7
    assert (p.expires_at - p.starts_at).days == gov.LEGACY_DAYS
    assert not gov.arm_enrolled_criminal(p)                               # already active: no change
    assert not gov.arm_enrolled_criminal(_person(category="civilian"))
    assert not gov.arm_enrolled_criminal(_person(criminal_status="released"))
    assert not gov.arm_enrolled_criminal(_person(wl_status="pending"))   # a pending request stays pending
    monkeypatch.setenv("WATCHLIST_AUTO_ACTIVATE", "0")
    assert not gov.arm_enrolled_criminal(_person())


def test_vehicle_needs_its_legal_fields_to_be_armed(monkeypatch):
    from clock import utcnow
    monkeypatch.setenv("WATCHLIST_AUTO_ACTIVATE", "1")
    full = dict(wl_status="pending", starts_at=utcnow(), expires_at=utcnow(), case_no="FIR-1",
                legal_basis="order", issuing_authority="DMP", needs_review=False, approved_at=None, approved_by=None)
    v = types.SimpleNamespace(**full)
    assert gov.arm_vehicle_local(v) and v.wl_status == "active" and v.needs_review
    assert not gov.arm_vehicle_local(types.SimpleNamespace(**{**full, "case_no": None}))
