# -*- coding: utf-8 -*-
"""wire_stream 状态机契约测试（2026-12-28 上游语义移植版）。

锁死的三语义（对应真流量三症状，逐条可回放）：
1. **msg.id 分组** —— 同段多帧累积快照 → 同一 wire ``Message`` id、
   单文本槽累积（防"1 条回复 17 个气泡"）；
2. **removeprefix 增量** —— 内容帧 ``delta=True`` 且只携带增量
   （防前端收到 N 份重复全文）；
3. **reasoning 分流** —— thinking 块进 ``type="reasoning"`` 独立消息，
   绝不混进正文（防英文思考过程糊在回答里）。

另锁：工具调用/结果独立帧（plugin_call / plugin_call_output）、
字符串 content 收尾轨、裸 Msg（无元组）防御性收尾、坏项不崩流、
wire Event 直通。
"""
import asyncio

import pytest

from coapis.app.runner.wire_stream import adapt_stream_to_wire_events
from coapis.compat.runtime_schemas import AgentResponse, Event, RunStatus
from coapis.compat import Msg


def _text_frames(events):
    return [
        e for e in events
        if getattr(e, "object", None) == "content" and getattr(e, "type", None) == "text"
    ]


def _message_frames(events, mtype=None):
    return [
        e for e in events
        if getattr(e, "object", None) == "message"
        and (mtype is None or e.type == mtype)
    ]


async def _seg_stream():
    """pump 形态：同 msg.id 累积快照 ×3，段尾 last=True（含工具调用）。"""
    thinking = {"type": "thinking", "thinking": "The user wants a greeting"}
    yield Msg(name="assistant", role="assistant",
              content=[thinking], id="seg1"), False
    yield Msg(name="assistant", role="assistant",
              content=[thinking, {"type": "text", "text": "你好"}], id="seg1"), False
    yield Msg(name="assistant", role="assistant",
              content=[thinking, {"type": "text", "text": "你好，世界"}], id="seg1"), False
    yield Msg(name="assistant", role="assistant",
              content=[thinking, {"type": "text", "text": "你好，世界"},
                       {"type": "tool_use", "id": "c1", "name": "web_search",
                        "input": {"q": "x"}}], id="seg1"), True


def test_tuple_stream_groups_by_msg_id():
    """语义1：三帧累积快照 → 同一 message id + completed，正文单槽全文。"""
    events = asyncio.run(asyncio.wait_for(
        _drain(_seg_stream()), timeout=10,
    ))
    bodies = _message_frames(events, "message")
    # 同段快照不得各自成 id（旧实现：3 帧 3 个 id）
    ids = {m.id for m in bodies}
    assert len(ids) == 1, f"同段快照分裂成 {len(ids)} 个 id: {ids}"
    # 有 completed 收尾帧（旧实现：全部 in_progress，前端永挂气泡）
    assert any(m.status == RunStatus.Completed for m in bodies)
    # 终态正文 = 全文一份，不是 N 份重复快照
    texts = [t for t in _text_frames(events) if t.msg_id in ids]
    deltas = "".join(t.text or "" for t in texts if t.delta)
    assert deltas == "你好，世界", f"增量拼接异常: {deltas!r}"


def test_tuple_stream_reasoning_separated():
    """语义3：thinking 只进 reasoning 消息，正文帧不含思考内容。"""
    events = asyncio.run(asyncio.wait_for(_drain(_seg_stream()), timeout=10))
    reasoning = _message_frames(events, "reasoning")
    assert reasoning, "thinking 块未产出 reasoning 消息"
    assert any(m.status == RunStatus.Completed for m in reasoning)
    r_text = "".join(
        c.text or "" for m in reasoning for c in (m.content or [])
    )
    assert "The user wants a greeting" in r_text
    # 正文增量里绝不混入思考内容
    body_ids = {m.id for m in _message_frames(events, "message")}
    body_text = "".join(
        t.text or "" for t in _text_frames(events) if t.msg_id in body_ids
    )
    assert "The user wants" not in body_text
    assert "你好，世界" in body_text


def test_tuple_stream_tool_frames():
    """工具调用/结果各自独立成帧（plugin_call / plugin_call_output）。"""
    events = asyncio.run(asyncio.wait_for(
        _drain(_tool_stream()), timeout=10,
    ))
    calls = _message_frames(events, "plugin_call")
    outputs = _message_frames(events, "plugin_call_output")
    assert calls, "tool_use 未产出 plugin_call 消息"
    assert outputs, "tool_result 未产出 plugin_call_output 消息"
    assert any(c.status == RunStatus.Completed for c in calls)
    assert any(o.status == RunStatus.Completed for o in outputs)
    # 调用参数与结果内容可追（DataContent.data 里是 FunctionCall dict）
    call_data = [
        c.data for c in (calls[-1].content or []) if getattr(c, "data", None)
    ]
    assert call_data and call_data[0]["name"] == "web_search"
    assert "x" in call_data[0]["arguments"]


async def _tool_stream():
    yield Msg(name="assistant", role="assistant",
              content=[{"type": "text", "text": "查一下"}], id="s1"), False
    yield Msg(name="assistant", role="assistant",
              content=[{"type": "text", "text": "查一下"},
                       {"type": "tool_use", "id": "c1", "name": "web_search",
                        "input": {"q": "x"}}], id="s1"), True
    yield Msg(name="assistant", role="assistant",
              content=[{"type": "tool_result", "id": "c1", "name": "web_search",
                        "output": "结果文本"}], id="s2"), True
    yield Msg(name="assistant", role="assistant",
              content=[{"type": "text", "text": "查完了"}], id="s3"), True


def test_bare_msg_still_frames_and_completes():
    """裸 Msg（无元组/无 last）：防御性收尾保证 completed，不得 0 帧。"""
    async def src():
        yield Msg(name="assistant", role="assistant", content="hi")

    events = asyncio.run(asyncio.wait_for(_drain(src()), timeout=10))
    assert events, "裸 Msg 产出 0 帧（回归 0 帧空壳 bug）"
    frames = _message_frames(events, "message")
    assert frames and any(m.status == RunStatus.Completed for m in frames)


def test_segment_switch_closes_previous():
    """段切换（无 last 直接换 id）：前段必须收尾，不得永挂 in_progress。"""
    async def src():
        yield Msg(name="assistant", role="assistant",
                  content=[{"type": "text", "text": "第一段"}], id="a")
        yield Msg(name="assistant", role="assistant",
                  content=[{"type": "text", "text": "第二段"}], id="b"), True

    events = asyncio.run(asyncio.wait_for(_drain(src()), timeout=10))
    bodies = _message_frames(events, "message")
    seg_a = [m for m in bodies if any(
        getattr(c, "text", None) == "第一段" for c in (m.content or [])
    )]
    assert seg_a and all(m.status == RunStatus.Completed for m in seg_a), \
        "换段时前段消息未收尾"


def test_empty_stream_yields_nothing():
    async def src():
        return
        yield  # pragma: no cover

    assert asyncio.run(_drain(src())) == []


def test_none_and_broken_items_do_not_crash():
    async def src():
        yield None
        yield Msg(name="assistant", role="assistant", content=None), False
        yield {"object": "response", "id": "r1"}, False

    events = asyncio.run(asyncio.wait_for(_drain(src()), timeout=10))
    assert len(events) == 1
    assert isinstance(events[0], AgentResponse)


def test_wire_events_pass_through():
    resp = AgentResponse(id="r1", status=RunStatus.InProgress)
    err = AgentResponse(
        id="r1", status=RunStatus.Failed,
        error={"code": "x", "message": "boom"},
    )

    async def src():
        yield resp
        yield err

    events = asyncio.run(asyncio.wait_for(_drain(src()), timeout=10))
    assert events[0] is resp
    assert events[1] is err
    assert all(isinstance(e, Event) for e in events)


def test_string_content_flushes_at_end():
    """str content 走上游 last_content 收尾轨：有帧、有 completed。"""
    async def src():
        yield Msg(name="assistant", role="assistant", content="纯字符串回答"), True

    events = asyncio.run(asyncio.wait_for(_drain(src()), timeout=10))
    texts = _text_frames(events)
    assert texts and texts[0].text == "纯字符串回答"
    bodies = _message_frames(events, "message")
    assert any(m.status == RunStatus.Completed for m in bodies)


def test_media_block_gets_own_slot():
    """媒体块：独立槽、不污染文本槽、image_url 顶层字段可读。"""
    async def src():
        yield Msg(name="assistant", role="assistant",
                  content=[{"type": "data", "url": "http://x/y.png",
                            "media_type": "image/png"},
                           {"type": "text", "text": "看图"}], id="m1"), True

    events = asyncio.run(asyncio.wait_for(_drain(src()), timeout=10))
    imgs = [
        c for e in events if getattr(e, "object", None) == "content"
        for c in [e] if getattr(e, "type", None) == "image"
    ]
    assert imgs and imgs[0].image_url == "http://x/y.png"
    texts = _text_frames(events)
    assert texts and texts[0].text == "看图"


async def _drain(stream):
    return [e async for e in adapt_stream_to_wire_events(stream)]