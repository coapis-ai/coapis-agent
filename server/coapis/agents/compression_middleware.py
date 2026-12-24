# -*- coding: utf-8 -*-
"""B4 工作项 2：原生压缩调度延迟（on_compress_context 拦截 + reply 后触发）.

**为什么**：原生 2.x 在**每个 reasoning 迭代开头**都 ``await
self.compress_context()``（``_agent.py:1212``），即压缩发生在用户消息与答案
之间——v1 实测过这个位置的代价（dev 2026-10-18 chat 12f1111f：285 行历史 →
18 分 40 秒 running、零日志），v1 因此把压缩推迟到 reply 之后由 runner 触发
（react_agent.py 顶部注释 + ``schedule_background_compaction``）。压缩对答案
没有顺序要求，native 轨用 ``on_compress_context`` 洋葱钩子复刻同一契约：

- reply 进行中（``on_reply`` 置位 ``_coapis_in_reply``）到达的压缩触发一律
  **吞掉**，只打 due 标记（``_coapis_compaction_due``）；
- reply 结束后由 ``schedule_native_compaction`` 起后台任务真压，槽位语义
  复刻 v1（clamp(1, 4, due//4) 动态槽，生产实测固定 1 槽是吞吐天花板，
  见 react_agent.py:136 注释）；超时/失败恢复 due 标记、下一轮重试。

**与 v1 的两处有意差异**（不照搬）：
1. 无 amnesia 防御（v1 的 before/after summary 比对+回 prepend）：原生压缩把
   旧 summary 作为输入（``_agent.py:576`` UserMsg 注入），新 summary 正常吸收
   旧要点，替换语义不再丢历史；强比对反而误报。列为观察项，真流量见丢再修。
2. 无 ``fold_pruned_history``：那是 v1 context_guard 的机制，native 无对应物。

**persist 回写**：签名保留 ``persist`` 回调位（v1 同款——压缩在 reply 后完成，
runner 若不重存会话则压缩对存储不可见）；native 轨 runner 的会话落盘链路接好后
传入，当前为 None（仅日志可观测）。

决策模型无关：全程不触碰判官/决策模型任何属性。
"""
from __future__ import annotations

import asyncio
import logging
import time
import weakref
from typing import Any, Awaitable, Callable, Optional

from agentscope.middleware import MiddlewareBase

logger = logging.getLogger(__name__)

# ── 槽位状态（native 轨独立计数，不与 v1 的 _COMPACTION_IN_FLIGHT 共享——
# 两轨各自只在各自 agent 上跑，分开计数避免跨轨双算）──
_COMPACTION_SLOTS_MIN = 1
_COMPACTION_SLOTS_MAX = 4
_COMPACTION_DIVISOR = 4
_IN_FLIGHT = 0
_TASKS: set[asyncio.Task] = set()
_LIVE_AGENTS: "weakref.WeakSet" = weakref.WeakSet()


def native_compaction_slots() -> int:
    """How many compactions may run at once, from the current queue."""
    due = 0
    for agent in list(_LIVE_AGENTS):
        if getattr(agent, "_coapis_compaction_due", False):
            due += 1
    return min(
        _COMPACTION_SLOTS_MAX,
        max(_COMPACTION_SLOTS_MIN, due // _COMPACTION_DIVISOR),
    )


def _compaction_budget_seconds(agent: Any) -> float:
    """Wall-clock ceiling for one deferred compaction（v1 同款配置回退链）."""
    try:
        running = agent._agent_config.running
        cfg = running.light_context_config.context_compact_config
        return float(
            getattr(cfg, "compaction_global_timeout_seconds", 180.0),
        )
    except Exception:  # noqa: BLE001 - 配置形状不由我们拥有
        return 180.0


async def _run_native_compaction(
    agent: Any,
    persist: Optional[Callable[[], Awaitable[None]]],
) -> None:
    """The deferred compaction itself; never raises into the caller."""
    global _IN_FLIGHT
    name = getattr(agent, "name", "?")
    started = time.monotonic()
    budget = _compaction_budget_seconds(agent)
    agent._coapis_compaction_due = False
    try:
        await asyncio.wait_for(agent.compress_context(), timeout=budget)
        logger.info(
            "[Compaction][native] %s finished in %.1fs (budget %.0fs)",
            name,
            time.monotonic() - started,
            budget,
        )
        if persist is not None:
            try:
                await persist()
            except Exception:  # noqa: BLE001 - 回写失败不影响压缩结果
                logger.warning(
                    "[Compaction][native] %s persist callback failed",
                    name,
                    exc_info=True,
                )
    except asyncio.TimeoutError:
        agent._coapis_compaction_due = True
        logger.warning(
            "[Compaction][native] %s hit its %.0fs ceiling after %.1fs; "
            "retried after the next turn.",
            name,
            budget,
            time.monotonic() - started,
        )
    except asyncio.CancelledError:
        agent._coapis_compaction_due = True
        raise
    except Exception:  # noqa: BLE001 - 后台任务绝不向调用方抛
        agent._coapis_compaction_due = True
        logger.warning(
            "[Compaction][native] %s failed after %.1fs.",
            name,
            time.monotonic() - started,
            exc_info=True,
        )
    finally:
        # Never below zero（v1 同款护栏：直接调用/测试路径没有对应的增量）.
        _IN_FLIGHT = max(0, _IN_FLIGHT - 1)


def schedule_native_compaction(
    agent: Any,
    persist: Optional[Callable[[], Awaitable[None]]] = None,
) -> Optional[asyncio.Task]:
    """Run the compaction the reasoning loop deferred, off the user's turn.

    Returns the started task, or None when there is nothing to do (no compaction
    due, one already running for this agent, or the slot budget is spent).
    """
    global _IN_FLIGHT
    if agent is None or not getattr(agent, "_coapis_compaction_due", False):
        return None
    current = getattr(agent, "_coapis_compaction_task", None)
    if current is not None and not current.done():
        return None
    slots = native_compaction_slots()
    if _IN_FLIGHT >= slots:
        # Keep the flag set: the next turn gets the compaction.
        logger.info(
            "[Compaction][native] %s deferred: %d/%d compaction slots busy.",
            getattr(agent, "name", "?"),
            _IN_FLIGHT,
            slots,
        )
        return None

    _IN_FLIGHT += 1
    task = asyncio.create_task(_run_native_compaction(agent, persist))
    agent._coapis_compaction_task = task
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return task


class CompressionDeferMiddleware(MiddlewareBase):
    """reply 内的压缩触发一律延迟到 reply 结束后（B4 工作项 2）."""

    async def on_reply(self, agent: Any, input_kwargs: dict, next_handler: Any):
        _LIVE_AGENTS.add(agent)
        agent._coapis_in_reply = True
        try:
            async for event in next_handler():
                yield event
        finally:
            agent._coapis_in_reply = False
        # reply 已出：把 reasoning 循环里欠下的压缩挪到用户turn之外。
        try:
            schedule_native_compaction(agent)
        except Exception:  # noqa: BLE001 - 调度失败绝不断 reply
            logger.warning(
                "[Compaction][native] schedule failed for %s",
                getattr(agent, "name", "?"),
                exc_info=True,
            )

    async def on_compress_context(
        self,
        agent: Any,
        input_kwargs: dict,
        next_handler: Callable[..., Awaitable[None]],
    ) -> None:
        if getattr(agent, "_coapis_in_reply", False):
            agent._coapis_compaction_due = True
            logger.info(
                "[Compaction][native] %s deferring in-loop compression "
                "to post-reply.",
                getattr(agent, "name", "?"),
            )
            return
        await next_handler(**input_kwargs)