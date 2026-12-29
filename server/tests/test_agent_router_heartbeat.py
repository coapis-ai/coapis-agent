"""SSE 保活帧契约（2026-12-29 审计 #14 / B 案：runner 静默期心跳）。

动机：工具长静默 > nginx proxy_read_timeout(300s) 时连接被掐、用户侧气泡
卡死。心跳帧复用前端 responseParser 已认可的 heartbeat 形状，前端零改动。
"""
import asyncio

import pytest

from coapis.app.runner.agent_router import (
    _heartbeat_payload,
    _heartbeat_seconds,
    _sse_with_heartbeat,
)


async def test_heartbeat_during_silence():
    """静默 0.45s、间隔 0.1s → 至少 2 个心跳帧，真实载荷最后原样到。"""

    async def slow():
        await asyncio.sleep(0.45)
        yield {"object": "message", "type": "text", "delta": "hi"}

    frames = [f async for f in _sse_with_heartbeat(slow(), 0.1)]
    heartbeats = [f for f in frames if f.get("type") == "heartbeat"]
    assert len(heartbeats) >= 2
    assert frames[-1]["delta"] == "hi"


async def test_no_heartbeat_when_stream_active():
    async def fast():
        yield {"object": "message", "delta": "a"}
        yield {"object": "message", "delta": "b"}

    frames = [f async for f in _sse_with_heartbeat(fast(), 5.0)]
    assert frames == [
        {"object": "message", "delta": "a"},
        {"object": "message", "delta": "b"},
    ]


async def test_exception_passthrough():
    """上游异常必须透传，不能被心跳循环吞掉终帧语义。"""

    async def boom():
        yield {"object": "message"}
        raise RuntimeError("stream died")

    with pytest.raises(RuntimeError):
        [f async for f in _sse_with_heartbeat(boom(), 5.0)]


def test_heartbeat_shape_matches_frontend_contract():
    """形状与 index.tsx responseParser 跨会话过滤帧返回的契约逐字一致。"""
    assert _heartbeat_payload() == {
        "object": "message",
        "type": "heartbeat",
        "status": "completed",
    }


def test_heartbeat_seconds_env(monkeypatch):
    assert _heartbeat_seconds() == 15.0
    monkeypatch.setenv("COAPIS_SSE_HEARTBEAT_SECONDS", "3")
    assert _heartbeat_seconds() == 3.0
    monkeypatch.setenv("COAPIS_SSE_HEARTBEAT_SECONDS", "abc")
    assert _heartbeat_seconds() == 15.0
    monkeypatch.setenv("COAPIS_SSE_HEARTBEAT_SECONDS", "0")
    assert _heartbeat_seconds() == 15.0