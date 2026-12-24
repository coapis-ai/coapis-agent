"""B3 决策中枢 native 对位：DecisionHubMiddleware（on_reply / on_acting）.

对应 B5b 执行计划 B3 的工作项 2/4。工作项 1 的核实结论（2026-12-23 实测）：
决策网关调用底座**已经原生同构**——gateway 走 ProviderManager 的 compat
模型实例（含消毒/自愈/熔断/rule_fallback 分层台账），且 advisor 的单字契约
（``CONTINUE`` / ``ADJUST: 句子`` + evidence）无法映射原生 classifier 的
结构化题型（Binary/Choice/Score），按计划"覆盖不够则调用保留自有"执行，
本批不改调用底座。

v1 锚点对拍（react_agent.py；行号随提交漂移，用前 ``grep -n`` 现取）：

- ``_hub_fire_tool_gate``：每次动手前发射工具闸（发射即忘，绝不挡在动作
  前面；判出 reroute 注入提示影响**下一个**动作）。闸门/规则/预算/熔断/
  台账全在 :mod:`coapis.decision.hub_tool_gate` 与网关里——本中间件只做
  「发射与回调」，判定逻辑零复制。
- ``_hub_turn_clock_hook``：轮次计数（网关单轮预算按轮清账、"同一输入不
  重复判"按轮生效都依赖它）；坏数据当 1 重起，绝不抛。
- ``_note_turn_tool_call``：记本轮真正执行过的前 8 个工具名（计划回填
  消费）。native 计划生命周期属 B5（``acting_middleware.py`` 头注已声明
  「native 尚无该机制，本批不迁」）——本批只迁记账本体，claim/mark
  两调用留待 B5 接。

hint 注入通道：v1 是 ``memory.add(Msg system)``；native 对位用官方
``HintBlock`` 通道（``state.append_context``，与 ``loop_guard_middleware``
的 tool_retries hint 同款，_agent.py:1645 同一机制）——进上下文后下一轮
推理即可见，语义与 v1「影响下一个动作」一致。

**不迁项（均有明确归批）**：
- 预取 spawn 本体（v1 ``_start_judge_prefetch``）：消费点在 v1 reply 流程
  （计划闸 ``_prepare_plan_gate`` / 技能判档 ``_llm_classify_skills``），
  native 轨消费点尚不存在（计划闸=B5 计划甲、技能=B2a 规则层已承接）。
  无消费方的 spawn 是白烧决策模型往返，故本批只迁**编排基座**
  （:func:`spawn_prefetch` / :func:`await_prefetch` / :func:`cancel_prefetch`
  + 强引用集合），B5 落地时在消费点接线即启用。
- 不确定性检测 + 全局辅助改写：与 ``_hub_goal`` 语义一并对齐 B5
  （执行计划 B3 工作项 3 原文即挂钩 B5 工作项 5）。
- advisor 事中改道的发射时机：v1 在 reply 循环内发射，native 轨随 B5
  ``_hub_goal`` 对齐一并接。

决策模型依赖铁律：整条链是可选增益——hub 配置读不到/关闭/抛异常一律
静默放行，工具执行链绝不因决策中枢挂掉。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, AsyncGenerator

from agentscope.message import HintBlock

from agentscope.middleware import MiddlewareBase

logger = logging.getLogger(__name__)

# 一轮最多过闸几次工具（v1 ``_HUB_TOOL_GATE_CAP`` 对拍：判断本身不能变成
# 循环，v14 §4.4④）。
_HUB_TOOL_GATE_CAP = 12

#: 预取后台任务强引用集合（事件循环只存弱引用，没人持有的任务会被 GC——
#: v1 ``_PREFETCH_TASKS`` 同款教训）。
_PREFETCH_TASKS: set[asyncio.Task] = set()


class DecisionHubMiddleware(MiddlewareBase):
    """决策中枢 native 对位（on_reply 开轮 / on_acting 发射+记账）."""

    # ── on_reply：轮次时钟 + 过闸记账复位 ─────────────────────────

    async def on_reply(
        self,
        agent: Any,
        input_kwargs: dict,
        next_handler: Any,
    ) -> AsyncGenerator:
        self._bump_turn_clock(agent)
        self._reset_turn_records(agent)
        async for item in next_handler():
            yield item

    @staticmethod
    def _bump_turn_clock(agent: Any) -> None:
        """v1 ``_hub_turn_clock_hook`` 语义对拍：轮次号 +1，坏数据当 1 重起."""
        try:
            current = int(getattr(agent, "_turn_seq", 0) or 0)
        except (TypeError, ValueError):
            current = 0
        try:
            agent._turn_seq = current + 1
        except Exception:  # noqa: BLE001 - 计数是增强项
            logger.debug("decision_hub: turn clock failed", exc_info=True)

    @staticmethod
    def _reset_turn_records(agent: Any) -> None:
        """开轮复位：过闸流水与工具记账都是**每轮**账."""
        try:
            agent._hub_tool_calls = []
        except Exception:  # noqa: BLE001
            pass

    # ── on_acting：工具闸发射（发射即忘）+ 本轮工具记账 ────────────

    async def on_acting(
        self,
        agent: Any,
        input_kwargs: dict,
        next_handler: Any,
    ) -> AsyncGenerator:
        tool_call = input_kwargs.get("tool_call")
        self._fire_tool_gate(agent, tool_call)
        self._note_turn_tool_call(agent, tool_call)
        async for item in next_handler():
            yield item

    def _fire_tool_gate(self, agent: Any, tool_call: Any) -> None:
        """v1 ``_hub_fire_tool_gate`` 对拍：任何异常全吞——工具执行链
        不能因为判断中枢挂掉（决策模型依赖铁律的发射侧）."""
        try:
            from ..decision.config import get_hub_config
            from ..decision.hub_tool_gate import (
                args_digest,
                fire_tool_gate,
                should_gate,
            )

            hub = get_hub_config()
            tool_name = str(getattr(tool_call, "name", "") or "")
            if not tool_name or not should_gate(hub, tool_name):
                return
            calls = getattr(agent, "_hub_tool_calls", None)
            if not isinstance(calls, list):
                calls = []
                agent._hub_tool_calls = calls
            digest = args_digest(tool_call)
            recent = list(calls)
            calls.append((tool_name, digest))
            if len(calls) > _HUB_TOOL_GATE_CAP:
                return  # 本轮判够了，剩下的直接放行
            scope = self._decision_scope(agent)
            if not scope.get("user_id"):
                return
            fire_tool_gate(
                goal=str(getattr(agent, "_hub_goal", "") or ""),
                tool_name=tool_name,
                digest=digest,
                recent=recent,
                scope=scope,
                hub=hub,
                skills=getattr(agent, "_on_demand_skill_summaries", None),
                # 闭包塞 agent：网关在后台任务里回调，回调侧没有
                # self/agent 引用可用（v1 靠绑定方法，native 用闭包对位）。
                on_verdict=lambda verdict, _agent=agent: self._on_tool_gate_hint(
                    verdict, _agent,
                ),
            )
        except Exception:  # noqa: BLE001
            logger.debug("[Hub] native tool gate fire skipped", exc_info=True)

    @staticmethod
    def _decision_scope(agent: Any) -> dict[str, Any]:
        """v1 ``_decision_scope`` 取值口径对拍：``_request_context`` → 空串.

        绝不返回 None、绝不用字面量 "auto"——台账要分得清"没配"与
        "取不到"（v14 §4.3 三条铁律）。
        """
        ctx = getattr(agent, "_request_context", None)
        if not isinstance(ctx, dict):
            ctx = {}
        return {
            "user_id": str(ctx.get("user_id", "") or ""),
            "session_id": str(ctx.get("session_id", "") or ""),
            "chat_id": str(ctx.get("chat_id", "") or ""),
            "agent_id": str(ctx.get("agent_id", "") or ""),
            "username": str(ctx.get("username", "") or ""),
        }

    @staticmethod
    def _on_tool_gate_hint(verdict: dict[str, Any], agent: Any) -> None:
        """工具闸判出 reroute → HintBlock 进上下文（影响下一个动作）.

        v1 对拍 ``_on_tool_gate_hint``：只有 ``reroute`` 会注入；提示前缀
        写清来源是工具闸（与方向纠察的提示在日志与上下文里分得开）。
        """
        try:
            if not isinstance(verdict, dict) or verdict.get("verdict") != "reroute":
                return
            why = str(verdict.get("why") or "").strip()
            tool = str(verdict.get("tool") or "").strip()
            hint = (
                "<coapis-route-change>工具闸提示："
                + (f"下一步改用 {tool}" if tool else "停止当前做法，回到用户要的东西")
                + (f"（依据：{why}）" if why else "")
                + " 请按此调整下一步；若与用户要求冲突，以用户要求为准。"
                "</coapis-route-change>"
            )
            agent.state.append_context(
                getattr(agent, "name", "user"),
                [HintBlock(source="hub_tool_gate", hint=hint)],
            )
            logger.info("[Hub] 工具闸 reroute 提示已注入 tool=%s", tool or "?")
        except Exception:  # noqa: BLE001
            logger.debug("decision_hub: hint injection failed", exc_info=True)

    @staticmethod
    def _note_turn_tool_call(agent: Any, tool_call: Any) -> None:
        """v1 ``_note_turn_tool_call`` 记账本体：只记名字、只留前 8 个.

        计划认领（claim_plan_for_turn / mark_plan_turn_touched）属 v1 回合态
        ``_qp_plan_turn`` 机制，native 尚无——留待 B5，此处显式不迁。
        """
        try:
            name = str(getattr(tool_call, "name", "") or "")
            calls = getattr(agent, "_turn_tool_calls", None)
            if not isinstance(calls, list):
                calls = []
                agent._turn_tool_calls = calls
            if len(calls) < 8:
                calls.append(name or "unknown")
        except Exception:  # noqa: BLE001 - 记账是增强项
            logger.debug("decision_hub: tool call note failed", exc_info=True)


# ── 预取编排基座（B5 接线即用；本批不 spawn——native 轨暂无消费点）──


def spawn_prefetch(agent: Any, key: str, coro: Any) -> asyncio.Task | None:
    """v1 ``_spawn_prefetch`` 对拍：后台任务要有强引用，否则被 GC."""
    try:
        task = asyncio.create_task(coro)
    except RuntimeError:  # 无事件循环
        return None
    _PREFETCH_TASKS.add(task)
    task.add_done_callback(_PREFETCH_TASKS.discard)
    tasks = getattr(agent, "_prefetch_tasks", None)
    if not isinstance(tasks, dict):
        tasks = {}
        agent._prefetch_tasks = tasks
    tasks[key] = task
    return task


def cancel_prefetch(agent: Any, key: str, why: str = "") -> None:
    """v1 ``_cancel_prefetch`` 对拍：消费方已自行判出 → 取消省一次往返."""
    tasks = getattr(agent, "_prefetch_tasks", None)
    task = (tasks or {}).get(key) if isinstance(tasks, dict) else None
    if task is not None and not task.done():
        task.cancel()
        if why:
            logger.info("[Prefetch] 取消 %s 预判：%s", key, why)
    if isinstance(tasks, dict):
        tasks.pop(key, None)


async def await_prefetch(agent: Any, key: str, fallback: Any) -> Any:
    """v1 ``_await_prefetch`` 对拍：消费预判结果，缺失/出问题原路补判.

    ``fallback`` 是"没有预判可用时该怎么判"的**协程工厂**——绝不因为加了
    预判而少判一次（决策模型依赖铁律的消费侧）。
    """
    task = (getattr(agent, "_prefetch_tasks", None) or {}).get(key)
    if task is None:
        return await fallback()
    started = time.perf_counter()
    try:
        result = await asyncio.shield(task)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - 预判自身出问题 → 原路补判
        logger.debug("[Prefetch] %s 预判失败，改走同步判断", key, exc_info=True)
        return await fallback()
    waits = getattr(agent, "_prefetch_wait_ms", None)
    if not isinstance(waits, dict):
        waits = {}
        agent._prefetch_wait_ms = waits
    waits[key] = int((time.perf_counter() - started) * 1000)
    logger.info("[Prefetch] %s 预判到手（等待 %dms）", key, waits[key])
    return result