# -*- coding: utf-8 -*-
"""W4 验收测试（2026-12-16 审查修复批次）.

覆盖本轮实锤缺陷的回归锁：
1. 续接会话按 session_id 查（旧实现拿 session_id 当 chat_id 查 → 必 404）；
2. 场景停用闸门（/scene 透出 disabled 但聊天/续接此前不设防）；
3. stop 缺省 chat_id 停执行者全部活跃任务（旧实现空串恒 miss）；
4. 上传分块读 + 超限早拒（旧实现整文件进内存）；
5. ip/origin 白名单真执行（列落库但此前无人校验）；
6. 模式 B 绑定悬空自愈（绑定行指向已删旧账号时永远悬空）。
"""

import asyncio
import time
import types

import pytest
from fastapi import HTTPException

from coapis.app.coapis_api import chat as chat_mod
from coapis.app.coapis_api import deps as deps_mod
from coapis.foundation.db.models.coapis_api_key import CoapisApiKey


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
    return CoapisApiKey(**defaults)


# ── fakes ───────────────────────────────────────────────────────
class _FakeCM:
    def __init__(self, chats=None):
        self.chats = chats or {}
        self.created = []

    async def get_chat(self, chat_id):
        return self.chats.get(chat_id)

    async def get_chat_id_by_session(self, session_id, channel):
        for cid, spec in self.chats.items():
            if getattr(spec, "session_id", None) == session_id and channel == "coapisapi":
                return cid
        return None

    async def create_chat(self, spec):
        self.created.append(spec)
        return spec


def _fake_request(cm):
    state = types.SimpleNamespace(multi_agent_manager=types.SimpleNamespace(
        get_user_chat_manager=lambda u: cm))
    return types.SimpleNamespace(app=types.SimpleNamespace(state=state))


@pytest.fixture()
def scene_svc(monkeypatch):
    """场景服务 fake：status 可控 + 最小快照."""
    from coapis.app.routers import scenes as scenes_mod

    state = {"status": "active"}
    monkeypatch.setattr(
        scenes_mod,
        "get_scene_service",
        lambda: types.SimpleNamespace(
            get_scene=lambda sid: types.SimpleNamespace(status=state["status"]),
            build_snapshot=lambda sid: {
                "name": "OA", "system_prompt": "sp", "skills": [], "scene_id": sid,
            },
        ),
    )
    return state


# ── 1. 续接按 session_id ────────────────────────────────────────
def test_resume_by_session_id(scene_svc):
    cm = _FakeCM(chats={
        "c1": types.SimpleNamespace(id="c1", session_id="coapisapi:k1",
                                    meta={"coapis_api_key_id": "k1"}),
    })
    chat_id, sid, is_new = asyncio.run(
        chat_mod.resolve_session(_fake_request(cm), _key(), "svc_oa", "coapisapi:k1")
    )
    assert (chat_id, sid) == ("c1", "coapisapi:k1")
    assert is_new is False


def test_resume_foreign_key_404(scene_svc):
    cm = _FakeCM(chats={
        "c1": types.SimpleNamespace(id="c1", session_id="coapisapi:k1",
                                    meta={"coapis_api_key_id": "k2"}),
    })
    with pytest.raises(HTTPException) as ei:
        asyncio.run(
            chat_mod.resolve_session(_fake_request(cm), _key(), "svc_oa", "coapisapi:k1")
        )
    assert ei.value.status_code == 404


def test_resume_unknown_session_404(scene_svc):
    with pytest.raises(HTTPException) as ei:
        asyncio.run(
            chat_mod.resolve_session(_fake_request(_FakeCM()), _key(), "svc_oa", "coapisapi:k1")
        )
    assert ei.value.status_code == 404


# ── 2. 场景停用闸门 ─────────────────────────────────────────────
def test_scene_disabled_403(scene_svc):
    scene_svc["status"] = "disabled"
    with pytest.raises(HTTPException) as ei:
        asyncio.run(
            chat_mod.resolve_session(_fake_request(_FakeCM()), _key(), "svc_oa", "")
        )
    assert ei.value.status_code == 403
    assert ei.value.detail["error"]["code"] == "scene_disabled"


# ── 3. stop 缺省停全部活跃任务 ──────────────────────────────────
class _Tracker:
    def __init__(self, active):
        self.active = list(active)
        self.stopped = []

    async def list_active_tasks(self):
        return list(self.active)

    async def request_stop(self, run_key):
        self.stopped.append(run_key)
        return True


def _stop_request(tracker):
    manager = types.SimpleNamespace(
        get_user_chat_manager=lambda u: _FakeCM(),
        get_workspace=lambda agent_id, username=None: types.SimpleNamespace(
            task_tracker=tracker),
    )
    return types.SimpleNamespace(
        app=types.SimpleNamespace(state=types.SimpleNamespace(multi_agent_manager=manager)),
        state=types.SimpleNamespace(),
    )


def test_stop_without_chat_id_stops_all(monkeypatch):
    monkeypatch.setattr(chat_mod, "_user_row", lambda u: {"id": "1", "username": u})
    tracker = _Tracker(["r1", "r2"])
    res = asyncio.run(chat_mod.open_stop(_stop_request(tracker), None, _key()))
    assert tracker.stopped == ["r1", "r2"]
    assert "2" in res["message"]


def test_stop_without_chat_id_no_active(monkeypatch):
    monkeypatch.setattr(chat_mod, "_user_row", lambda u: {"id": "1", "username": u})
    res = asyncio.run(chat_mod.open_stop(_stop_request(_Tracker([])), None, _key()))
    assert res["message"] == "No active task found"


# ── 4. 上传分块读 + 超限早拒 ────────────────────────────────────
class _FakeUpload:
    def __init__(self, chunks, filename="f.bin"):
        self._chunks = list(chunks)
        self.filename = filename

    async def read(self, size=-1):
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


class _FakeService:
    async def upload_file_with_content(self, **kw):
        return types.SimpleNamespace(path="files/f.bin", name="f.bin")


class _FakeFactory:
    @staticmethod
    def get_service():
        return _FakeService()


def _upload_request(monkeypatch):
    import coapis.app.coapis_api.files_api as files_mod
    import coapis.app.services.file_service as fs_mod

    async def _fake_resolve_username(key, user):
        return "svc_oa"

    monkeypatch.setattr(files_mod, "_resolve_username", _fake_resolve_username)
    monkeypatch.setattr(fs_mod, "FileServiceFactory", _FakeFactory)
    return files_mod


def test_upload_rejects_oversize_early(monkeypatch):
    files_mod = _upload_request(monkeypatch)
    chunk = b"x" * (40 * 1024 * 1024)
    with pytest.raises(HTTPException) as ei:
        asyncio.run(files_mod.open_files_upload(
            file=_FakeUpload([chunk, chunk]), path="/", category="files", user="",
            key=_key()))
    assert ei.value.status_code == 400


def test_upload_ok(monkeypatch):
    files_mod = _upload_request(monkeypatch)
    res = asyncio.run(files_mod.open_files_upload(
        file=_FakeUpload([b"hello"]), path="/", category="files", user="",
        key=_key()))
    assert res["file_ref"] == "files/f.bin"
    assert res["size"] == 5


# ── 5. 白名单真执行 ─────────────────────────────────────────────
class _Req:
    def __init__(self, headers=None, host=None):
        self.headers = headers or {}
        self.client = types.SimpleNamespace(host=host) if host else None


def _dep_env(monkeypatch, key):
    monkeypatch.setattr(deps_mod._keys, "get_by_plain", lambda p: key)
    monkeypatch.setattr(deps_mod._keys, "touch_last_used", lambda kid: None)


def test_ip_whitelist_denied(monkeypatch):
    _dep_env(monkeypatch, _key(ip_whitelist="9.9.9.9"))
    with pytest.raises(HTTPException) as ei:
        asyncio.run(deps_mod.require_coapis_api_key(_Req(host="1.2.3.4"), "cak-x"))
    assert ei.value.status_code == 403
    assert ei.value.detail["error"]["code"] == "ip_not_whitelisted"


def test_ip_whitelist_cidr_allowed(monkeypatch):
    _dep_env(monkeypatch, _key(ip_whitelist="1.2.0.0/16"))
    row = asyncio.run(deps_mod.require_coapis_api_key(_Req(host="1.2.3.4"), "cak-x"))
    assert row.id == "k1"


def test_ip_whitelist_xff(monkeypatch):
    _dep_env(monkeypatch, _key(ip_whitelist="5.6.7.8"))
    req = _Req(headers={"x-forwarded-for": "5.6.7.8, 10.0.0.1"}, host="10.0.0.1")
    row = asyncio.run(deps_mod.require_coapis_api_key(req, "cak-x"))
    assert row.id == "k1"


def test_origin_whitelist_denied(monkeypatch):
    _dep_env(monkeypatch, _key(origin_whitelist="https://ok.example.com"))
    req = _Req(headers={"origin": "https://evil.example.com"}, host="127.0.0.1")
    with pytest.raises(HTTPException) as ei:
        asyncio.run(deps_mod.require_coapis_api_key(req, "cak-x"))
    assert ei.value.status_code == 403
    assert ei.value.detail["error"]["code"] == "origin_not_whitelisted"


def test_origin_referer_fallback_allowed(monkeypatch):
    _dep_env(monkeypatch, _key(origin_whitelist="https://ok.example.com"))
    req = _Req(headers={"referer": "https://ok.example.com/page"}, host="127.0.0.1")
    row = asyncio.run(deps_mod.require_coapis_api_key(req, "cak-x"))
    assert row.id == "k1"


def test_no_whitelist_passes(monkeypatch):
    _dep_env(monkeypatch, _key())
    row = asyncio.run(deps_mod.require_coapis_api_key(_Req(host="1.2.3.4"), "cak-x"))
    assert row.id == "k1"


# ── 6. 绑定悬空自愈 ─────────────────────────────────────────────
class _FakeSession:
    def __init__(self, binding=None, user=None):
        self._binding = binding
        self._user = user
        self.added = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def query(self, *a, **k):
        return self

    def filter(self, *a, **k):
        return self

    def one_or_none(self):
        return self._binding

    def get(self, model, pk):
        return self._user

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        pass


def test_dangling_binding_repaired(monkeypatch):
    binding = types.SimpleNamespace(user_id="7")
    state = {"session": _FakeSession(binding=binding, user=None)}
    monkeypatch.setattr(
        chat_mod, "get_session_factory", lambda: (lambda: state["session"]))
    new_user = types.SimpleNamespace(id="9", username="coapisapi_cust3")
    seq = [None, new_user]
    monkeypatch.setattr(chat_mod, "_user_row", lambda u: seq.pop(0) if seq else None)
    monkeypatch.setattr(chat_mod, "_ensure_local_user", lambda u, dn: True)
    username, _ = asyncio.run(chat_mod.resolve_identity(_key(map_users=True), "cust3"))
    assert username == "coapisapi_cust3"
    assert binding.user_id == "9"