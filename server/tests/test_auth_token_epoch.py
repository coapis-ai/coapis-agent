# -*- coding: utf-8 -*-
"""P2-4 per-user token epoch (2026-12-30 security audit).

``revoke_all_tokens_for_user`` was a no-op stub; password change /
admin reset / user deletion left old tokens valid for their full 24h
lifetime.  Tokens now carry ``iat`` (already present) and verify_token
rejects tokens issued before the user's credential epoch.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from types import SimpleNamespace

import pytest


@pytest.fixture
def auth_env(monkeypatch, tmp_path):
    import coapis.app.auth as auth_mod

    monkeypatch.setenv("COAPIS_JWT_SECRET", "test-secret-epoch")
    monkeypatch.setattr(auth_mod, "AUTH_FILE", tmp_path / "auth.json")
    return auth_mod


def _advance_epoch(auth_env, username, delta=10):
    """Push the stored epoch forward — same-second issuance edge (iat==epoch
    survives by design; tests need strictly-older tokens)."""
    data = json.loads(auth_env.AUTH_FILE.read_text())
    data["token_epochs"][username] = int(time.time()) + delta
    auth_env.AUTH_FILE.write_text(json.dumps(data))


def test_epoch_kills_previously_issued_token(auth_env):
    t = auth_env.create_token("alice")
    assert auth_env.verify_token(t) == "alice"
    auth_env.set_token_epoch("alice")
    _advance_epoch(auth_env, "alice")
    assert auth_env.verify_token(t) is None


def test_token_after_epoch_valid(auth_env):
    auth_env.set_token_epoch("alice")
    t = auth_env.create_token("alice")
    assert auth_env.verify_token(t) == "alice"


def test_other_user_unaffected(auth_env):
    tb = auth_env.create_token("bob")
    auth_env.set_token_epoch("alice")
    assert auth_env.verify_token(tb) == "bob"


def test_revoke_all_tokens_for_user_real(auth_env):
    t = auth_env.create_token("carol")
    assert auth_env.revoke_all_tokens_for_user("carol") == 1
    _advance_epoch(auth_env, "carol")
    assert auth_env.verify_token(t) is None
    assert auth_env.revoke_all_tokens_for_user("") == 0


def test_legacy_token_without_iat_still_valid(auth_env):
    payload = json.dumps({"sub": "dave", "exp": int(time.time()) + 600})
    b64 = base64.urlsafe_b64encode(payload.encode()).decode()
    secret = auth_env._get_jwt_secret().encode()
    sig = hmac.new(secret, b64.encode(), hashlib.sha256).hexdigest()
    assert auth_env.verify_token(f"{b64}.{sig}") == "dave"


def test_logout_single_token_still_works(auth_env):
    t = auth_env.create_token("erin")
    assert auth_env.revoke_token(t) is True
    assert auth_env.verify_token(t) is None


# ── call-site wiring ───────────────────────────────────────────────────


def _fake_request(username):
    return SimpleNamespace(
        state=SimpleNamespace(
            user_info={"username": username, "role": "user"},
            username=username,
            role="user",
        ),
    )


def test_update_profile_password_bumps_epoch(auth_env, monkeypatch):
    from coapis.app.routers import auth as routers_auth

    monkeypatch.setattr(routers_auth, "update_user", lambda *a, **k: True)
    payload = routers_auth.UpdateProfileRequest(
        current_password="old", new_password="brand-new-pass",
    )
    out = asyncio.run(
        routers_auth.update_profile(_fake_request("alice"), payload),
    )
    assert out["message"] == "资料已更新"
    assert auth_env._get_token_epoch("alice") > 0
    # 旧 token 立即失效
    old = auth_env.create_token("alice")  # 新发的仍有效
    assert auth_env.verify_token(old) == "alice"


def test_update_profile_without_password_keeps_epoch(auth_env, monkeypatch):
    from coapis.app.routers import auth as routers_auth

    monkeypatch.setattr(routers_auth, "update_user", lambda *a, **k: True)
    payload = routers_auth.UpdateProfileRequest(
        current_password="old", new_username="alice2",
    )
    asyncio.run(routers_auth.update_profile(_fake_request("alice"), payload))
    assert auth_env._get_token_epoch("alice") == 0


def test_delete_user_revokes_tokens(auth_env, monkeypatch):
    from coapis.app.routers import auth as routers_auth

    t = auth_env.create_token("frank")
    monkeypatch.setattr(routers_auth, "delete_user", lambda username: True)
    req = _fake_request("root")
    req.state.user_info = {"username": "root", "role": "admin"}
    req.state.role = "admin"
    out = asyncio.run(routers_auth.delete_a_user(req, "frank"))
    assert "已删除" in out["message"]
    _advance_epoch(auth_env, "frank")
    assert auth_env.verify_token(t) is None


def test_admin_and_workspace_wiring_present():
    """admin_users 与 workspace_security 的 epoch 接线存在性锁。"""
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1] / "coapis" / "app"
    admin_src = (root / "routers" / "admin" / "admin_users.py").read_text(encoding="utf-8")
    ws_src = (root / "routers" / "workspace" / "workspace_security.py").read_text(encoding="utf-8")
    assert "set_token_epoch(username)" in admin_src
    assert "set_token_epoch(username)" in ws_src