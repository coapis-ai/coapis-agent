# -*- coding: utf-8 -*-
"""Ownership gate + paced delivery for GET /console/push-messages.

Regression tests for the 2026-12-31 security/loss review:
  * P1-2: the client-supplied session_id is only honored after an
    ownership check (own console handle / own chat session / admin);
    foreign or unknown sessions fail closed for BOTH approvals and
    session-scoped messages.
  * P1-1: take(limit=...) drains a flooded outbox gradually (oldest
    first, remainder stays queued); the endpoint passes the env-configured
    cap (COAPIS_CONSOLE_PUSH_DELIVER_LIMIT, default 8) on every poll.

Every symbol here was grepped against the real modules before writing:
console._push_session_owned_by / console.get_push_messages /
console_push_store.take(limit=) / deliver_limit / DELIVER_LIMIT_ENV /
chats._find_chat_across_managers / chats._get_current_user.
"""
from __future__ import annotations

import importlib

import pytest

from coapis.app import console_push_store as store
from coapis.app.routers import chats as chats_router
from coapis.app.routers import console as console_router


class _FakeState:
    def __init__(self, username, role="user"):
        self.username = username
        self.role = role


class _AppState:
    multi_agent_manager = None


class _FakeApp:
    def __init__(self):
        self.state = _AppState()


class _FakeRequest:
    """Minimal Request stand-in: the endpoint only reads .state/.app."""

    def __init__(self, username, role="user"):
        self.state = _FakeState(username, role)
        self.app = _FakeApp()


class _FakeSpec:
    def __init__(self, chat_id):
        self.id = chat_id


class _FakePending:
    """Minimal stand-in for approvals.service.PendingApproval (dataclass,
    attribute access only — it has no .get())."""

    def __init__(self, session_id, request_id="r" * 32):
        self.request_id = request_id
        self.session_id = session_id
        self.root_session_id = session_id
        self.user_id = "bob"
        self.channel = "console"
        self.agent_id = "default"
        self.tool_name = "dangerous_tool"
        self.created_at = 0.0
        self.timeout_seconds = 300.0
        self.status = "pending"
        self.resolved_at = None
        self.result_summary = ""
        self.findings_count = 0
        self.severity = "high"
        self.extra = {}
        self.owner_user_id = "bob"


class _FakeApprovalService:
    def __init__(self, pendings_by_session=None):
        self._pendings = pendings_by_session or {}

    async def get_all_pending_by_session(self, session_id):
        if session_id is None:
            return [p for ps in self._pendings.values() for p in ps]
        return list(self._pendings.get(session_id, []))

    async def list_pending_by_session(self, session_id, **kwargs):
        return list(self._pendings.get(session_id, []))

    async def get_pending_by_root_session(self, session_id):
        return list(self._pendings.get(session_id, []))


@pytest.fixture()
def store_mod(tmp_path, monkeypatch):
    """Reload the push store against a temp outbox file (same pattern as
    test_console_push_store.py) so endpoint tests never touch the real
    SYSTEM_DIR store."""
    monkeypatch.setenv(
        "COAPIS_CONSOLE_PUSH_STORE", str(tmp_path / "push_outbox.json")
    )
    mod = importlib.reload(store)
    yield mod
    monkeypatch.undo()
    importlib.reload(store)


@pytest.fixture()
def no_chat_lookup(monkeypatch):
    """Chat lookup finds nothing (endpoint tests that stay on console
    handles never need a chat manager)."""

    async def _none(request, chat_id, username):
        return None, None

    monkeypatch.setattr(chats_router, "_find_chat_across_managers", _none)


@pytest.fixture()
def empty_approvals(monkeypatch):
    monkeypatch.setattr(
        "coapis.app.approvals.get_approval_service",
        lambda: _FakeApprovalService(),
    )


# ------------------------------------------------------------------ gate


@pytest.mark.asyncio
async def test_gate_own_console_handle(monkeypatch):
    async def _boom(request, chat_id, username):
        raise AssertionError("chat lookup must not run for console handle")

    monkeypatch.setattr(chats_router, "_find_chat_across_managers", _boom)
    ok = await console_router._push_session_owned_by(
        _FakeRequest("alice"), "alice", "console:alice", False
    )
    assert ok is True


@pytest.mark.asyncio
async def test_gate_foreign_console_handle_rejected():
    ok = await console_router._push_session_owned_by(
        _FakeRequest("alice"), "alice", "console:bob", False
    )
    assert ok is False


@pytest.mark.asyncio
async def test_gate_own_chat_session(monkeypatch):
    async def _lookup(request, chat_id, username):
        assert username == "alice"
        return _FakeSpec(chat_id), object()

    monkeypatch.setattr(chats_router, "_find_chat_across_managers", _lookup)
    ok = await console_router._push_session_owned_by(
        _FakeRequest("alice"), "alice", "uuid-1", False
    )
    assert ok is True


@pytest.mark.asyncio
async def test_gate_chat_id_mismatch_fails_closed(monkeypatch):
    # chats.py documents a routing quirk where a lookup can return a
    # different spec; only an exact id match may prove ownership.
    async def _lookup(request, chat_id, username):
        return _FakeSpec("some-other-id"), object()

    monkeypatch.setattr(chats_router, "_find_chat_across_managers", _lookup)
    ok = await console_router._push_session_owned_by(
        _FakeRequest("alice"), "alice", "uuid-1", False
    )
    assert ok is False


@pytest.mark.asyncio
async def test_gate_unknown_session_fails_closed(monkeypatch):
    async def _lookup(request, chat_id, username):
        return None, None

    monkeypatch.setattr(chats_router, "_find_chat_across_managers", _lookup)
    ok = await console_router._push_session_owned_by(
        _FakeRequest("alice"), "alice", "uuid-1", False
    )
    assert ok is False


@pytest.mark.asyncio
async def test_gate_lookup_error_fails_closed(monkeypatch):
    async def _lookup(request, chat_id, username):
        raise RuntimeError("manager down")

    monkeypatch.setattr(chats_router, "_find_chat_across_managers", _lookup)
    ok = await console_router._push_session_owned_by(
        _FakeRequest("alice"), "alice", "uuid-1", False
    )
    assert ok is False


@pytest.mark.asyncio
async def test_gate_admin_any_session():
    ok = await console_router._push_session_owned_by(
        _FakeRequest("root", role="admin"), "root", "console:bob", True
    )
    assert ok is True


@pytest.mark.asyncio
async def test_gate_anonymous_rejected():
    ok = await console_router._push_session_owned_by(
        _FakeRequest(""), "", "console:bob", False
    )
    assert ok is False


@pytest.mark.asyncio
async def test_gate_empty_session_rejected():
    ok = await console_router._push_session_owned_by(
        _FakeRequest("alice"), "alice", "", False
    )
    assert ok is False


# -------------------------------------------------------------- endpoint


@pytest.mark.asyncio
async def test_endpoint_foreign_session_approvals_not_leaked(
    store_mod, monkeypatch, no_chat_lookup
):
    fake_svc = _FakeApprovalService(
        {"console:bob": [_FakePending("console:bob")]}
    )
    monkeypatch.setattr(
        "coapis.app.approvals.get_approval_service", lambda: fake_svc
    )

    res = await console_router.get_push_messages(
        _FakeRequest("alice"), session_id="console:bob"
    )
    assert res["pending_approvals"] == []


@pytest.mark.asyncio
async def test_endpoint_foreign_session_messages_not_consumed(
    store_mod, no_chat_lookup
):
    await store_mod.append("console:bob", "bob-private")

    res = await console_router.get_push_messages(
        _FakeRequest("alice"), session_id="console:bob"
    )
    assert res["messages"] == []
    # bob's messages must NOT have been consumed by alice's poll
    recent = await store_mod.get_recent()
    assert any(m["text"] == "bob-private" for m in recent)


@pytest.mark.asyncio
async def test_endpoint_rejection_still_delivers_own_console_handle(
    store_mod, no_chat_lookup
):
    await store_mod.append("console:bob", "bob-private")
    await store_mod.append("console:alice", "alice-push")

    res = await console_router.get_push_messages(
        _FakeRequest("alice"), session_id="console:bob"
    )
    # a rejected (foreign/stale) session must not block alice's own
    # console-handle fallback
    assert [m["text"] for m in res["messages"]] == ["alice-push"]
    recent = await store_mod.get_recent()
    assert any(m["text"] == "bob-private" for m in recent)


@pytest.mark.asyncio
async def test_endpoint_owned_console_handle_delivers(store_mod, empty_approvals):
    await store_mod.append("console:alice", "hi-alice")

    res = await console_router.get_push_messages(
        _FakeRequest("alice"), session_id="console:alice"
    )
    assert [m["text"] for m in res["messages"]] == ["hi-alice"]


@pytest.mark.asyncio
async def test_endpoint_admin_reads_any_session(store_mod, empty_approvals):
    await store_mod.append("console:bob", "bob-private")

    res = await console_router.get_push_messages(
        _FakeRequest("root", role="admin"), session_id="console:bob"
    )
    assert [m["text"] for m in res["messages"]] == ["bob-private"]


@pytest.mark.asyncio
async def test_endpoint_caps_delivery_per_poll(store_mod, empty_approvals):
    for i in range(10):
        await store_mod.append("console:alice", f"m{i}")

    res = await console_router.get_push_messages(
        _FakeRequest("alice"), session_id="console:alice"
    )
    # default cap is 4 (= frontend display cap), oldest first; the rest
    # stay queued for subsequent polls
    assert [m["text"] for m in res["messages"]] == [f"m{i}" for i in range(4)]
    recent = await store_mod.get_recent()
    assert sorted(m["text"] for m in recent) == [
        "m4", "m5", "m6", "m7", "m8", "m9",
    ]


# ------------------------------------------------------------ push store


@pytest.mark.asyncio
async def test_take_limit_delivers_oldest_first(store_mod):
    for i in range(10):
        await store_mod.append("s1", f"m{i}")
    first = await store_mod.take("s1", limit=8)
    assert [m["text"] for m in first] == [f"m{i}" for i in range(8)]
    rest = await store_mod.take("s1")
    assert [m["text"] for m in rest] == ["m8", "m9"]


@pytest.mark.asyncio
async def test_take_limit_larger_than_backlog(store_mod):
    await store_mod.append("s1", "only")
    got = await store_mod.take("s1", limit=8)
    assert [m["text"] for m in got] == ["only"]
    assert await store_mod.take("s1") == []


def test_deliver_limit_env(monkeypatch):
    monkeypatch.delenv(store.DELIVER_LIMIT_ENV, raising=False)
    assert store.deliver_limit() == store.DELIVER_LIMIT_DEFAULT == 4
    monkeypatch.setenv(store.DELIVER_LIMIT_ENV, "3")
    assert store.deliver_limit() == 3
    monkeypatch.setenv(store.DELIVER_LIMIT_ENV, "0")
    assert store.deliver_limit() == 4
    monkeypatch.setenv(store.DELIVER_LIMIT_ENV, "-2")
    assert store.deliver_limit() == 4
    monkeypatch.setenv(store.DELIVER_LIMIT_ENV, "abc")
    assert store.deliver_limit() == 4
