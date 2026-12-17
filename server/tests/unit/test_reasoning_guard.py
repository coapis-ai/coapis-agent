# -*- coding: utf-8 -*-
"""reasoning 收尾守卫回归测试。

锁死两件事（2026-12-17「思考卡永不折叠」修复）：
 1. 守卫单测：悬空的 reasoning（只有 in_progress、没等到 completed）必须被
    flush 交回；新一轮 reasoning 开始时必须先交回上一轮；正常收到 completed
    的 reasoning 不得被重复交回。守卫返回的是 **id 列表**（completed 事件的
    构造在 runner，守卫本身不导入 agentscope_runtime —— as2 棘轮）。
 2. 集成测试：把真实库适配器 adapt_agentscope_message_stream 吐出的事件流喂给
    守卫，复现探针实锤的坏场景（S2 thinking 与正文拆成不同 msg.id、S4 流结束
    last 没置 True），断言「守卫交回的悬空 id」恰好等于「适配器真实漏发
    completed 的 reasoning id」—— 即守卫精准抓全、且不误伤正常路径。
"""
from __future__ import annotations

import asyncio

from agentscope.message import Msg
from agentscope_runtime.adapters.agentscope.stream import (
    adapt_agentscope_message_stream,
)
from agentscope_runtime.engine.schemas.agent_schemas import (
    Message,
    RunStatus,
)

from coapis.app.runner.reasoning_guard import ReasoningCompletionGuard
from coapis.compat.runtime_blocks import to_runtime_blocks


def _reasoning_event(msg_id: str, status: str) -> Message:
    m = Message(id=msg_id, object="message", type="reasoning", role="assistant")
    if status == RunStatus.InProgress:
        m.in_progress()
    elif status == RunStatus.Completed:
        m.completed()
    return m


class _NonMessageEvent:
    """object=content 的非消息事件：守卫必须无视、不崩。"""

    object = "content"
    type = "text"
    id = "c1"
    status = RunStatus.InProgress


# --------------------------------------------------------------------------
# 1) 守卫单测（不依赖库适配器，完全确定性；守卫返回 id 列表）
# --------------------------------------------------------------------------

def test_flush_returns_dangling_reasoning_id():
    """S4：只有 in_progress、流结束仍挂着 → flush 必须交回该 id。"""
    guard = ReasoningCompletionGuard()
    assert guard.feed(_reasoning_event("R1", RunStatus.InProgress)) == []
    assert guard.flush() == ["R1"]


def test_normal_completion_needs_no_flush():
    """正常路径：in_progress → completed 都收到了，flush 不再交回。"""
    guard = ReasoningCompletionGuard()
    guard.feed(_reasoning_event("R1", RunStatus.InProgress))
    assert guard.feed(_reasoning_event("R1", RunStatus.Completed)) == []
    assert guard.flush() == []


def test_new_reasoning_completes_previous_round():
    """S5：新一轮 reasoning 开始 → 先把上一轮悬空的交回，且不再重复。"""
    guard = ReasoningCompletionGuard()
    guard.feed(_reasoning_event("R1", RunStatus.InProgress))
    synth = guard.feed(_reasoning_event("R2", RunStatus.InProgress))
    assert synth == ["R1"]
    # R2 现在悬空，由 flush 交回；R1 已被交回过，不得再出现（防重复补发）
    assert guard.flush() == ["R2"]


def test_non_message_events_are_ignored():
    """content 增量等非 reasoning 消息事件：不交回、不改状态、不崩。"""
    guard = ReasoningCompletionGuard()
    guard.feed(_reasoning_event("R1", RunStatus.InProgress))
    assert guard.feed(_NonMessageEvent()) == []
    plain = Message(id="m1", object="message", type="message", role="assistant")
    assert guard.feed(plain) == []
    assert guard.flush() == ["R1"]


def test_completed_without_in_progress_is_noop():
    """没收到过 in_progress 就直接来 completed：不交回、不崩。"""
    guard = ReasoningCompletionGuard()
    assert guard.feed(_reasoning_event("RX", RunStatus.Completed)) == []
    assert guard.flush() == []


def test_repeated_in_progress_same_id_is_idempotent():
    """同一 reasoning 重复 in_progress（防御）：不把自己当悬空交回。"""
    guard = ReasoningCompletionGuard()
    guard.feed(_reasoning_event("R1", RunStatus.InProgress))
    synth = guard.feed(_reasoning_event("R1", RunStatus.InProgress))
    assert "R1" not in synth
    assert guard.flush() == ["R1"]


# --------------------------------------------------------------------------
# 2) 集成测试：真实库适配器 + 守卫，证明守卫精准抓全悬空 id
# --------------------------------------------------------------------------

def _thinking(text="let me think"):
    return {"type": "thinking", "thinking": text}


def _text(text="final answer"):
    return {"type": "text", "text": text}


def _msg(msg_id, blocks):
    # agentscope 2.x 会把 dict 内容块转成 ThinkingBlock 等强类型对象，而库适配器
    # 只认 dict（block.get("type")）。真实流式路径在 query_handler 的每个 yield 点
    # 都套了 to_runtime_blocks 把块转回 dict（runner.py:1796/3344/3390…），这里
    # 同样套上，才能忠实复现 dev 容器里适配器实际收到的形态。
    m = Msg(name="assistant", content=blocks, role="assistant")
    m.id = msg_id
    return to_runtime_blocks(m)


# 探针实锤的场景（与 /tmp/diag_reasoning_guard.py 同构）
_SCENARIOS = {
    # S1 正常：thinking+正文同一条消息，last=True
    "S1": [
        (_msg("m1", [_thinking()]), False),
        (_msg("m1", [_thinking(), _text()]), True),
    ],
    # S2 坏：thinking 一条消息、正文另起一条新 msg.id，last 只在第二条
    "S2": [
        (_msg("m1", [_thinking()]), False),
        (_msg("m2", [_text()]), True),
    ],
    # S4 坏：只有 thinking，last 从没置 True
    "S4": [
        (_msg("m1", [_thinking()]), False),
    ],
    # S5 多轮：两条 reasoning，末轮带正文
    "S5": [
        (_msg("m1", [_thinking("r1")]), False),
        (_msg("m2", [_thinking("r2"), _text()]), True),
    ],
}


def _run_adapter(chunks):
    """把 (msg,last) 流喂给真实适配器，返回 (最终状态表, 守卫交回的悬空 id)。"""

    async def source():
        for m, last in chunks:
            yield m, last

    async def collect():
        guard = ReasoningCompletionGuard()
        final: dict[str, str] = {}
        guard_returned: list[str] = []
        async for ev in adapt_agentscope_message_stream(source()):
            for rid in guard.feed(ev):
                guard_returned.append(rid)
            if (
                getattr(ev, "object", None) == "message"
                and getattr(ev, "type", None) == "reasoning"
            ):
                final[ev.id] = ev.status
        for rid in guard.flush():
            guard_returned.append(rid)
        return final, guard_returned

    return asyncio.run(collect())


def test_bad_scenarios_really_dangle_without_guard():
    """对照：S2/S4 的适配器输出里确实有 reasoning 停在 in_progress（病根存在）。"""
    for name in ("S2", "S4"):
        final, _ = _run_adapter(_SCENARIOS[name])
        dangling = [rid for rid, st in final.items() if st != RunStatus.Completed]
        assert dangling, f"{name} 应当存在悬空 reasoning，实测却全 completed"


def test_guard_catches_exactly_the_dangling_ids():
    """修复验收：守卫交回的 id 集合 == 适配器真实漏发 completed 的 id 集合。

    正常场景（S1）守卫一个都不交回（不误伤）；坏场景（S2/S4/S5）守卫精准抓全。
    """
    for name, chunks in _SCENARIOS.items():
        final, guard_returned = _run_adapter(chunks)
        dangling = {rid for rid, st in final.items() if st != RunStatus.Completed}
        assert set(guard_returned) == dangling, (
            f"{name} 守卫交回 {set(guard_returned)} ≠ 真实悬空 {dangling}"
        )
        if name == "S1":
            assert guard_returned == [], f"S1 正常路径不应触发收尾，却交回 {guard_returned}"


def test_guard_never_duplicates_an_id():
    """无论多少轮，守卫不会把同一 id 交回两次（防重复补发 completed）。"""
    for name, chunks in _SCENARIOS.items():
        _, guard_returned = _run_adapter(chunks)
        assert len(guard_returned) == len(set(guard_returned)), (
            f"{name} 守卫重复交回 id: {guard_returned}"
        )