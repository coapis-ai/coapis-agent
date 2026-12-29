# -*- coding: utf-8 -*-
"""B4 工作项 2：压缩延迟中间件测试（延迟/放行/槽位/失败恢复/回写回调）."""
import asyncio

import pytest

from coapis.agents.compression_middleware import (
    CompressionDeferMiddleware,
    native_compaction_slots,
    schedule_native_compaction,
)
import coapis.agents.compression_middleware as cm


class FakeAgent:
    name = "fake"

    def __init__(self):
        self.compress_calls = 0
        self.compress_error = None
        self._coapis_compaction_due = False
        self._coapis_compaction_task = None

    async def compress_context(self, **kwargs):
        self.compress_calls += 1
        if self.compress_error is not None:
            raise self.compress_error


def _reset_state():
    cm._IN_FLIGHT = 0
    cm._TASKS = set()
    cm._LIVE_AGENTS = cm.weakref.WeakSet()


@pytest.fixture(autouse=True)
def clean_state():
    _reset_state()
    yield
    _reset_state()


async def _drain_reply(mw, agent):
    async def next_handler():
        yield "e1"

    return [e async for e in mw.on_reply(agent, {}, next_handler)]


# ── on_compress_context：reply 内吞掉、reply 外放行 ──

@pytest.mark.asyncio
async def test_in_reply_compression_is_deferred():
    mw = CompressionDeferMiddleware()
    agent = FakeAgent()
    agent._coapis_in_reply = True
    called = []

    async def next_handler(**kwargs):
        called.append(kwargs)

    await mw.on_compress_context(agent, {"context_config": None,
                                          "instructions": None},
                                 next_handler)
    assert called == [], "reply 内的压缩必须被吞掉"
    assert agent._coapis_compaction_due is True


@pytest.mark.asyncio
async def test_outside_reply_compression_passes_through():
    mw = CompressionDeferMiddleware()
    agent = FakeAgent()
    called = []

    async def next_handler(**kwargs):
        called.append(kwargs)

    await mw.on_compress_context(
        agent, {"context_config": "cfg", "instructions": "ins"},
        next_handler,
    )
    assert called == [{"context_config": "cfg", "instructions": "ins"}]
    assert agent._coapis_compaction_due is False


# ── on_reply：结束后调度、失败不断链 ──

@pytest.mark.asyncio
async def test_reply_deferred_compaction_runs_after_reply():
    mw = CompressionDeferMiddleware()
    agent = FakeAgent()
    # reasoning 循环中到达的触发已被吞、打上 due
    agent._coapis_compaction_due = True
    events = await _drain_reply(mw, agent)
    assert events == ["e1"]
    assert agent._coapis_in_reply is False
    # reply 结束后调度已起任务并真压
    for _ in range(50):
        if agent.compress_calls:
            break
        await asyncio.sleep(0.02)
    assert agent.compress_calls == 1
    assert agent._coapis_compaction_due is False


@pytest.mark.asyncio
async def test_no_due_no_task():
    mw = CompressionDeferMiddleware()
    agent = FakeAgent()
    await _drain_reply(mw, agent)
    assert agent._coapis_compaction_task is None


@pytest.mark.asyncio
async def test_compaction_failure_restores_due_flag():
    mw = CompressionDeferMiddleware()
    agent = FakeAgent()
    agent.compress_error = RuntimeError("boom")
    agent._coapis_compaction_due = True
    await _drain_reply(mw, agent)
    for _ in range(50):
        if agent._coapis_compaction_due and not (
            agent._coapis_compaction_task and not
            agent._coapis_compaction_task.done()
        ):
            break
        await asyncio.sleep(0.02)
    assert agent.compress_calls == 1
    assert agent._coapis_compaction_due is True, "失败必须恢复 due 待下轮重试"


@pytest.mark.asyncio
async def test_timeout_restores_due_flag():
    mw = CompressionDeferMiddleware()
    agent = FakeAgent()

    async def slow_compress(**kwargs):
        agent.compress_calls += 1
        await asyncio.sleep(5)

    agent.compress_context = slow_compress
    agent._agent_config = None  # 触发预算回退 180s → 改为注入小预算
    # 直接改预算函数返回值太小会拖测试；这里 monkeypatch 预算为 0.05s
    original = cm._compaction_budget_seconds
    cm._compaction_budget_seconds = lambda a: 0.05
    try:
        agent._coapis_compaction_due = True
        await _drain_reply(mw, agent)
        for _ in range(100):
            if agent._coapis_compaction_due and not (
                agent._coapis_compaction_task
                and not agent._coapis_compaction_task.done()
            ):
                break
            await asyncio.sleep(0.02)
        assert agent._coapis_compaction_due is True, "超时必须恢复 due"
    finally:
        cm._compaction_budget_seconds = original
        agent._coapis_compaction_task and agent._coapis_compaction_task.cancel()


# ── 槽位语义 ──

def test_slots_follow_queue():
    agents = []
    for i in range(9):
        a = FakeAgent()
        a._coapis_compaction_due = True
        agents.append(a)
        cm._LIVE_AGENTS.add(a)
    assert native_compaction_slots() == 2, "9 due → 9//4=2 槽"
    for _ in range(8):
        a = FakeAgent()
        a._coapis_compaction_due = True
        agents.append(a)
        cm._LIVE_AGENTS.add(a)
    assert native_compaction_slots() == 4, "17 due → clamp 上限 4"
    cm._LIVE_AGENTS = cm.weakref.WeakSet()
    assert native_compaction_slots() == 1, "无 due → 保底 1"


@pytest.mark.asyncio
async def test_slot_budget_blocks_second_run():
    a1, a2 = FakeAgent(), FakeAgent()
    a1._coapis_compaction_due = True
    cm._LIVE_AGENTS.add(a1)
    cm._LIVE_AGENTS.add(a2)
    cm._IN_FLIGHT = 1  # 占满单槽（due=1 → slots=1）
    t = schedule_native_compaction(a1)
    assert t is None, "槽满必须拒跑且保留 due"
    assert a1._coapis_compaction_due is True
    assert a1.compress_calls == 0


@pytest.mark.asyncio
async def test_persist_callback_invoked_after_success():
    a = FakeAgent()
    a._coapis_compaction_due = True
    saved = []
    cm._IN_FLIGHT = 0
    task = schedule_native_compaction(a, persist=lambda: _append(saved))
    assert task is not None
    await task
    assert saved, "persist 必须在压缩成功后被调用"


async def _append(sink):
    sink.append(True)