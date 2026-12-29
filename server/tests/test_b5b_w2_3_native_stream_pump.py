# -*- coding: utf-8 -*-
"""B5b W2.3 §3.1 测试：原生 reply_stream 事件 → v1 msg_queue 契约桥。

验证范围：
  1. V1QueueEventPump：文本/思考累积快照（同 msg.id、cumulative、last 语义）
  2. ToolCallStart/Delta/End → ToolCallBlock 组装 + ModelCallEnd 收尾
  3. ToolResult* → 独立 Msg（block.id 复用 tool_call_id）累积快照
  4. HintBlockEvent → user Msg；ExceedMaxIters/ReplyEnd 悬空累加器收尾
  5. 流末 Msg 作为返回值、不入队（防适配器按新 id 重发全文）
  6. CancelledError 中途抛出 → 悬空累加器收尾 + 异常向上传播
  7. runtime_blocks.block_to_dict：ToolCallBlock → v1 tool_use 形态
     （type 改名 + input JSON 串解析为 dict；非法 JSON 原样保留）
  8. CoApisAgentNative.set_msg_queue_enabled / __call__ v1 契约 API 在位
"""
from __future__ import annotations

import asyncio
import inspect

import pytest

from agentscope.event import (
    ExceedMaxItersEvent,
    HintBlockEvent,
    ModelCallEndEvent,
    ModelCallStartEvent,
    TextBlockDeltaEvent,
    TextBlockEndEvent,
    ThinkingBlockDeltaEvent,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
    ToolResultDataDeltaEvent,
    ToolResultEndEvent,
    ToolResultStartEvent,
    ToolResultTextDeltaEvent,
)
from agentscope.message import Msg, TextBlock, ToolCallBlock
from agentscope.message import ToolResultState

from coapis.agents.native_agent import CoApisAgentNative
from coapis.agents.native_stream_pump import V1QueueEventPump
from coapis.compat.runtime_blocks import block_to_dict, to_runtime_blocks


# ── 事件构造 helper（补齐必填字段）────────────────────────────────────

def _mcs():
    return ModelCallStartEvent(reply_id="r1", model_name="fake/model")


def _mce():
    return ModelCallEndEvent(
        reply_id="r1", input_tokens=1, output_tokens=1,
    )


def _tdelta(text):
    return TextBlockDeltaEvent(reply_id="r1", block_id="b1", delta=text)


def _tend(text):
    return TextBlockEndEvent(reply_id="r1", block_id="b1", text=text)


def _kdelta(text):
    return ThinkingBlockDeltaEvent(reply_id="r1", block_id="b0", delta=text)


def _final_msg(text="你好"):
    return Msg(name="Friday", content=[TextBlock(type="text", text=text)],
               role="assistant", id="final-reply-id")


async def _run_pump(events, final=None):
    """喂事件流给泵，返回 (queue_items, returned_msg)。"""
    queue: asyncio.Queue = asyncio.Queue()
    pump = V1QueueEventPump(agent_name="Friday", queue=queue)

    async def stream():
        for evt in events:
            yield evt
        if final is not None:
            yield final

    returned = await pump.run(stream())
    items = []
    while not queue.empty():
        items.append(queue.get_nowait())
    return items, returned


def _texts(item):
    msg, last, _ = item
    return [b.text for b in msg.content if getattr(b, "type", "") == "text"]


# ── 1. 文本累积快照 ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_文本增量_累积快照同id且末包收尾():
    items, returned = await _run_pump(
        [_mcs(), _tdelta("你"), _tdelta("好"), _tend("你好"), _mce()],
        final=_final_msg(),
    )
    # 2 delta + 1 end 校准 + 1 ModelCallEnd 收尾 = 4 包；final Msg 不入队
    assert len(items) == 4
    ids = {m.id for m, _, _ in items}
    assert len(ids) == 1, "同一推理轮的快照必须共享 msg.id（适配器按 id 求增量）"
    # cumulative 语义：每包文本是全文快照
    assert _texts(items[0]) == ["你"]
    assert _texts(items[1]) == ["你好"]
    assert _texts(items[2]) == ["你好"]
    # last 语义：仅收尾包为 True
    assert [last for _, last, _ in items] == [False, False, False, True]
    assert returned.id == "final-reply-id"


@pytest.mark.asyncio
async def test_final消息不入队():
    items, returned = await _run_pump([_mcs(), _tdelta("x"), _mce()],
                                      final=_final_msg("x"))
    assert all(m.id != "final-reply-id" for m, _, _ in items)
    assert returned is not None


# ── 2. thinking 与块顺序 ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_thinking先于text且收尾包块序完整():
    items, _ = await _run_pump(
        [_mcs(), _kdelta("想"), _kdelta("象"), _tdelta("答"), _mce()],
        final=_final_msg("答"),
    )
    last_msg = items[-1][0]
    types = [getattr(b, "type", "") for b in last_msg.content]
    assert types == ["thinking", "text"]
    assert last_msg.content[0].thinking == "想象"
    assert last_msg.content[1].text == "答"


# ── 3. tool_call 组装 ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_tool_call分片组装为完整块():
    events = [
        _mcs(),
        _tdelta("调用"),
        ToolCallStartEvent(reply_id="r1", tool_call_id="c1",
                           tool_call_name="my_search"),
        ToolCallDeltaEvent(reply_id="r1", tool_call_id="c1", delta='{"q":'),
        ToolCallDeltaEvent(reply_id="r1", tool_call_id="c1", delta='"x"}'),
        ToolCallEndEvent(reply_id="r1", tool_call_id="c1"),
        _mce(),
    ]
    items, _ = await _run_pump(events, final=_final_msg("调用"))
    last_msg = items[-1][0]
    calls = [b for b in last_msg.content
             if getattr(b, "type", "") == "tool_call"]
    assert len(calls) == 1
    assert calls[0].name == "my_search"
    assert calls[0].id == "c1"
    import json
    assert json.loads(calls[0].input) == {"q": "x"}


# ── 4. tool_result 独立 Msg ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_tool_result独立msg累积且关联call_id():
    events = [
        ToolResultStartEvent(reply_id="r1", tool_call_id="c1",
                             tool_call_name="my_search"),
        ToolResultTextDeltaEvent(reply_id="r1", tool_call_id="c1", delta="结"),
        ToolResultTextDeltaEvent(reply_id="r1", tool_call_id="c1", delta="果"),
        ToolResultEndEvent(reply_id="r1", tool_call_id="c1",
                           state=ToolResultState.SUCCESS),
    ]
    items, _ = await _run_pump(events, final=_final_msg())
    # start 空快照 + 2 增量 + end 收尾 = 4 包（对齐 v1：tool_res_msg
    # 初始化 output=[] 即入队）
    assert len(items) == 4
    ids = {m.id for m, _, _ in items}
    assert len(ids) == 1
    last_msg = items[-1][0]
    tr = last_msg.content[0]
    assert tr.type == "tool_result"
    assert tr.id == "c1", "ToolResultBlock.id 必须复用 tool_call_id（适配器关联调用卡）"
    assert tr.output[0].text == "结果"
    assert [last for _, last, _ in items] == [False, False, False, True]


@pytest.mark.asyncio
async def test_tool_result数据块入output():
    events = [
        ToolResultStartEvent(reply_id="r1", tool_call_id="c9",
                             tool_call_name="gen_image"),
        ToolResultDataDeltaEvent(reply_id="r1", tool_call_id="c9",
                                 media_type="image/png", url="http://x/a.png"),
        ToolResultEndEvent(reply_id="r1", tool_call_id="c9",
                           state=ToolResultState.SUCCESS),
    ]
    items, _ = await _run_pump(events, final=_final_msg())
    tr = items[-1][0].content[0]
    assert tr.output[0].type == "data"
    assert str(tr.output[0].source.url) == "http://x/a.png"


# ── 5. hint 与收尾兜底 ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_hint事件不入队_仅模型可见():
    # 2026-12-23 泄漏修复：hint 是运行环境内部提示（原生已 append 进模型
    # 上下文）；v1 print_hint_msg 默认 False 从不展示。旧实现转成 user Msg
    # 推前端，导致 <system-reminder> 渲染进对话。
    evt = HintBlockEvent(
        reply_id="r1",
        block_id="h1",
        hint="<system-reminder>当前时间：2026-12-23</system-reminder>",
    )
    items, _ = await _run_pump([evt], final=_final_msg())
    assert items == [], "HINT_BLOCK 事件不得入队推送前端"


@pytest.mark.asyncio
async def test_exceed_max_iters收尾悬空累加器():
    items, _ = await _run_pump(
        [_mcs(), _tdelta("半截"), ExceedMaxItersEvent(reply_id="r1", name="F")],
        final=_final_msg("半截"),
    )
    assert items[-1][1] is True, "ExceedMaxIters 必须给悬空快照补 last=True"


# ── 6. 取消语义 ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_取消中途悬空快照收尾且异常上传():
    queue: asyncio.Queue = asyncio.Queue()
    pump = V1QueueEventPump(agent_name="Friday", queue=queue)

    async def stream():
        yield _mcs()
        yield _tdelta("你")
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await pump.run(stream())
    items = []
    while not queue.empty():
        items.append(queue.get_nowait())
    assert items[-1][1] is True, "取消时必须收尾悬空快照，防前端卡片悬停"


# ── 7. runtime_blocks 边界转换 ───────────────────────────────────────

def test_block_to_dict_tool_call转v1形态():
    tc = ToolCallBlock(type="tool_call", id="c1", name="f",
                       input='{"a": 1}')
    d = block_to_dict(tc)
    assert d["type"] == "tool_use"
    assert d["input"] == {"a": 1}
    assert d["id"] == "c1"
    assert d["name"] == "f"


def test_block_to_dict非法json原样保留():
    tc = ToolCallBlock(type="tool_call", id="c1", name="f", input="not-json")
    d = block_to_dict(tc)
    assert d["type"] == "tool_use"
    assert d["input"] == "not-json"


def test_block_to_dict文本块不受影响():
    tb = TextBlock(type="text", text="hi")
    d = block_to_dict(tb)
    assert d["type"] == "text"
    assert d["text"] == "hi"


def test_to_runtime_blocks混合内容整体转换():
    msg = Msg(name="F", role="assistant",
              content=[TextBlock(type="text", text="a")])
    mixed = msg.model_copy(update={"content": [
        TextBlock(type="text", text="a"),
        ToolCallBlock(type="tool_call", id="c1", name="f", input="{}"),
    ]})
    out = to_runtime_blocks(mixed)
    assert all(isinstance(b, dict) for b in out.content)
    assert out.content[1]["type"] == "tool_use"


# ── 8. native agent v1 契约 API ──────────────────────────────────────

def test_native_agent具备msg_queue契约api():
    agent = CoApisAgentNative(name="测试")
    assert callable(getattr(agent, "set_msg_queue_enabled", None))
    assert inspect.iscoroutinefunction(agent.__call__)
    q: asyncio.Queue = asyncio.Queue()
    agent.set_msg_queue_enabled(True, q)
    assert agent._msg_queue is q
    assert agent._disable_msg_queue is False
    agent.set_msg_queue_enabled(False)
    assert agent._msg_queue is None
    assert agent._disable_msg_queue is True


@pytest.mark.asyncio
async def test_无队列时reply直通原生不经泵(monkeypatch):
    """未开队列 → super().reply 直通，不构造泵。"""
    from agentscope.agent import Agent

    agent = CoApisAgentNative(name="测试")
    called = {}

    async def fake_native_reply(self, inputs=None, structured_schema=None):
        called["ok"] = True
        return _final_msg()

    monkeypatch.setattr(Agent, "reply", fake_native_reply)
    out = await agent.reply(inputs=[Msg(name="user", content=[TextBlock(type="text", text="hi")], role="user")])
    assert called.get("ok") is True
    assert out.id == "final-reply-id"
    assert getattr(agent, "_msg_queue", None) is None


@pytest.mark.asyncio
async def test_有队列时reply走泵端到端(monkeypatch):
    """开队列 → reply 构造泵消费 _reply 流：事件入队 + final Msg 交还。"""
    agent = CoApisAgentNative(name="测试")
    queue: asyncio.Queue = asyncio.Queue()
    agent.set_msg_queue_enabled(True, queue)

    async def fake_reply(self, inputs=None, structured_schema=None):
        # _reply 契约：async generator，yield 事件 + 流末 final Msg
        yield _mcs()
        yield _tdelta("泵通")
        yield _mce()
        yield _final_msg("泵通")

    monkeypatch.setattr(CoApisAgentNative, "_reply", fake_reply)
    out = await agent.reply(inputs=[Msg(name="user", content=[TextBlock(type="text", text="hi")], role="user")])
    items = []
    while not queue.empty():
        items.append(queue.get_nowait())
    assert out.id == "final-reply-id"
    assert len(items) == 2  # 1 delta + 1 收尾
    assert _texts(items[-1]) == ["泵通"] and items[-1][1] is True