# -*- coding: utf-8 -*-
"""回归测试：v1 流消费循环跳过 2.x 末尾 is_last 全量快照（2026-12-23）.

实锤缺陷（聊天全面验证 SSE 探针）：2.x 原生流契约为「增量 chunk
(is_last=False) + 末尾一条 is_last=True 全量快照」；v1 `_reasoning` /
`_summarizing` 的 ``msg.content = chunk.content`` 覆写式 print 会把快照
当最新状态再推一次，下游 diff 泵把全量 reasoning 当 delta 重发——
用户侧思考过程重复两份。

修复：循环内 ``if chunk.is_last and msg.content: break``（msg 仍空时
照常 print，防极端兜底流丢全部内容）。
"""
from __future__ import annotations

import asyncio
from copy import deepcopy

import pytest

from agentscope.message import Msg, ThinkingBlock, TextBlock
from agentscope.model import ChatResponse

from coapis.compat._v1_impl import v1_react_agent as vra


class _FakeModel:
    stream = True

    def __init__(self, chunks):
        self._chunks = chunks

    async def __call__(self, prompt, tools=None, tool_choice=None):
        async def gen():
            for c in self._chunks:
                yield c

        return gen()


class _FakeMemory:
    def __init__(self):
        self.added = []

    async def get_memory(self, exclude_mark=None):
        return []

    async def delete_by_mark(self, mark):
        return None

    async def add(self, msg, marks=None):
        self.added.append(msg)


def _chunks_with_snapshot():
    return [
        ChatResponse(
            content=[ThinkingBlock(type="thinking", thinking="用户", id="t1")],
            is_last=False, id="c1",
        ),
        ChatResponse(
            content=[ThinkingBlock(
                type="thinking", thinking="用户要求回答", id="t1")],
            is_last=False, id="c1",
        ),
        # 2.x __call__ 契约的末尾全量快照
        ChatResponse(
            content=[
                ThinkingBlock(
                    type="thinking",
                    thinking="用户要求回答 1+1", id="t1"),
                TextBlock(type="text", text="2", id="x1"),
            ],
            is_last=True, id="c1",
        ),
    ]


def _make_agent(model):
    """构造驱动真 _reasoning 的最小 fake self。

    AgentMeta 元类给 _reasoning 包了 hook 校验 wrapper，__new__ 实例
    过不了 hook 检查——取 __wrapped__ 原函数 + SimpleNamespace 直调。
    """
    from types import SimpleNamespace

    printed = []

    async def _print(msg, last=False, speech=None):
        printed.append((deepcopy(msg.content), last))

    agent = SimpleNamespace(
        name="tester",
        sys_prompt="sys",
        plan_notebook=None,
        print_hint_msg=False,
        formatter=None,
        memory=_FakeMemory(),
        compression_config=None,
        model=model,
        toolkit=type("TK", (), {"get_json_schemas": lambda self: []})(),
        tts_model=None,
        print=_print,
    )
    return agent, printed


def _raw_reasoning():
    fn = vra.ReActAgent._reasoning
    return getattr(fn, "__wrapped__", fn)


@pytest.mark.asyncio
async def test_reasoning_skips_final_snapshot(monkeypatch):
    async def _identity_model_input(formatter, msgs):
        return msgs

    monkeypatch.setattr(vra, "model_input_for", _identity_model_input)

    agent, printed = _make_agent(_FakeModel(_chunks_with_snapshot()))
    msg = await _raw_reasoning()(agent)

    # 末尾快照的独有内容不得出现（否则 diff 泵会重发全量）
    all_text = "".join(
        str(getattr(b, "thinking", None) or getattr(b, "text", None) or "")
        for content, _ in printed
        for b in content
    )
    assert "1+1" not in all_text, (
        f"is_last 快照漏进 print 序列: {all_text!r}"
    )
    # 增量内容完整保留
    assert "用户要求回答" in all_text
    # 收尾 print(last=True) 恰好一次
    assert [last for _, last in printed].count(True) == 1


@pytest.mark.asyncio
async def test_reasoning_empty_stream_still_prints_snapshot(monkeypatch):
    """极端兜底：增量全空时 is_last 快照仍须 print（不丢全部内容）。"""
    async def _identity_model_input(formatter, msgs):
        return msgs

    monkeypatch.setattr(vra, "model_input_for", _identity_model_input)

    only_snapshot = [
        ChatResponse(
            content=[TextBlock(type="text", text="仅有快照", id="x1")],
            is_last=True, id="c1",
        ),
    ]
    agent, printed = _make_agent(_FakeModel(only_snapshot))
    await _raw_reasoning()(agent)

    all_text = "".join(
        str(getattr(b, "text", None) or "")
        for content, _ in printed
        for b in content
    )
    assert "仅有快照" in all_text


@pytest.mark.asyncio
async def test_reasoning_normal_stream_untouched(monkeypatch):
    """无快照流（v1 旧协议）：行为与修复前一致。"""
    async def _identity_model_input(formatter, msgs):
        return msgs

    monkeypatch.setattr(vra, "model_input_for", _identity_model_input)

    no_snapshot = [
        ChatResponse(
            content=[TextBlock(type="text", text="你好", id="x1")],
            is_last=False, id="c1",
        ),
        ChatResponse(
            content=[TextBlock(type="text", text="你好，世界", id="x1")],
            is_last=False, id="c1",
        ),
    ]
    agent, printed = _make_agent(_FakeModel(no_snapshot))
    await _raw_reasoning()(agent)

    assert len(printed) == 3  # 两增量 + 收尾 last=True
    assert printed[-1][1] is True