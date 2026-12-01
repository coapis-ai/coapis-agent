"""compat.pipeline.stream_printing_messages 行为测试（v1/v2 两环境都要绿）。

尺子：把 agent 消息队列里的流式分片转发成 (msg, last) / (msg, last, speech)，
任务异常必须原样上抛，退出时必须关闭队列。
"""
import asyncio

import pytest

from coapis.compat import Msg, stream_printing_messages


class FakeAgent:
    """只提供 v1 管道依赖的两个接口，避免依赖内核。"""

    def __init__(self) -> None:
        self.enabled = None
        self.queue = None

    def set_msg_queue_enabled(self, enabled: bool, queue=None) -> None:
        self.enabled = enabled
        self.queue = queue if enabled else None


async def _push(agent: FakeAgent, items) -> None:
    while agent.queue is None:
        await asyncio.sleep(0.01)
    for msg, last, speech in items:
        agent.queue.put_nowait((msg, last, speech))
    await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_streams_pairs_in_order():
    agent = FakeAgent()
    m1 = Msg("assistant", "第一段", "assistant")
    m2 = Msg("assistant", "第二段", "assistant")
    task = _push(agent, [(m1, False, None), (m2, True, None)])

    got = []
    async for msg, last in stream_printing_messages([agent], task):
        got.append((msg.get_text_content(), last))

    assert got == [("第一段", False), ("第二段", True)]


@pytest.mark.asyncio
async def test_cleanup_only_when_self_impl():
    """v1 真品不做收尾（无 finally），自研实现必须收尾，故只在 2.x 侧断言。"""
    import agentscope

    if agentscope.__version__.startswith("1."):
        pytest.skip("收尾是自研实现的增强，v1 真品无此行为")

    agent = FakeAgent()
    m1 = Msg("assistant", "收尾", "assistant")
    task = _push(agent, [(m1, True, None)])
    async for _ in stream_printing_messages([agent], task):
        pass
    assert agent.enabled is False, "退出时必须关闭消息队列"
    assert agent.queue is None


@pytest.mark.asyncio
async def test_yield_speech_returns_triple():
    agent = FakeAgent()
    m1 = Msg("assistant", "你好", "assistant")
    task = _push(agent, [(m1, True, "audio://x")])

    got = []
    async for item in stream_printing_messages([agent], task, yield_speech=True):
        got.append(item)

    assert len(got) == 1 and got[0][0] is m1 and got[0][1] is True


@pytest.mark.asyncio
async def test_task_exception_propagates():
    agent = FakeAgent()

    async def _boom() -> None:
        raise RuntimeError("内核炸了")

    with pytest.raises(RuntimeError, match="内核炸了"):
        async for _ in stream_printing_messages([agent], _boom()):
            pass
