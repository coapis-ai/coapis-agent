# -*- coding: utf-8 -*-
# Copyright 2026 蜜蜂 & CoApis Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""原生轨循环闸迁移：ToolCallGuard + ReasoningLoopDetector 接线。

从 compat 轨迁入（镜像 ``tool_guard_mixin._acting`` 与
``react_agent.py`` 的 Reasoning loop detection 段），让循环保护卡片上
5 个旋钮（exact_dedup / empty_streak / session_warn / cycle_hint /
cycle_exit）在 native 轨真正生效：

- ``tool_guard_check``：on_acting 执行前短路检查（v1 的
  ``guard.check_and_dedup`` → 非 None 即不下发执行）。
- ``record_call``：on_acting 后置记账（v1 的 ``guard.record`` +
  ``det.observe_result``，空结果也要喂——"连续空/重复结果"正是
  停滞判据的输入）。
- ``run_loop_detection``：on_reasoning 模型产出后的停滞/打转判定
  （v1 的 ``check_and_detect``：hint → 注入提示；force_exit → 剥掉
  本轮 tool_call 块，等效 v1 剥 tool_use + tool_choice=none）。

设计纪律（与 compat 轨一致）：
- 全部函数吞异常——循环保护是增强项，绝不炸主链。
- 判定实例 per-session 挂 agent（``_native_tool_call_guard`` /
  ``_native_reasoning_loop_detector``），两个中间件共享同一 detector。
- 阈值走 ``_gate_thresholds()``（hub > env > 默认），本模块不读常量。
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from agentscope.message import (
    HintBlock,
    Msg,
    TextBlock,
    ThinkingBlock,
    ToolCallBlock,
)
from coapis.agents.utils.tool_call_guard import (
    ReasoningLoopDetector,
    ToolCallGuard,
)

logger = logging.getLogger(__name__)

# 提示文案与 compat 轨逐字一致（react_agent.py force_exit/hint 分支）。
_HINT_TEXT = (
    "[系统提示] 检测到重复推理模式，请换一种方式回答，"
    "或直接基于已有信息给出结论。"
)
_FORCE_EXIT_HINT = (
    "[系统提示] 检测到重复推理模式，本轮工具调用已被强制停止。"
    "请立即停止调用工具，用一段面向用户的文字汇报，按以下四点："
    "1) 已完成什么；2) 还没完成什么；3) 卡在哪一步、卡住的原因；"
    "4) 需要用户决定什么或提供什么。不要重复之前已做过的操作。"
)


# ── per-session 判定实例 ──────────────────────────────────────────────

def get_tool_guard(agent: Any) -> ToolCallGuard:
    """Per-session ToolCallGuard（懒创建挂 agent，v1 ``_get_tool_call_guard`` 同款）。"""
    guard = getattr(agent, "_native_tool_call_guard", None)
    if guard is None:
        guard = agent._native_tool_call_guard = ToolCallGuard()
    return guard


def get_detector(agent: Any) -> ReasoningLoopDetector:
    """Per-session ReasoningLoopDetector（acting 喂数与 reasoning 判定共享）。"""
    det = getattr(agent, "_native_reasoning_loop_detector", None)
    if det is None:
        det = agent._native_reasoning_loop_detector = ReasoningLoopDetector()
    return det


# ── on_acting 前置：dedup / 空结果硬阻断 ─────────────────────────────

def tool_guard_check(
    agent: Any,
    tool_call: Any,
    tool_name: str,
) -> Optional[str]:
    """执行前检查。None → 放行执行；str → 短路（策略文本作为工具结果下发）。

    镜像 v1 ``tool_guard_mixin._acting``：``check_and_dedup`` 命中即不下发。
    阈值（exact_dedup / empty_streak）与台账上报都在 ``check_and_dedup``
    内部完成，本函数不加戏。
    """
    try:
        from coapis.compat import tool_use_input

        params = tool_use_input(tool_call)
        return get_tool_guard(agent).check_and_dedup(tool_name, params)
    except Exception:  # noqa: BLE001 - guard 故障不挡执行
        logger.debug("tool guard check skipped", exc_info=True)
        return None


# ── on_acting 后置：记账 + 进展信号 ──────────────────────────────────

def record_call(
    agent: Any,
    tool_name: str,
    params: Any,
    result_text: str,
) -> None:
    """执行后记账：guard.record（session_warn/empty 计数）+ detector 喂数。

    镜像 v1 ``tool_guard_mixin._acting`` 后置段。空结果也要喂
    detector——"连续空/重复结果"正是停滞判据的输入。
    """
    try:
        get_tool_guard(agent).record(tool_name, params, result_text)
    except Exception:  # noqa: BLE001
        logger.debug("tool guard record skipped", exc_info=True)
    try:
        get_detector(agent).observe_result(tool_name, params, result_text or "")
    except Exception:  # noqa: BLE001
        logger.debug("loop detector observe skipped", exc_info=True)


# ── LoopGateChain 组装 + 失败签名闸 / 每轮预算（2026-12-26 审计补迁） ──

def ensure_loop_chain(agent: Any) -> Any:
    """Per-session 组装 LoopGateChain（``tool_guard_mixin._loop_gates`` 的
    native 对位）。

    compat 轨的链装配长在 ToolGuardMixin 里，native agent 不继承该 mixin →
    ``agent._loop_gate_chain`` 永远为 None，loop_guard_middleware 里的
    停止句观察 / 回合复位代码空转（2026-12-26 复核实锤）。这里补上与
    mixin 同款装配：阈值走 hub > env > 默认，会话身份四元组随
    ``_request_context``（构造期就绪）。幂等：已组装直接返回。
    """
    chain = getattr(agent, "_loop_gate_chain", None)
    if chain is not None:
        return chain
    try:
        from coapis.agents.loop_gates import GateThresholds, LoopGateChain

        ctx = getattr(agent, "_request_context", None) or {}
        hub = None
        try:
            getter = getattr(agent, "_decision_hub", None)
            hub = getter() if callable(getter) else None
        except Exception:  # noqa: BLE001
            hub = None
        if hub is None:
            # native 轨断链修复（2026-12-26 实测）：_decision_hub 是 v1
            # react_agent 的方法，native MRO 全链 0 命中——只认它的话治理卡
            # 保存的阈值永远到不了 native 闸（只有 env 生效）。回落到全局
            # 配置（决策中枢面板写的就是这份，保存即生效）。
            try:
                from coapis.decision.config import get_hub_config

                hub = get_hub_config()
            except Exception:  # noqa: BLE001
                hub = None
        chain = LoopGateChain(
            thresholds=GateThresholds.effective(hub),
            session_id=str(ctx.get("session_id", "") or ""),
            chat_id=str(ctx.get("chat_id", "") or ""),
            user_id=str(ctx.get("user_id", "") or ""),
            agent_id=str(ctx.get("agent_id", "") or ""),
        )
        agent._loop_gate_chain = chain
        return chain
    except Exception:  # noqa: BLE001 - 链装配失败按"无链"降级，不挡执行
        logger.debug("loop chain unavailable", exc_info=True)
        return None


def observe_tool_failure(agent: Any, tool_name: str, result_text: str) -> None:
    """失败签名闸（compat ``_observe_loop_failure`` 的 native 对位）。

    compat 行为：工具执行后按失败签名归因，同签名连败达 ``fail_streak``
    次 → 诊断提示追加进工具结果尾部；新签名另请求决策模型开处方
    （advisor）。native 对位有两处刻意差异：

    * 提示走 HintBlock 上下文通道——流式响应已下发给引擎、无法追改
      已 yield 的 chunk；与 force_exit hint 同款通道，模型下一轮可见；
    * advisor 处方暂不接线——native 轨没有 ``_loop_advise_pending``
      消费点，按决策模型依赖铁律（不可用即静默降级）随 W2.4 决策中枢
      事中改道一并接。
    """
    if not tool_name:
        return
    chain = ensure_loop_chain(agent)
    if chain is None:
        return
    try:
        verdict = chain.observe_failure(tool_name, result_text or "")
    except Exception:  # noqa: BLE001 - 失败闸是增强项，绝不炸主链
        logger.debug("loop failure gate observe failed", exc_info=True)
        return
    detail = str(getattr(verdict, "detail", "") or "") if verdict else ""
    if detail:
        _append_hint(agent, detail)


def check_round_budget(agent: Any, tool_name: str) -> bool:
    """每轮调用预算闸：True = 预算耗尽（本轮不再执行工具）。

    compat 对位 ``tool_guard_mixin._observe_loop_round``（默认关：
    预算 0 只计数不拦；治理页调大 round_budget 后 native 轨即刻生效）。
    """
    chain = ensure_loop_chain(agent)
    if chain is None:
        return False
    try:
        verdict = chain.observe_round(tool_name=tool_name)
        return bool(verdict is not None and verdict.is_blocking)
    except Exception:  # noqa: BLE001
        logger.debug("loop round budget observe failed", exc_info=True)
        return False
# ── on_reasoning：停滞 / 打转判定 ────────────────────────────────────

def run_loop_detection(agent: Any, msg: Msg) -> Msg:
    """模型产出后跑停滞/打转判定（镜像 v1 react_agent 检测段）。

    - ``hint`` → 注入换路提示（HintBlock 通道，与 auto-continue 同款）。
    - ``force_exit`` → 剥掉本轮 tool_call 块（工具不再执行，等效 v1
      剥 tool_use + tool_choice=none）+ 注入四段式汇报提示。
    永不抛异常、永不改主链产出结构（除 force_exit 剥块外原样返回）。
    """
    try:
        reasoning_text, tool_names = _extract_reasoning(msg)
        verdict = get_detector(agent).check_and_detect(reasoning_text, tool_names)
        if verdict == "force_exit":
            logger.warning(
                "Native loop guard force_exit: stripping tool_call blocks "
                "(no-progress loop detected)",
            )
            try:
                msg.content = [
                    b for b in msg.content
                    if not _is_tool_call_block(b)
                ]
            except Exception:  # noqa: BLE001 - 剥块失败按原样放行
                logger.debug("force_exit strip failed", exc_info=True)
            _append_hint(agent, _FORCE_EXIT_HINT)
        elif verdict == "hint":
            _append_hint(agent, _HINT_TEXT)
    except Exception:  # noqa: BLE001 - 判定是增强项，绝不炸主链
        logger.debug("native loop detection skipped", exc_info=True)
    return msg


def _block_type(b: Any) -> str:
    """块的类型标签。原生 pydantic 块读 ``type`` 属性；compat 尺子归一后
    的 ``CompatBlock``（dict 子类）读 ``type`` 键。实测（2026-12-26）：
    运行期 msg.content 里两种形态都出现过——原生 ToolCallBlock 的 type 是
    ``tool_call``，CompatBlock 归一后 tool_call 被改写成 ``tool_use``，
    所以 isinstance 单判据会漏，必须按类型标签双判。"""
    if isinstance(b, dict):
        return str(b.get("type", "") or "")
    return str(getattr(b, "type", "") or "")


def _is_tool_call_block(b: Any) -> bool:
    if isinstance(b, ToolCallBlock):
        return True
    return _block_type(b) in ("tool_call", "tool_use")


def _block_name(b: Any) -> str:
    if isinstance(b, dict):
        return str(b.get("name", "") or "")
    return str(getattr(b, "name", "") or "")


def _extract_reasoning(msg: Msg) -> tuple[str, list[str]]:
    """从模型产出消息提取（推理文本, 工具名列表）。

    镜像 v1：text/thinking 块拼为推理文本，tool_call 块取名字。
    """
    reasoning = ""
    tool_names: list[str] = []
    blocks = msg.content if isinstance(msg.content, list) else []
    for b in blocks:
        if _is_tool_call_block(b):
            tool_names.append(_block_name(b))
        elif isinstance(b, (TextBlock, ThinkingBlock)) or _block_type(b) in (
            "text", "thinking",
        ):
            reasoning += getattr(b, "text", "") or ""
    return reasoning, tool_names


def _append_hint(agent: Any, text: str) -> None:
    """原生官方 hint 通道（与 LoopGuardMiddleware._inject_auto_continue_hint 同款）。"""
    try:
        agent.state.append_context(
            getattr(agent, "name", "user"),
            [HintBlock(source="loop_guard", hint=text)],
        )
    except Exception:  # noqa: BLE001
        logger.debug("loop guard hint injection failed", exc_info=True)