# -*- coding: utf-8 -*-
"""wave-2 审计修复契约测试（W2-1/W2-2/W2-3/W2-4，2026-12-29）。

每一条断言对应一个实测过的缺陷面：

* W2-3 路径尺子：10 个工具文件的绝对路径直通收口到 ``_path_scope``；
  无用户上下文（单测/服务端内部轨）保持 legacy 宽容；
* W2-1 SSE 保活：共享泵在静默期注入 keep-alive；console 流与外部 API
  翻译层都带保活（外部 API 以 SSE 注释行透传）；
* W2-2 wire 状态机：heartbeat 字典帧在入口被跳过，不产出 wire 帧；
* W2-4 沙箱 fail-closed：沙箱缺席时变更类工具被拒、只读类放行。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from coapis.app.sse_keepalive import (
    aiter_with_keepalive,
    heartbeat_payload,
    heartbeat_sse_line,
)


# ─────────────────────────── W2-3 路径尺子 ───────────────────────────


@pytest.fixture
def scoped_ws(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    (ws / "files").mkdir(parents=True)
    monkeypatch.setattr(
        "coapis.config.context.get_current_workspace_dir", lambda: str(ws)
    )
    monkeypatch.setattr("coapis.config.context.get_current_folder_ref", lambda: None)
    return ws


@pytest.fixture(autouse=True)
def _restore_tool_registry():
    """Importing a low-frequency tool module registers it into the global
    registry at import time (``@register_tool``); restore the registry so
    later tests (e.g. unit/test_tool_groups coverage) see the pre-import
    state instead of our pollution."""
    from coapis.agents.tools import registry as _reg

    before = dict(_reg._registry)
    yield
    _reg._registry.clear()
    _reg._registry.update(before)


def test_path_denied_outside_roots(scoped_ws):
    from coapis.agents.tools._path_scope import path_denied

    assert path_denied("/etc/passwd") is True
    assert path_denied(str(scoped_ws / "files" / "a.txt")) is False


def test_path_denied_lenient_without_context(monkeypatch):
    from coapis.agents.tools._path_scope import path_denied

    monkeypatch.setattr(
        "coapis.config.context.get_current_workspace_dir", lambda: None
    )
    monkeypatch.setattr("coapis.config.context.get_current_folder_ref", lambda: None)
    assert path_denied("/etc/passwd") is False


def test_path_denied_relative_never_denied(scoped_ws):
    from coapis.agents.tools._path_scope import path_denied

    assert path_denied("files/a.txt") is False


def test_file_io_read_raises_on_outside_absolute(scoped_ws):
    from coapis.agents.tools import file_io

    with pytest.raises(ValueError):
        file_io._resolve_file_path("/etc/passwd")
    inside = scoped_ws / "files" / "r.txt"
    assert file_io._resolve_file_path(str(inside)) == str(inside)


def test_file_io_write_raises_on_outside_absolute(scoped_ws):
    from coapis.agents.tools import file_io

    with pytest.raises(ValueError):
        asyncio.run(file_io._resolve_write_path("/etc/passwd"))
    inside = scoped_ws / "files" / "w.txt"
    assert asyncio.run(file_io._resolve_write_path(str(inside))) == str(inside)


def test_browser_output_path_clamped(scoped_ws, monkeypatch):
    from coapis.agents.tools import browser_control

    monkeypatch.setattr(
        browser_control, "get_current_workspace_dir", lambda: scoped_ws
    )
    out = browser_control._resolve_output_path("/tmp/evil.png")
    assert out == str(scoped_ws / "files" / "browser" / "evil.png")


# ─────────────────────────── W2-1 SSE 保活 ───────────────────────────


def test_keepalive_inserted_when_silent():
    async def source():
        await asyncio.sleep(0.3)
        yield "real"

    async def run():
        return [
            item
            async for item in aiter_with_keepalive(
                source(), lambda: "KA", seconds=0.05
            )
        ]

    items = asyncio.run(run())
    assert items[0] == "KA"
    assert items[-1] == "real"


def test_keepalive_disabled_passthrough():
    async def source():
        yield "a"
        yield "b"

    async def run():
        return [item async for item in aiter_with_keepalive(source(), lambda: "KA", 0)]

    assert asyncio.run(run()) == ["a", "b"]


def test_heartbeat_line_shape():
    line = heartbeat_sse_line()
    assert line.startswith("data: ")
    payload = json.loads(line[len("data:"):].strip())
    assert payload == heartbeat_payload()
    assert payload["type"] == "heartbeat"


def test_agent_router_keeps_legacy_names():
    import coapis.app.runner.agent_router as ar

    for name in ("_sse_with_heartbeat", "_heartbeat_seconds", "_heartbeat_payload"):
        assert hasattr(ar, name), name


def test_translate_sse_passes_heartbeat_comment():
    from coapis.app.coapis_api.chat import _translate_sse

    async def raw():
        yield 'data: {"object":"message","id":"m1","type":"heartbeat","status":"completed"}\n\n'
        yield 'data: {"object":"content","msg_id":"m1","type":"text","text":"hi"}\n\n'

    async def run():
        return [chunk async for chunk in _translate_sse(raw(), "chat1")]

    chunks = asyncio.run(run())
    assert any(": heartbeat" in c for c in chunks)
    assert any("hi" in c for c in chunks)


# ─────────────────────────── W2-2 wire 入口跳保活 ───────────────────────────


def test_wire_stream_skips_heartbeat_dict():
    from coapis.app.runner.wire_stream import adapt_stream_to_wire_events

    async def source():
        yield {"object": "message", "type": "heartbeat", "status": "completed"}

    async def run():
        return [ev async for ev in adapt_stream_to_wire_events(source())]

    assert asyncio.run(run()) == []


# ─────────────────────────── W2-4 沙箱 fail-closed ───────────────────────────


def test_tool_sandbox_refusal_gate():
    from coapis.agents.core import tool_sandbox_refusal

    assert tool_sandbox_refusal("execute_shell_command", False) is not None
    assert tool_sandbox_refusal("write_file", False) is not None
    assert tool_sandbox_refusal("edit_file", False) is not None
    assert tool_sandbox_refusal("read_file", False) is None
    assert tool_sandbox_refusal("execute_shell_command", True) is None