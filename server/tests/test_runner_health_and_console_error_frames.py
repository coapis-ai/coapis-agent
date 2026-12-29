# -*- coding: utf-8 -*-
"""2026-12-28 双修复回归测试。

修复 1（主修）：``CoApisRunner._health`` 原为只读 property，与
workspace 懒构建路径 ``runner.py`` 里的 ``r._health = True`` 写入冲突
（AttributeError → 整条 console 流当场死亡、前端白屏）。
修法：补 setter，映射到启动位 ``_started``。

修复 2（accompanying）：console 流崩溃时只发 ``response(failed)`` 终帧，
前端 Builder 累积输出为空且终帧无 chat_id——用户面对白屏（静默死亡）。
修法：错误路径先发与 /clear 确认帧同契约的三帧序列（用户可见错误文本），
终帧与错误帧均注入 ``metadata.chat_id``。
"""
import asyncio
import json
from types import SimpleNamespace

from coapis.app.channels.console.channel import (
    ConsoleChannel,
    _attach_chat_id,
    _error_stream_frames,
)
from coapis.app.runner.base import CoApisRunner
from coapis.app.runner.runner import AgentRunner


class TestHealthSetter:
    def test_setter_maps_to_started(self):
        r = CoApisRunner()
        assert r._health is False
        r._health = True
        assert r._health is True
        assert r._started is True
        r._health = False
        assert r._health is False

    def test_workspace_lazy_build_assignment_does_not_raise(self):
        # 复刻 workspace.py runner property 里曾崩溃的那一行赋值形态
        r = AgentRunner.__new__(AgentRunner)
        r._started = False
        r._health = True  # 修复前：AttributeError: can't set attribute
        assert r._health is True
        assert r._started is True

    def test_agent_runner_inherits_writable_health(self):
        assert isinstance(AgentRunner._health, property)
        assert AgentRunner._health.fset is not None


class TestErrorFrames:
    def test_frames_contract(self):
        frames = [json.loads(s) for s in _error_stream_frames(RuntimeError("boom"))]
        assert len(frames) == 3
        first, delta, last = frames
        assert first["object"] == "message"
        assert first["status"] == "in_progress"
        assert first["role"] == "assistant"
        assert delta["object"] == "content"
        assert delta["delta"] is True
        assert delta["msg_id"] == first["id"]
        assert "boom" in delta["text"]
        assert "本轮处理失败" in delta["text"]
        assert last["object"] == "message"
        assert last["status"] == "completed"
        assert last["content"] == []

    def test_attach_chat_id(self):
        out = json.loads(_attach_chat_id('{"object":"response"}', "chat-1"))
        assert out["metadata"]["chat_id"] == "chat-1"
        # 已有 metadata 保留
        out2 = json.loads(_attach_chat_id('{"metadata":{"k":1}}', "c2"))
        assert out2["metadata"] == {"k": 1, "chat_id": "c2"}
        # metadata 为 null 时替换为 dict
        out3 = json.loads(_attach_chat_id('{"metadata":null}', "c3"))
        assert out3["metadata"]["chat_id"] == "c3"
        # 无 chat_id → 原样返回
        assert _attach_chat_id('{"a":1}', "") == '{"a":1}'
        # 坏 JSON → 原样返回不炸
        assert _attach_chat_id("not-json", "c4") == "not-json"


class TestStreamOneErrorPath:
    def test_error_frames_reach_frontend_with_chat_id(self):
        async def _boom(request):
            raise AttributeError(
                "property '_health' of 'AgentRunner' object has no setter"
            )
            yield  # pragma: no cover

        ch = ConsoleChannel(process=_boom)
        payload = SimpleNamespace(session_id="console:admin:probe", user_id="admin")

        async def collect():
            return [c async for c in ch.stream_one(payload)]

        chunks = asyncio.run(collect())
        assert chunks, "错误路径必须至少产出一帧"
        parsed = [json.loads(c.removeprefix("data: ").strip()) for c in chunks]
        # 每一帧都带 chat_id（多标签页过滤键）
        for p in parsed:
            assert p.get("metadata", {}).get("chat_id") == "console:admin:probe"
        # 有用户可见的错误文本帧
        texts = [p.get("text") for p in parsed if p.get("object") == "content"]
        assert any(t and "本轮处理失败" in t for t in texts)
        # 终帧是 failed response
        assert parsed[-1]["object"] == "response"
        assert parsed[-1]["status"] == "failed"