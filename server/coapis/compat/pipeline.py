"""agentscope 2.x 消息流式管道兼容层。

v1 提供 ``agentscope.pipeline.stream_printing_messages(agents, coroutine_task)``：
把 agent 在推理/打印过程中写入消息队列的每个流式分片，转发成
``(msg, last)`` 或 ``(msg, last, speech)`` 的异步生成器，供 SSE 侧消费。

- 1.x 环境：直接透传真品，行为零变化。
- 2.x 环境：2.x 删了该函数，本模块按 v1 语义自研实现（依赖内核侧的
  ``set_msg_queue_enabled`` 接口，见 compat/_v1_impl 内核）。

与 v1 的差异（有意为之，均在 docstring 标注）：
- 队列取空时用 ``asyncio.wait`` 轮询任务完成状态，而不是死等 ``end_signal``，
  避免任务异常退出后消费端永久挂起（v1 依赖 finally 里的 end_signal，
  任务被硬取消时同样会挂）。
"""
from __future__ import annotations

import asyncio
from typing import Any, AsyncGenerator, Tuple

V1_STREAM_AVAILABLE = False
_v1_impl: Any = None

try:  # pragma: no cover - 环境分支
    import agentscope as _as

    if getattr(_as, "__version__", "").startswith("1."):
        from agentscope.pipeline import stream_printing_messages as _v1_impl  # type: ignore

        V1_STREAM_AVAILABLE = True
except Exception:  # noqa: BLE001 - 2.x 无此模块
    V1_STREAM_AVAILABLE = False


_END_SIGNAL = "___coapis_stream_end___"


async def _stream_printing_messages_impl(  # noqa: N802 - 保持 v1 命名
    agents: list,
    coroutine_task: Any,
    yield_speech: bool = False,
    poll_interval: float = 0.05,
) -> AsyncGenerator[Tuple[Any, ...], None]:
    """v1 ``stream_printing_messages`` 的等价实现。

    Args:
        agents: 需要开消息队列的 agent 列表（需实现 ``set_msg_queue_enabled``）。
        coroutine_task: 已构造但未启动的协程/Task（v1 同样要求）。
        yield_speech: True 时产出三元组 ``(msg, last, speech)``。
        poll_interval: 队列空转轮询间隔（v1 无此参数，见模块 docstring）。

    Yields:
        ``(msg, last)`` 或 ``(msg, last, speech)``。

    Raises:
        BaseException: 被包装任务抛出的原始异常（与 v1 一致，原样上抛）。
    """
    queue: asyncio.Queue = asyncio.Queue()

    for agent in agents:
        agent.set_msg_queue_enabled(True, queue)

    task = asyncio.create_task(coroutine_task)
    if task.done():
        queue.put_nowait(_END_SIGNAL)
    else:
        task.add_done_callback(lambda _: queue.put_nowait(_END_SIGNAL))

    try:
        while True:
            # 队列有东西就取；没有但任务已结束时，先排空残余再退出
            getter = asyncio.create_task(queue.get())
            while not getter.done():
                if task.done():
                    await asyncio.sleep(poll_interval)
                    if queue.empty():
                        getter.cancel()
                        break
                await asyncio.sleep(poll_interval)
            if getter.done() and not getter.cancelled():
                printing_msg = getter.result()
            else:
                try:
                    await getter
                except asyncio.CancelledError:
                    pass
                break

            if isinstance(printing_msg, str) and printing_msg == _END_SIGNAL:
                break

            if yield_speech:
                yield printing_msg
            else:
                msg, last, _ = printing_msg
                yield msg, last

        exception = task.exception()
        if exception is not None:
            raise exception from None
    finally:
        for agent in agents:
            agent.set_msg_queue_enabled(False)
        if not task.done():
            task.cancel()


stream_printing_messages = _v1_impl if V1_STREAM_AVAILABLE else _stream_printing_messages_impl
