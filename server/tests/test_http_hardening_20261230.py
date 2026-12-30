# -*- coding: utf-8 -*-
"""HTTP 面加固回归（2026-12-30 安全审计）：

- P1-2 user_isolation 中间件：/api 前缀归一化后，admin 角色门与用户
  隔离门才真正生效（历史上前缀表全是裸路径，生产路由挂在 /api/... 下，
  两道门从未触发过；external_systems_admin 的 4 个无路由级权限门的
  SSO 配置端点因此裸奔）。
- P2-3 /audit/logs：非管理员只能看到自己的条目，user_id 查询参数对其
  无效，异常时 fail-closed。
- P1-1b shell._check_cwd_scope：显式 cwd 指向他人工作区时拒绝。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


# ── P1-2: user_isolation 中间件 ───────────────────────────────────────


@pytest.fixture
def iso_client(monkeypatch):
    import coapis.app.middleware.user_isolation as ui

    monkeypatch.setattr(ui, "is_auth_enabled", lambda: True)
    state = {"username": "anonymous", "role": "user"}

    app = FastAPI()
    ui.install_user_isolation_middleware(app)

    @app.middleware("http")
    async def _inject_state(request, call_next):
        # 后装的中间件在最外层：先注入身份，再进隔离中间件
        request.state.username = state["username"]
        request.state.role = state["role"]
        return await call_next(request)

    @app.get("/api/admin/users")
    async def _admin_users():
        return {"ok": True}

    @app.get("/api/admin")
    async def _admin_root():
        return {"ok": True}

    @app.get("/api/myfiles")
    async def _myfiles(username: str = None):
        return {"ok": True, "q": username}

    @app.get("/api/health")
    async def _health():
        return {"ok": True}

    return TestClient(app, raise_server_exceptions=False), state


def test_admin_gate_blocks_authenticated_nonadmin(iso_client):
    client, state = iso_client
    state.update(username="alice", role="user")
    # 旧行为：前缀不匹配 → 门空转 → 路由放行（200）
    assert client.get("/api/admin/users").status_code == 403
    assert client.get("/api/admin").status_code == 403


def test_admin_gate_allows_admin(iso_client):
    client, state = iso_client
    state.update(username="root", role="admin")
    assert client.get("/api/admin/users").status_code == 200
    assert client.get("/api/admin").status_code == 200


def test_workspace_isolation_cross_user(iso_client):
    client, state = iso_client
    state.update(username="alice", role="user")
    assert client.get("/api/myfiles", params={"username": "bob"}).status_code == 403
    assert client.get("/api/myfiles", params={"username": "alice"}).status_code == 200
    assert client.get("/api/myfiles").status_code == 200


def test_workspace_isolation_admin_bypass(iso_client):
    client, state = iso_client
    state.update(username="root", role="admin")
    assert client.get("/api/myfiles", params={"username": "bob"}).status_code == 200


def test_public_path_still_public(iso_client):
    client, state = iso_client
    state.update(username="anonymous", role="user")
    assert client.get("/api/health").status_code == 200


def test_anonymous_blocked_on_admin_path(iso_client):
    client, state = iso_client
    state.update(username="anonymous", role="user")
    assert client.get("/api/admin/users").status_code == 403


# ── P2-3: /audit/logs self-only ───────────────────────────────────────


@pytest.fixture
def audit_env(monkeypatch):
    import coapis.app.permissions.decorators as perm_dec
    import coapis.app.routers.audit as audit_mod

    monkeypatch.setattr(perm_dec, "_perform_permission_check", lambda req, perm: None)
    entries = [
        {"user_id": "alice", "level": "info", "action": "a1", "timestamp": 2},
        {"user_id": "bob", "level": "info", "action": "a2", "timestamp": 3},
    ]
    monkeypatch.setattr(audit_mod, "_audit_entries", entries)
    monkeypatch.setattr(audit_mod, "_load_audit_entries", lambda: None)
    return audit_mod


def _req(username, role):
    from starlette.requests import Request

    req = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/audit/logs",
            "headers": [],
            "query_string": b"",
        },
        receive=None,
    )
    req.state.username = username
    req.state.role = role
    req.state.user_info = None
    return req


def test_audit_nonadmin_sees_only_own(audit_env):
    out = asyncio.run(
        audit_env.get_audit_logs(
            request=_req("alice", "user"),
            limit=100, offset=0, level=None, action=None, user_id=None,
        ),
    )
    assert out["total"] == 1
    assert out["entries"][0]["user_id"] == "alice"


def test_audit_nonadmin_cannot_peek_via_param(audit_env):
    out = asyncio.run(
        audit_env.get_audit_logs(
            request=_req("alice", "user"),
            limit=100, offset=0, level=None, action=None, user_id="bob",
        ),
    )
    assert out["total"] == 0


def test_audit_admin_sees_all(audit_env):
    out = asyncio.run(
        audit_env.get_audit_logs(
            request=_req("root", "admin"),
            limit=100, offset=0, level=None, action=None, user_id=None,
        ),
    )
    assert out["total"] == 2


def test_audit_user_info_fallback(audit_env):
    from starlette.requests import Request

    req = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/audit/logs",
            "headers": [],
            "query_string": b"",
        },
        receive=None,
    )
    req.state.user_info = {"username": "alice", "role": "user"}
    out = asyncio.run(
        audit_env.get_audit_logs(
            request=req, limit=100, offset=0, level=None, action=None, user_id=None,
        ),
    )
    assert out["total"] == 1


# ── P1-1b: shell cwd scope ────────────────────────────────────────────


def test_cwd_scope(monkeypatch, tmp_path):
    import coapis.agents.tools.shell as shell_mod
    import coapis.constant as const

    ws = tmp_path / "workspaces"
    (ws / "alice").mkdir(parents=True)
    (ws / "bob").mkdir(parents=True)
    monkeypatch.setattr(const, "WORKSPACES_DIR", ws)
    monkeypatch.setattr(shell_mod, "get_current_workspace_dir", lambda: ws / "alice")

    assert shell_mod._check_cwd_scope(ws / "alice" / "sub") is None
    refusal = shell_mod._check_cwd_scope(ws / "bob")
    assert refusal is not None and "rejected" in refusal
    # 多用户树之外 → 本闸不管（引擎/路径层负责）
    assert shell_mod._check_cwd_scope(tmp_path / "elsewhere") is None
    assert shell_mod._check_cwd_scope(None) is None
    # 全局 agent（无当前工作区）→ 用户工作区一律拒绝
    monkeypatch.setattr(shell_mod, "get_current_workspace_dir", lambda: None)
    assert shell_mod._check_cwd_scope(ws / "alice") is not None