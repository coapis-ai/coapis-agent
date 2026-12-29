"""Auth brute-force guard locks (2026-12-29 audit P1-2).

Baseline: /api/auth/login and /api/auth/register are in SKIP_PATHS, so the
user-system middleware never throttled them — unlimited credential stuffing
per IP, no lockout.
"""
from types import SimpleNamespace

import pytest

from coapis.user_system import middleware as mw


def _req(ip="9.9.9.9", xff=None):
    headers = {} if not xff else {"x-forwarded-for": xff}
    return SimpleNamespace(
        headers=headers, client=SimpleNamespace(host=ip),
    )


@pytest.fixture(autouse=True)
def _reset_state():
    mw._auth_guard_limiter._requests.clear()
    mw._auth_fail_stamps.clear()
    mw._auth_lockouts.clear()
    yield
    mw._auth_guard_limiter._requests.clear()
    mw._auth_fail_stamps.clear()
    mw._auth_lockouts.clear()


def test_ip_budget_allows_then_blocks():
    req = _req()
    for _ in range(mw._AUTH_GUARD_LIMIT_PER_MIN):
        assert mw._auth_guard_check(req) is None
    resp = mw._auth_guard_check(req)
    assert resp is not None and resp.status_code == 429


def test_lockout_after_consecutive_failures():
    req = _req()
    for _ in range(mw._AUTH_LOCKOUT_FAILS):
        mw._auth_guard_note_failure(req)
    resp = mw._auth_guard_check(req)
    assert resp is not None and resp.status_code == 429
    assert "failed" in resp.body.decode()


def test_failures_below_lockout_do_not_block():
    req = _req()
    for _ in range(mw._AUTH_LOCKOUT_FAILS - 1):
        mw._auth_guard_note_failure(req)
    assert mw._auth_guard_check(req) is None


def test_per_ip_isolation():
    req_a, req_b = _req(ip="1.1.1.1"), _req(ip="2.2.2.2")
    for _ in range(mw._AUTH_LOCKOUT_FAILS):
        mw._auth_guard_note_failure(req_a)
    assert mw._auth_guard_check(req_a) is not None
    assert mw._auth_guard_check(req_b) is None


def test_xff_first_hop_used_as_key():
    req = _req(ip="127.0.0.1", xff="5.5.5.5, 6.6.6.6")
    for _ in range(mw._AUTH_LOCKOUT_FAILS):
        mw._auth_guard_note_failure(req)
    assert "5.5.5.5" in mw._auth_lockouts
    assert "127.0.0.1" not in mw._auth_lockouts


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))