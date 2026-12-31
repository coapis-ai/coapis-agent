# -*- coding: utf-8 -*-
"""Durable console push store regression tests (2026-12-31).

Locks the fixes for the "cron result lost" bug:
  * messages survive process restarts (disk-backed outbox);
  * messages older than the old 60s window are still deliverable;
  * 7-day retention GC and the 500-message cap still apply;
  * take() stays destructive and session-isolated.

Every symbol here was grepped against the real module before writing
(console_push_store: append/take/take_all/get_recent/_list/_MAX_MESSAGES).
"""
from __future__ import annotations

import importlib
import json
import time

import pytest

from coapis.app import console_push_store as store


@pytest.fixture()
def store_mod(tmp_path, monkeypatch):
    """Reload the module against a temp outbox file with a clean state."""
    monkeypatch.setenv(
        "COAPIS_CONSOLE_PUSH_STORE", str(tmp_path / "push_outbox.json")
    )
    mod = importlib.reload(store)
    yield mod
    monkeypatch.undo()
    importlib.reload(store)


@pytest.mark.asyncio
async def test_append_persists_to_disk(store_mod, tmp_path):
    await store_mod.append("console:admin", "hello")
    data = json.loads((tmp_path / "push_outbox.json").read_text(encoding="utf-8"))
    assert len(data["messages"]) == 1
    assert data["messages"][0]["text"] == "hello"
    assert data["messages"][0]["session_id"] == "console:admin"


@pytest.mark.asyncio
async def test_message_survives_reload(store_mod):
    """Simulates a process restart: the outbox file is the source of truth."""
    await store_mod.append("console:admin", "before-restart")
    importlib.reload(store_mod)
    msgs = await store_mod.take("console:admin")
    assert [m["text"] for m in msgs] == ["before-restart"]


@pytest.mark.asyncio
async def test_old_message_still_delivered(store_mod, tmp_path):
    """Regression lock: the old store dropped anything past 60s, so cron
    results pushed while nobody had the console open were silently lost."""
    path = tmp_path / "push_outbox.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "messages": [
                    {
                        "id": "old-1",
                        "text": "stale-but-pending",
                        "sticky": False,
                        "ts": time.time() - 3600,
                        "session_id": "console:admin",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    importlib.reload(store_mod)
    msgs = await store_mod.take("console:admin")
    assert [m["text"] for m in msgs] == ["stale-but-pending"]


@pytest.mark.asyncio
async def test_retention_gc_drops_ancient(store_mod, tmp_path):
    path = tmp_path / "push_outbox.json"
    eight_days = 8 * 24 * 3600
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "messages": [
                    {
                        "id": "ancient",
                        "text": "gc-me",
                        "sticky": False,
                        "ts": time.time() - eight_days,
                        "session_id": "console:admin",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    importlib.reload(store_mod)
    assert await store_mod.take("console:admin") == []


@pytest.mark.asyncio
async def test_take_is_destructive(store_mod):
    await store_mod.append("s1", "m1")
    first = await store_mod.take("s1")
    assert len(first) == 1
    assert await store_mod.take("s1") == []


@pytest.mark.asyncio
async def test_session_isolation(store_mod):
    await store_mod.append("s1", "for-one")
    await store_mod.append("s2", "for-two")
    msgs = await store_mod.take("s1")
    assert [m["text"] for m in msgs] == ["for-one"]
    msgs = await store_mod.take("s2")
    assert [m["text"] for m in msgs] == ["for-two"]


@pytest.mark.asyncio
async def test_count_cap(store_mod):
    for i in range(store_mod._MAX_MESSAGES + 5):
        await store_mod.append("s1", f"m{i}")
    assert len(store_mod._list) == store_mod._MAX_MESSAGES


@pytest.mark.asyncio
async def test_get_recent_non_destructive(store_mod):
    await store_mod.append("s1", "peek")
    recent = await store_mod.get_recent()
    assert [m["text"] for m in recent] == ["peek"]
    taken = await store_mod.take("s1")
    assert [m["text"] for m in taken] == ["peek"]


@pytest.mark.asyncio
async def test_take_all_consumes_everything(store_mod):
    await store_mod.append("s1", "a")
    await store_mod.append("s2", "b")
    msgs = await store_mod.take_all()
    assert {m["text"] for m in msgs} == {"a", "b"}
    assert await store_mod.take_all() == []