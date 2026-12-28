# -*- coding: utf-8 -*-
"""W3 验收测试：管理端密钥 CRUD 契约 + 对外 scene/stop.

口径（社区版执行方案 W3-1/W3-2）：
- 管理端点挂 admin:admin 权限（require_permission 装饰器）：测试以
  PermissionManager.has_permission 桩放行/拒绝，验证权限门真实生效；
- 列表/详情只回前缀，绝不含 key_hash 与完整明文；
- 轮换重置哈希、清 last_used_at、旧明文即刻失效；
- 对外 stop：非本 key 会话一律 404（归属校验不泄漏存在性）；
- 对外 scene：绑定信息 + 场景详情，场景缺失/停用透出状态。

端点直调时按 FastAPI 的注入位置传参（request 为第一参，路径参数其后，
Body 模型以关键字），权限与 DB 全部桩化，不依赖真库。
"""

import asyncio
import time
import types

import pytest
from fastapi import HTTPException

from coapis.app.coapis_api import chat as chat_mod


def _key(**kw):
    defaults = dict(
        id="k1", name="OA", scene_id="scene-1", owner_user="svc_oa",
        key_hash="h", key_prefix="cak-k1", map_users=False, provider_id="",
        rate_limit_per_min=None, token_quota_monthly=None,
        ip_whitelist="", origin_whitelist="", enabled=True,
        expires_at=None, created_by="admin", created_at=time.time(),
        last_used_at=None,
    )
    defaults.update(kw)
    from coapis.foundation.db.models.coapis_api_key import CoapisApiKey

    return CoapisApiKey(**defaults)


def _fake_request(username="admin", role="admin"):
    """真实 starlette Request + 最小 scope：权限门 isinstance 检查只认它.

    _perform_permission_check 读 state.username/role；create_open_key 还读
    state.user_info（getattr 链安全，缺省 None 不炸）。
    """
    from starlette.requests import Request

    scope = {"type": "http", "method": "GET", "path": "/", "headers": []}
    req = Request(scope, receive=None)
    req.state.username = username
    req.state.role = role
    return req


class _Session:
    def __init__(self, rows=None):
        self.rows = dict(rows or {})
        self.deleted = []
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, model, key_id):
        return self.rows.get(key_id)

    def delete(self, row):
        self.deleted.append(row)

    def commit(self):
        self.committed = True

    def expunge(self, row):
        return row

    def refresh(self, row):
        return row

    def query(self, model):
        return _Query(list(self.rows.values()))


class _Query:
    """极简 query 链：支持 list_open_keys 的 filter/enabled/order_by."""

    def __init__(self, rows):
        self._rows = rows

    def filter(self, *conds):
        # 测试数据全部保留即可（单行场景）；条件不细化
        return self

    def order_by(self, *cols):
        return self

    def all(self):
        return self._rows


@pytest.fixture()
def admin_mod(monkeypatch):
    from coapis.app.routers.admin import admin_open_keys as m

    state = {"session": _Session(rows={"k1": _key()})}

    def factory():
        return lambda: state["session"]

    monkeypatch.setattr(m, "get_session_factory", factory)

    class _PM:
        def __init__(self):
            self.allowed = True

        def has_permission(self, username, permission, role):
            return self.allowed

    pm = _PM()
    # _perform_permission_check 内部惰性 `from .manager import PermissionManager`
    # 再 .get_instance()——桩必须打在类方法上才命中两条路径
    monkeypatch.setattr(
        "coapis.app.permissions.manager.PermissionManager.get_instance",
        staticmethod(lambda: pm),
    )
    m._pm = pm  # 测试可经 admin_mod[0]._pm.allowed 控制放行/拒绝
    return m, state


# ── 纯函数契约 ──────────────────────────────────────────────────
def test_to_dict_has_no_hash(admin_mod):
    m, _ = admin_mod
    row = _key(key_hash="secret-hash-should-not-escape")
    d = m._to_dict(row)
    assert "key_hash" not in d
    assert d["key_prefix"] == "cak-k1"


def test_get_row_missing_404(admin_mod):
    m, _ = admin_mod
    with pytest.raises(HTTPException) as ei:
        m._get_row("nope")
    assert ei.value.status_code == 404


# ── 权限门 ──────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_permission_denied_403(admin_mod):
    m, _ = admin_mod
    m._pm.allowed = False
    req = _fake_request(username="intruder", role="user")
    payload = m.OpenKeyCreate(name="k", scene_id="s1")
    with pytest.raises(HTTPException) as ei:
        await m.create_open_key(req, payload=payload)
    assert ei.value.status_code == 403


# ── CRUD ────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_delete_key(admin_mod):
    m, state = admin_mod
    res = await m.delete_open_key("k1", _fake_request())
    assert res["deleted"] is True
    assert state["session"].deleted


@pytest.mark.asyncio
async def test_delete_missing_404(admin_mod):
    m, _ = admin_mod
    with pytest.raises(HTTPException) as ei:
        await m.delete_open_key("ghost", _fake_request())
    assert ei.value.status_code == 404


@pytest.mark.asyncio
async def test_create_returns_plain_once(admin_mod, monkeypatch):
    m, _ = admin_mod
    monkeypatch.setattr(
        "coapis.app.coapis_api.keys.create_key",
        lambda **kw: "cak-newplainnewplainnewplainnewplainnewplain1234",
    )
    req = _fake_request()
    payload = m.OpenKeyCreate(name="k", scene_id="s1", owner_user="admin")
    res = await m.create_open_key(req, payload=payload)
    assert res["api_key"].startswith("cak-")
    assert res["key_prefix"] == "cak-newp"  # 前缀 = plain[:8]
    assert "once" in res["warning"]


@pytest.mark.asyncio
async def test_create_mode_a_requires_owner(admin_mod):
    """模式 A（map_users=false）缺属主 → 400（否则聊天恒 500，创建即拦截）."""
    m, _ = admin_mod
    req = _fake_request()
    payload = m.OpenKeyCreate(name="k", scene_id="s1")
    with pytest.raises(HTTPException) as ei:
        await m.create_open_key(req, payload=payload)
    assert ei.value.status_code == 400


@pytest.mark.asyncio
async def test_create_mode_b_without_owner_ok(admin_mod, monkeypatch):
    """模式 B（map_users=true）允许无属主."""
    m, _ = admin_mod
    monkeypatch.setattr(
        "coapis.app.coapis_api.keys.create_key",
        lambda **kw: "cak-modeBmodeBmodeBmodeBmodeBmodeBmodeB1234",
    )
    req = _fake_request()
    payload = m.OpenKeyCreate(name="k", scene_id="s1", map_users=True)
    res = await m.create_open_key(req, payload=payload)
    assert res["api_key"].startswith("cak-")


@pytest.mark.asyncio
async def test_rotate_resets_hash_and_clears_used(admin_mod, monkeypatch):
    m, state = admin_mod
    monkeypatch.setattr(
        "coapis.app.coapis_api.keys.generate_api_key",
        lambda: ("cak-rot", "hash-rot", "cak-rot", "rid"),
    )
    row = state["session"].rows["k1"]
    row.last_used_at = 123.0
    res = await m.rotate_open_key("k1", _fake_request())
    assert row.key_hash == "hash-rot"
    assert row.key_prefix == "cak-rot"
    assert row.last_used_at is None
    assert res["api_key"] == "cak-rot"


@pytest.mark.asyncio
async def test_update_partial(admin_mod):
    m, state = admin_mod
    row = state["session"].rows["k1"]
    payload = m.OpenKeyUpdate(enabled=False, rate_limit_per_min=7)
    res = await m.update_open_key("k1", _fake_request(), payload=payload)
    assert row.enabled is False
    assert res["rate_limit_per_min"] == 7
    assert res["name"] == "OA"


@pytest.mark.asyncio
async def test_list_only_prefix(admin_mod):
    m, _ = admin_mod
    res = await m.list_open_keys(_fake_request())
    for row in res["keys"]:
        assert "key_hash" not in row
        assert row["key_prefix"] == "cak-k1"


# ── 对外 scene 端点 ────────────────────────────────────────────
@pytest.fixture()
def scene_endpoint(monkeypatch):
    from coapis.app.routers import scenes as scenes_mod

    state = {"config": None}
    monkeypatch.setattr(
        scenes_mod,
        "get_scene_service",
        lambda: types.SimpleNamespace(get_scene=lambda sid: state["config"]),
    )
    from coapis.app.coapis_api.router import router

    endpoint = next(
        r.endpoint for r in router.routes if getattr(r, "path", "") == "/coapisapi/v1/scene"
    )
    return endpoint, state


def test_scene_missing_status(scene_endpoint):
    endpoint, state = scene_endpoint
    state["config"] = None
    res = asyncio.run(endpoint(_key()))
    assert res["status"] == "missing"
    assert res["scene"] is None


def test_scene_active(scene_endpoint):
    endpoint, state = scene_endpoint

    class Cfg:
        id = "scene-1"
        name = "OA"
        description = "d"
        skills = ["s"]
        status = "active"

    state["config"] = Cfg()
    res = asyncio.run(endpoint(_key()))
    assert res["status"] == "active"
    assert res["scene"]["name"] == "OA"


def test_scene_disabled(scene_endpoint):
    endpoint, state = scene_endpoint

    class Cfg:
        id = "scene-1"
        name = "OA"
        description = "d"
        skills = []
        status = "inactive"

    state["config"] = Cfg()
    res = asyncio.run(endpoint(_key()))
    assert res["status"] == "disabled"


# ── 对外 stop 端点 ─────────────────────────────────────────────
class _FakeCM:
    def __init__(self, chats):
        self.chats = chats

    async def get_chat(self, chat_id):
        return self.chats.get(chat_id)


class _FakeTracker:
    def __init__(self):
        self.stopped = []

    async def request_stop(self, chat_id):
        self.stopped.append(chat_id)
        return True


def _mgr(cm, tracker, ws_user_map):
    manager = types.SimpleNamespace()
    manager.get_user_chat_manager = lambda u: cm
    manager.get_workspace = lambda aid, username=None: ws_user_map.get(aid)
    return types.SimpleNamespace(
        app=types.SimpleNamespace(
            state=types.SimpleNamespace(multi_agent_manager=manager)
        )
    )


def test_stop_foreign_session_404(monkeypatch):
    async def _fake_resolve(k, u):
        return "svc_oa", {}

    monkeypatch.setattr(chat_mod, "resolve_identity", _fake_resolve)
    chat = types.SimpleNamespace(id="c1", meta={"coapis_api_key_id": "OTHER"})
    cm = _FakeCM({"c1": chat})
    req = _mgr(cm, _FakeTracker(), {})
    with pytest.raises(HTTPException) as ei:
        asyncio.run(chat_mod.open_stop(req, body=chat_mod.StopRequest(chat_id="c1"), key=_key()))
    assert ei.value.status_code == 404


def test_stop_own_session_ok(monkeypatch):
    async def _fake_resolve(k, u):
        return "svc_oa", {}

    monkeypatch.setattr(chat_mod, "resolve_identity", _fake_resolve)
    chat = types.SimpleNamespace(id="c1", meta={"coapis_api_key_id": "k1"})
    cm = _FakeCM({"c1": chat})
    tracker = _FakeTracker()
    ws = types.SimpleNamespace(task_tracker=tracker)
    req = _mgr(cm, tracker, {"user:svc_oa": ws})
    res = asyncio.run(chat_mod.open_stop(req, body=chat_mod.StopRequest(chat_id="c1"), key=_key()))
    assert res["ok"] is True
    assert tracker.stopped == ["c1"]


def test_stop_no_active_task(monkeypatch):
    async def _fake_resolve(k, u):
        return "svc_oa", {}

    monkeypatch.setattr(chat_mod, "resolve_identity", _fake_resolve)
    cm = _FakeCM({})
    ws = types.SimpleNamespace(task_tracker=None)
    req = _mgr(cm, _FakeTracker(), {"user:svc_oa": ws})
    res = asyncio.run(chat_mod.open_stop(req, body=chat_mod.StopRequest(), key=_key()))
    assert res["ok"] is True
    assert "No active" in res["message"]