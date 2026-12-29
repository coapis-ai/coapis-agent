# -*- coding: utf-8 -*-
"""B3 阶段二自证：自有 runner 契约层与 wire 流适配器。

为什么要有这个文件
------------------
阶段二把 ``agentscope_runtime`` 的 ``Runner``(355 行) 与 ``AgentApp``(951 行)
重写为 CoApis 自有实现（``coapis/app/runner/{base,contract,wire_stream,
agent_router}.py``），并从依赖里物理删包。"重写"最大的风险是**语义悄悄偏离**
——帧序错了、call_id 断链了、metadata 分组丢了，测试不红但用户看到的聊天坏掉。

本文件把这些语义钉死，且**每一条断言都对应一个实测过的真值**（不是照抄
上游行为臆测）：

* wire ``Message.content`` 是判别联合，只收 7 类内容块，``FunctionCall``/
  ``ToolCall`` 都不是合法成员 → 工具帧必须以 ``DataContent`` 承载并归到
  ``role="tool"``；
* ``FunctionCall.arguments`` 是 ``str`` 而非 dict；
* ``compat.normalize_content`` 产出 ``CompatBlock``（dict 子类），``type``
  已归一化为 v1 语义（``tool_use`` 而非 ``tool_call``）；
* ``compat.normalize_content`` 对纯字符串 content 原样返回 str（不包块），
  直接 ``list()`` 会逐字符迭代；
* 上游 ``original_id`` 分组语义 = 同组保留首条 name/role/metadata、content
  追加、Msg.id 设为分组键；
* ``Msg.metadata`` 只取 wire metadata 的**内嵌 "metadata" 键**。
"""
from __future__ import annotations

import json

import pytest
from agentscope.message import (  # type: ignore
    DataBlock,
    TextBlock,
    ThinkingBlock,
    ToolCallBlock,
    ToolResultBlock,
    URLSource,
)

from coapis.app.runner.base import CoApisRunner
from coapis.app.runner.contract import (
    SequenceNumberGenerator,
    coapis_stream_query,
    message_to_msgs,
)
from coapis.app.runner.wire_stream import adapt_stream_to_wire_events
from coapis.compat import Msg
from coapis.compat.runtime_schemas import (
    AgentRequest,
    AgentResponse,
    Message,
    RunStatus,
    TextContent,
)


# ────────────────────────────── 夹具 ──────────────────────────────


def _text_msg(text: str) -> Msg:
    return Msg(name="assistant", role="assistant", content=[TextBlock(type="text", text=text)])


def _mixed_msg() -> Msg:
    return Msg(
        name="assistant",
        role="assistant",
        content=[
            ThinkingBlock(type="thinking", thinking="想一想"),
            ToolCallBlock(type="tool_call", id="call_1", name="web_search", input='{"q":"x"}'),
            ToolResultBlock(type="tool_result", id="call_1", name="web_search", output="结果"),
            DataBlock(type="data", source=URLSource(type="url", url="http://x/y.png", media_type="image/png")),
        ],
    )


def _wire_text(text: str, msg_id: str = "m1", **metadata) -> Message:
    return Message(
        id=msg_id,
        role="user",
        type="message",
        content=[TextContent(type="text", text=text)],
        metadata=metadata or None,
    )


class _FakeRunner:
    """最小 runner：``query_handler`` 可注入异常，用于验证终帧语义。"""

    def __init__(self, boom: bool = False) -> None:
        self.boom = boom
        self.in_type_converters: dict = {}
        self.out_type_converters: dict = {}

    async def query_handler(self, request, response, msgs):  # noqa: ANN001
        if self.boom:
            raise ValueError("上游炸了")
        yield _text_msg("ok")


# ────────────────────── wire_stream：内容帧 ──────────────────────


async def _collect(stream):
    return [e async for e in stream]


@pytest.mark.asyncio
async def test_text_msg_becomes_single_message_frame():
    """2026-12-28 状态机移植：帧序 = in_progress + delta + completed。

    旧断言"恰好 1 帧"锁定的是简化版全量快照语义；上游语义下同一段文本
    产出消息帧序列，但**必须共享同一 message id 且以 completed 收尾**
    （防"多气泡"与"永挂 in_progress"两个真流量症状）。
    """
    async def src():
        yield _text_msg("你好世界")

    events = await _collect(adapt_stream_to_wire_events(src()))
    assert events, "文本 Msg 不得 0 帧"
    ids = {getattr(e, "id", None) or getattr(e, "msg_id", None) for e in events}
    assert len(ids) == 1, f"同一 Msg 的帧应共享 message id，实际 {ids}"
    msg_frames = [e for e in events if e.object == "message"]
    assert any(e.status == RunStatus.InProgress for e in msg_frames)
    assert any(e.status == RunStatus.Completed for e in msg_frames), \
        "裸 Msg（无 last 信号）也必须防御性收尾"
    content_frames = [e for e in events if e.object == "content"]
    assert content_frames and content_frames[0].text == "你好世界"


@pytest.mark.asyncio
async def test_mixed_msg_splits_into_content_and_tool_frames():
    """2026-12-28 状态机移植：上游四分流契约。

    旧简化版把 thinking 当正文、调用+结果捆成一帧 role=tool；上游语义是
    四个独立通道——reasoning 消息（thinking）、plugin_call（tool_use，
    DataContent 承载 FunctionCall）、plugin_call_output（tool_result，
    role=tool）、正文消息（媒体各占槽）。逐通道断言。
    """

    async def src():
        yield _mixed_msg()

    events = await _collect(adapt_stream_to_wire_events(src()))

    by_type = {}
    for e in events:
        if e.object == "message":
            by_type.setdefault(e.type, []).append(e)

    # ① thinking → 独立 reasoning 消息，绝不当正文
    reasoning = by_type.get("reasoning", [])
    assert reasoning, "thinking 未产出 reasoning 消息"
    r_text = "".join(
        c.text or "" for m in reasoning for c in (m.content or [])
    )
    assert "想一想" in r_text

    # ② tool_use → plugin_call（DataContent 独立 content 帧承载 FunctionCall；
    #    last=False 时帧不入消息体，只以 content 帧外挂——状态机原样语义）
    calls = by_type.get("plugin_call", [])
    assert calls, "tool_use 未产出 plugin_call 消息"
    call_datas = [
        e.data for e in events
        if e.object == "content" and getattr(e, "type", None) == "data"
        and getattr(e, "data", None) and "name" in (e.data or {})
        and e.data.get("output") is None
    ]
    assert call_datas, "plugin_call 缺 DataContent 帧"
    call = call_datas[-1]
    assert call["name"] == "web_search"
    assert call["call_id"] == "call_1"
    assert json.loads(call["arguments"]) == {"q": "x"}

    # ③ tool_result → plugin_call_output，role=tool，call_id 与调用对齐
    outputs = by_type.get("plugin_call_output", [])
    assert outputs, "tool_result 未产出 plugin_call_output 消息"
    assert all(m.role == "tool" for m in outputs)
    out_datas = [
        e.data for e in events
        if e.object == "content" and getattr(e, "type", None) == "data"
        and getattr(e, "data", None) and e.data.get("output") is not None
    ]
    assert out_datas and out_datas[-1]["call_id"] == "call_1"

    # ④ 媒体进正文消息独立槽（ImageContent.image_url 顶层字段）
    bodies = by_type.get("message", [])
    assert bodies, "媒体/正文未产出 message 帧"
    imgs = [
        c for m in bodies for c in (m.content or [])
        if type(c).__name__ == "ImageContent"
    ]
    assert imgs and imgs[0].image_url == "http://x/y.png"


@pytest.mark.asyncio
async def test_str_content_not_iterated_char_by_char():
    """回归锁：normalize_content 对 str 原样返回，曾导致"纯字符串回答 0 帧"。

    状态机移植后 str content 走上游 last_content 收尾轨：in_progress +
    delta + completed；核心断言不变——全文一份、不逐字符迭代。
    """

    async def src():
        yield Msg(name="assistant", role="assistant", content="纯字符串")

    events = await _collect(adapt_stream_to_wire_events(src()))
    content_frames = [e for e in events if e.object == "content"]
    assert content_frames, "纯字符串回答不得 0 帧"
    assert content_frames[0].text == "纯字符串"
    ids = {getattr(e, "id", None) or getattr(e, "msg_id", None) for e in events}
    assert len(ids) == 1


@pytest.mark.asyncio
async def test_empty_content_produces_no_frame():
    async def src():
        yield Msg(name="assistant", role="assistant", content=[])

    events = await _collect(adapt_stream_to_wire_events(src()))
    assert events == []


@pytest.mark.asyncio
async def test_dict_output_goes_through_dict_track():
    async def src():
        yield {"object": "message", "id": "d1", "role": "assistant", "content": []}

    events = await _collect(adapt_stream_to_wire_events(src()))
    assert len(events) == 1
    assert events[0].object == "message"


# ────────────────── wire_stream：判别联合硬约束 ──────────────────


def test_wire_message_content_rejects_function_call_and_tool_call():
    """钉死实测真值：FunctionCall/ToolCall 不是 Message.content 合法成员。

    这条测试保护的是"为什么工具帧要走 DataContent"这个设计决策——
    若将来 wire schema 变了，这里会红，提醒重新评估承载方式。
    """
    from coapis.compat.runtime_schemas import FunctionCall, ToolCall

    content_union = Message.model_fields["content"].annotation
    assert "FunctionCall" not in str(content_union)
    assert "ToolCall" not in str(content_union)
    # FunctionCall/ToolCall 自身存在，只是不能进 content
    assert FunctionCall is not None
    assert ToolCall is not None
    assert "type" not in ToolCall.model_fields, "ToolCall 无 type 字段（实测）"


def test_function_call_arguments_accepts_str():
    """实测真值：``FunctionCall.arguments`` 是 ``Optional[str]``（不是 dict）。

    这条钉住的是"为什么工具参数要序列化成 JSON 字符串再传"——
    直接塞 dict 会 pydantic 报错。
    """
    from coapis.compat.runtime_schemas import FunctionCall

    ann = FunctionCall.model_fields["arguments"].annotation
    assert "str" in str(ann)
    # 反证：dict 不被接受
    try:
        FunctionCall(type="function_call", name="x", call_id="c", arguments={"a": 1})  # type: ignore[arg-type]
        rejected = False
    except Exception:  # noqa: BLE001
        rejected = True
    assert rejected, "arguments 应拒绝 dict（实测契约）"


# ────────────────── message_to_msgs：分组与 metadata ──────────────────


def test_message_to_msgs_groups_by_original_id():
    m1 = _wire_text("part1", msg_id="a1", original_id="grp-1", tool="t")
    m2 = _wire_text("part2", msg_id="a2", original_id="grp-1", extra=1)
    msgs = message_to_msgs([m1, m2])
    assert len(msgs) == 1
    assert msgs[0].id == "grp-1"
    assert len(msgs[0].content) == 2, "同组 content 必须追加"


def test_message_to_msgs_falls_back_to_msg_id():
    p1 = _wire_text("a", msg_id="x1")
    p2 = _wire_text("b", msg_id="x2")
    assert len(message_to_msgs([p1, p2])) == 2


def test_message_to_msgs_takes_nested_metadata_key_only():
    """上游语义：Msg.metadata 只取 wire metadata 的内嵌 "metadata" 键。"""
    m = Message(
        id="c1",
        role="user",
        type="message",
        content=[TextContent(type="text", text="x")],
        metadata={"metadata": {"selected_files": ["/tmp/a.pdf"]}, "original_name": "orig"},
    )
    msgs = message_to_msgs([m])
    assert (msgs[0].metadata or {}).get("selected_files") == ["/tmp/a.pdf"]
    assert msgs[0].name == "orig"


def test_message_to_msgs_flat_metadata_not_leaked():
    m = _wire_text("x", msg_id="f1", tool="t")
    msgs = message_to_msgs([m])
    assert "tool" not in (msgs[0].metadata or {})


def test_message_to_msgs_multimodal_url():
    m = Message(
        id="g1",
        role="user",
        type="message",
        content=[{"type": "image", "image_url": "http://x/y.png"}],
    )
    msgs = message_to_msgs([m])
    assert len(msgs) == 1
    assert len(msgs[0].content) == 1


# ────────────────── coapis_stream_query：帧序契约 ──────────────────


@pytest.mark.asyncio
async def test_stream_query_frame_order():
    req = AgentRequest(input=[_wire_text("hi", msg_id="q1")])
    frames = [f async for f in coapis_stream_query(_FakeRunner(), req)]

    assert isinstance(frames[0], AgentResponse), "首帧必须是 AgentResponse"
    seqs = [getattr(f, "sequence_number", None) for f in frames]
    assert seqs == list(range(len(frames))), f"seq 必须从 0 连续: {seqs}"
    assert frames[-1].status == RunStatus.Completed


@pytest.mark.asyncio
async def test_stream_query_failure_frame_keeps_original_message():
    """异常转 failed 帧，且错误文案不被包装层吞掉。"""
    req = AgentRequest(input=[_wire_text("hi", msg_id="q2")])
    frames = [f async for f in coapis_stream_query(_FakeRunner(boom=True), req)]

    assert frames[-1].status == RunStatus.Failed
    assert frames[-1].error is not None
    assert "上游炸了" in frames[-1].error.message


def test_sequence_number_generator_matches_upstream():
    g = SequenceNumberGenerator()
    assert [g.next(), g.next(), g.next()] == [0, 1, 2]
    ev = type("E", (), {"sequence_number": None})()
    assert g.yield_with_sequence(ev) is ev


# ────────────────── CoApisRunner 基类 ──────────────────


def test_runner_no_longer_inherits_upstream():
    """钉死迁移成果：MRO 里不得再出现 agentscope_runtime。"""
    from coapis.app.runner.runner import AgentRunner

    modules = [c.__module__ for c in AgentRunner.__mro__]
    assert not any("agentscope_runtime" in m for m in modules), f"MRO 残留上游: {modules}"


def test_runner_health_tracks_started_flag():
    import asyncio

    r = CoApisRunner()
    assert r._health is False

    async def _run():
        await r.start()
        assert r._health is True
        await r.stop()
        assert r._health is False

    asyncio.run(_run())


def test_runner_start_is_idempotent_and_stop_safe():
    import asyncio

    calls = {"init": 0, "shutdown": 0}

    class R(CoApisRunner):
        async def init_handler(self):
            calls["init"] += 1

        async def shutdown_handler(self):
            calls["shutdown"] += 1

    async def _run():
        r = R()
        await r.start()
        await r.start()  # 幂等
        await r.stop()
        await r.stop()  # 未启动时 stop 不应调 shutdown

    asyncio.run(_run())
    assert calls["init"] == 1
    assert calls["shutdown"] == 1


# ────────────────── 自有 agent 路由 ──────────────────


def test_agent_router_exposes_only_live_endpoints():
    """实测消费面：只保留有真实调用方的 5 条路由。"""
    from coapis.app.runner.agent_router import build_agent_router

    router = build_agent_router(lambda: _FakeRunner())
    paths = {getattr(r, "path", None) for r in router.routes}
    assert paths == {"/process", "/process/task", "/process/task/{task_id}", "/health", "/"}


def test_agent_router_omits_shutdown_and_admin():
    """``/shutdown``、``/admin/*`` 无调用方且暴露停机能力，必须不存在。"""
    from coapis.app.runner.agent_router import build_agent_router

    router = build_agent_router(lambda: _FakeRunner())
    paths = " ".join(str(getattr(r, "path", "")) for r in router.routes)
    assert "shutdown" not in paths
    assert "admin" not in paths


@pytest.mark.asyncio
async def test_agent_router_rejects_runner_without_stream_query():
    """回归锁：runner 没走 CoApisRunner 基类时必须显式报错。

    曾实测到"只有 query_handler 的 runner 喂给 /process 会静默产出空流"，
    委派方以为 agent 没说话，排查成本极高。
    """
    from coapis.app.runner.agent_router import _run_stream

    class Bare:  # 只有 query_handler，无 stream_query
        async def query_handler(self, request, response, msgs):  # noqa: ANN001
            yield None

    req = AgentRequest(input=[_wire_text("hi")])
    with pytest.raises(RuntimeError) as ei:
        async for _ in _run_stream(Bare(), req):
            pass
    assert "stream_query" in str(ei.value)


@pytest.mark.asyncio
async def test_agent_router_process_emits_sequential_frames():
    """端到端契约：/process 的 SSE 帧 seq 必须从 0 连续。

    这条锁的是阶段二修掉的真缺陷——上游把同一个 AgentResponse 对象 yield 多次，
    惰性 SSE 下 seq 会被后续打号就地覆盖（实测 [3,3,2,3]），前端排序错乱。
    """
    from coapis.app.runner.agent_router import build_agent_router

    class RealRunner(CoApisRunner):
        async def query_handler(self, request, response, msgs):  # noqa: ANN001
            yield _text_msg("委派应答")

    async def _run():
        r = RealRunner()
        await r.start()
        router = build_agent_router(lambda: r)
        routes = {getattr(x, "path", None): x.endpoint for x in router.routes}

        class Req:
            async def json(self):
                return {"input": [_wire_text("hi").model_dump()]}

        resp = await routes["/process"](Req())
        return [c async for c in resp.body_iterator]

    chunks = await _run()
    seqs = [json.loads(c[6:].strip())["sequence_number"] for c in chunks]
    assert seqs == list(range(len(chunks))), f"seq 错乱: {seqs}"


def test_agent_router_factory_failure_is_503():
    """runner 不可用时要 503，而不是崩成 500。"""
    from fastapi import HTTPException

    from coapis.app.runner.agent_router import build_agent_router

    router = build_agent_router(lambda: None)
    routes = {getattr(r, "path", None): r.endpoint for r in router.routes}
    with pytest.raises(HTTPException) as ei:
        # 直接调端点函数体会触发 _get_runner 的 503
        import asyncio

        class _Req:
            async def json(self):
                return {"input": []}

        asyncio.run(routes["/process"](_Req()))
    assert ei.value.status_code == 503