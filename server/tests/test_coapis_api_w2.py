# -*- coding: utf-8 -*-
"""W2 验收测试：聊天核心纯逻辑（身份/输入归一/会话归属/限流/配额/SSE 转译）.

口径（社区版执行方案 W2）：不依赖真 runner——manager/session/DB 全部以
fake 注入；只验对外契约：4xx/5xx 错误码、归属校验不泄漏存在性、
reasoning 不出网、context 分隔符、限流 429、配额 402。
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


# ── 输入归一 ────────────────────────────────────────────────────
def test_input_requires_user_last():
    with pytest.raises(HTTPException) as ei:
        chat_mod._to_console_input([{"role": "assistant", "content": "x"}])
    assert ei.value.status_code == 400


def test_input_empty_messages_400():
    with pytest.raises(HTTPException) as ei:
        chat_mod._to_console_input([])
    assert ei.value.status_code == 400


def test_input_system_merged_into_prefix():
    msgs = chat_mod._to_console_input(
        [
            {"role": "system", "content": "你是客服"},
            {"role": "user", "content": "你好"},
        ]
    )
    assert len(msgs) == 1
    assert "你是客服" in msgs[0]["content"][0]["text"]
    assert msgs[0]["content"][0]["text"].endswith("你好")


def test_input_unsupported_role_400():
    with pytest.raises(HTTPException) as ei:
        chat_mod._to_console_input([{"role": "tool", "content": "x"},
                                    {"role": "user", "content": "y"}])
    assert ei.value.status_code == 400


def test_input_content_list_shapes():
    msgs = chat_mod._to_console_input(
        [{"role": "user", "content": [{"type": "text", "text": "a"}]}]
    )
    assert msgs[0]["content"][0]["text"] == "a"


# ── context 注入 ────────────────────────────────────────────────
def test_context_prefixed_and_delimited():
    msgs = chat_mod._to_console_input([{"role": "user", "content": "问题"}])
    chat_mod._inject_context(msgs, [{"k": "v"}])
    text = msgs[0]["content"][0]["text"]
    assert text.startswith("[外部上下文 External Context]")
    assert "[/外部上下文]" in text
    assert text.endswith("问题")


def test_context_oversize_400():
    msgs = chat_mod._to_console_input([{"role": "user", "content": "q"}])
    with pytest.raises(HTTPException) as ei:
        chat_mod._inject_context(msgs, [{"blob": "x" * (chat_mod._CONTEXT_MAX_BYTES + 1)}])
    assert ei.value.status_code == 400


# ── 身份解析 ────────────────────────────────────────────────────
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


@pytest.fixture()
def fake_db(monkeypatch):
    state = {"session": _FakeSession()}

    def factory():
        return lambda: state["session"]

    monkeypatch.setattr(chat_mod, "get_session_factory", factory)
    return state


def test_identity_mode_a_owner(fake_db, monkeypatch):
    monkeypatch.setattr(chat_mod, "_user_row", lambda u: types.SimpleNamespace(username=u))
    username, info = asyncio.run(chat_mod.resolve_identity(_key(), ""))
    assert username == "svc_oa"
    assert info["username"] == "svc_oa"


def test_identity_mode_a_user_field_forbidden(fake_db):
    with pytest.raises(HTTPException) as ei:
        asyncio.run(chat_mod.resolve_identity(_key(), "someone"))
    assert ei.value.status_code == 400


def test_identity_mode_a_missing_owner_500(fake_db):
    with pytest.raises(HTTPException) as ei:
        asyncio.run(chat_mod.resolve_identity(_key(owner_user=""), ""))
    assert ei.value.status_code == 500


def test_identity_mode_b_requires_user(fake_db):
    with pytest.raises(HTTPException) as ei:
        asyncio.run(chat_mod.resolve_identity(_key(map_users=True), ""))
    assert ei.value.status_code == 400


def test_identity_mode_b_existing_binding(fake_db, monkeypatch):
    binding = types.SimpleNamespace(user_id="7")
    user = types.SimpleNamespace(username="coapisapi_cust1")
    fake_db["session"] = _FakeSession(binding=binding, user=user)
    monkeypatch.setattr(chat_mod, "_user_row", lambda u: user if u == "coapisapi_cust1" else None)
    username, _ = asyncio.run(chat_mod.resolve_identity(_key(map_users=True), "cust1"))
    assert username == "coapisapi_cust1"


def test_identity_mode_b_creates_and_binds(fake_db, monkeypatch):
    fake_db["session"] = _FakeSession(binding=None, user=None)
    created = []
    monkeypatch.setattr(chat_mod, "_user_row", lambda u: None)
    monkeypatch.setattr(
        chat_mod, "_ensure_local_user",
        lambda u, dn: created.append(u) or True,
    )
    # _user_row 第二次调用（绑定写入前）返回已建用户
    seq = [None, types.SimpleNamespace(id="9", username="coapisapi_cust2")]
    monkeypatch.setattr(chat_mod, "_user_row", lambda u: seq.pop(0) if seq else None)
    username, _ = asyncio.run(chat_mod.resolve_identity(_key(map_users=True), "cust2"))
    assert created == ["coapisapi_cust2"]
    assert username == "coapisapi_cust2"
    assert fake_db["session"].added  # 绑定行已写入


# ── 会话归属 ────────────────────────────────────────────────────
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
def fake_scene(monkeypatch):
    """build_snapshot 返回最小可用快照（场景锁定必须落 ChatSpec.scene_config）."""
    from coapis.app.routers import scenes as scenes_mod

    monkeypatch.setattr(
        scenes_mod,
        "get_scene_service",
        lambda: types.SimpleNamespace(
            get_scene=lambda sid: types.SimpleNamespace(status="active"),
            build_snapshot=lambda sid: {
                "name": "OA",
                "system_prompt": "sp",
                "skills": [],
                "scene_id": sid,
            }
        ),
    )


def test_resolve_session_creates_new(fake_scene):
    cm = _FakeCM()
    chat_id, session_id, is_new = asyncio.run(
        chat_mod.resolve_session(_fake_request(cm), _key(), "svc_oa", "")
    )
    assert is_new is True
    assert len(cm.created) == 1
    assert cm.created[0].channel == "coapisapi"
    assert cm.created[0].meta["coapis_api_key_id"] == "k1"
    assert cm.created[0].scene_config["name"] == "OA"  # 场景锁定落快照
    assert session_id == "coapisapi:k1"


def test_resolve_session_missing_scene_404(monkeypatch):
    from coapis.app.routers import scenes as scenes_mod

    monkeypatch.setattr(
        scenes_mod,
        "get_scene_service",
        lambda: types.SimpleNamespace(
            get_scene=lambda sid: None,
            build_snapshot=lambda sid: None,
        ),
    )
    cm = _FakeCM()
    with pytest.raises(HTTPException) as ei:
        asyncio.run(
            chat_mod.resolve_session(_fake_request(cm), _key(), "svc_oa", "")
        )
    assert ei.value.status_code == 404


def test_resolve_session_map_users_scoped(fake_scene):
    cm = _FakeCM()
    _, session_id, _ = asyncio.run(
        chat_mod.resolve_session(
            _fake_request(cm), _key(map_users=True), "coapisapi_cust1", "")
    )
    assert session_id == "coapisapi:k1:coapisapi_cust1"


def test_resolve_session_foreign_404():
    foreign = types.SimpleNamespace(id="c9", meta={"coapis_api_key_id": "OTHER"})
    cm = _FakeCM(chats={"c9": foreign})
    with pytest.raises(HTTPException) as ei:
        asyncio.run(
            chat_mod.resolve_session(_fake_request(cm), _key(), "svc_oa", "c9")
        )
    assert ei.value.status_code == 404  # 不泄漏存在性


def test_resolve_session_missing_404():
    cm = _FakeCM()
    with pytest.raises(HTTPException) as ei:
        asyncio.run(
            chat_mod.resolve_session(_fake_request(cm), _key(), "svc_oa", "nope")
        )
    assert ei.value.status_code == 404


def test_resolve_session_own_ok(fake_scene):
    own = types.SimpleNamespace(id="c1", meta={"coapis_api_key_id": "k1"})
    cm = _FakeCM(chats={"c1": own})
    chat_id, _, _ = asyncio.run(
        chat_mod.resolve_session(_fake_request(cm), _key(), "svc_oa", "c1")
    )
    assert chat_id == "c1"


# ── 限流 ────────────────────────────────────────────────────────
def test_rate_limit_429():
    deps_mod.reset_rate_limits()
    k = _key(rate_limit_per_min=2)
    deps_mod.check_rate_limit(k)
    deps_mod.check_rate_limit(k)
    with pytest.raises(HTTPException) as ei:
        deps_mod.check_rate_limit(k)
    assert ei.value.status_code == 429
    assert ei.value.detail["error"]["code"] == "rate_limit_exceeded"
    deps_mod.reset_rate_limits()


def test_rate_limit_unlimited():
    deps_mod.reset_rate_limits()
    for _ in range(50):
        deps_mod.check_rate_limit(_key(rate_limit_per_min=None))
    deps_mod.reset_rate_limits()


# ── 配额 ────────────────────────────────────────────────────────
def _quota_factory(rows):
    class _S:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def query(self, *a, **k):
            return self

        def filter(self, *a, **k):
            return self

        def all(self):
            return rows

    # get_session_factory() 的契约是返回 sessionmaker（可调用）→ 这里返回类本身
    return lambda: _S


def test_quota_exceeded_402(monkeypatch):
    monkeypatch.setattr(chat_mod, "get_session_factory", _quota_factory([(60, 60)]))
    with pytest.raises(HTTPException) as ei:
        chat_mod.check_monthly_quota(_key(token_quota_monthly=100), "svc_oa")
    assert ei.value.status_code == 402
    assert ei.value.detail["error"]["code"] == "quota_exceeded"


def test_quota_within_passes(monkeypatch):
    monkeypatch.setattr(chat_mod, "get_session_factory", _quota_factory([(10, 10)]))
    chat_mod.check_monthly_quota(_key(token_quota_monthly=100), "svc_oa")


def test_quota_none_passes(monkeypatch):
    monkeypatch.setattr(chat_mod, "get_session_factory", _quota_factory([(99999, 0)]))
    chat_mod.check_monthly_quota(_key(token_quota_monthly=None), "svc_oa")


# ── SSE 转译 ────────────────────────────────────────────────────
def _sse_lines(*events):
    import json as _json

    async def gen():
        for e in events:
            yield ("data: " + _json.dumps(e, ensure_ascii=False) + "\n\n").encode()

    return gen()


def test_translate_sse_filters_reasoning():
    events = [
        {"object": "message", "id": "m1", "type": "message"},
        {"object": "content", "msg_id": "m1", "type": "text", "text": "你"},
        {"object": "content", "msg_id": "m1", "type": "text", "text": "好"},
        {"object": "message", "id": "m2", "type": "reasoning"},
        {"object": "content", "msg_id": "m2", "type": "text", "text": "内部思考"},
    ]
    out = asyncio.run(
        _collect(chat_mod._translate_sse(_sse_lines(*events), "c1"))
    )
    joined = _chunks_text(out)
    assert "你好" in joined
    assert "内部思考" not in joined
    assert '"finish_reason": "stop"' in "".join(out)
    assert "[DONE]" in "".join(out)


def _chunks_text(lines):
    """把 OpenAI chunk 流解析回纯文本（分片 JSON 不能直接子串匹配）。"""
    import json as _json

    texts = []
    for line in lines:
        if line.startswith("data: ") and "[DONE]" not in line:
            payload = _json.loads(line[len("data:"):])
            d = payload["choices"][0]["delta"]
            if d.get("content"):
                texts.append(d["content"])
    return "".join(texts)


def test_translate_sse_aggregates_full_text():
    events = [
        {"object": "message", "id": "m1", "type": "message"},
        {"object": "content", "msg_id": "m1", "type": "text", "text": "a"},
        {"object": "content", "msg_id": "m1", "type": "text", "text": "b"},
    ]

    async def run():
        chunks = []
        async for line in chat_mod._translate_sse(_sse_lines(*events), "c1"):
            chunks.append(line)
        return chunks

    out = asyncio.run(run())
    import json as _json

    texts = []
    for line in out:
        if line.startswith("data: ") and "[DONE]" not in line:
            payload = _json.loads(line[len("data:"):])
            d = payload["choices"][0]["delta"]
            if "content" in d:
                texts.append(d["content"])
    assert "".join(texts) == "ab"


async def _collect(gen):
    out = []
    async for x in gen:
        out.append(x)
    return out


# ── 非流式聚合 ──────────────────────────────────────────────────
def test_aggregate_non_stream_dict(monkeypatch):
    monkeypatch.setattr(chat_mod, "_query_usage", lambda cid: {"total_tokens": 5})
    text, usage = asyncio.run(
        chat_mod._aggregate_non_stream({"choices": [{"message": {"content": "hi"}}]}, "c1")
    )
    assert text == "hi"
    assert usage["total_tokens"] == 5