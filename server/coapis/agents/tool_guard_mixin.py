# -*- coding: utf-8 -*-
# -*- coding: utf-8 -*-
# Copyright 2026 蜜蜂 & CoApis Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Tool-guard mixin for CoApisAgent.

Provides ``_acting`` and ``_reasoning`` overrides that intercept
sensitive tool calls before execution, implementing the deny /
guard / approve flow.

Separated from ``react_agent.py`` to keep the main agent class
focused on lifecycle management.
"""
from __future__ import annotations

import asyncio
import json as _json
import logging
import uuid as _uuid
from typing import TYPE_CHECKING, Any, Literal

from coapis.compat import Msg, tool_use_input

from ..app.approvals.service import ApprovalActor
from ..security.tool_guard.models import (
    GuardSeverity,
    GuardThreatCategory,
    ToolGuardResult,
    GuardFinding,
)
from ..security.tool_guard.execution_level import ToolExecutionLevel
from ..security.tool_guard.i18n import _TOOL_GUARD_I18N
from ..constant import (
    TOOL_GUARD_APPROVAL_TIMEOUT_SECONDS,
    TOOL_GUARD_APPROVAL_HEARTBEAT_INTERVAL,
)

if TYPE_CHECKING:
    from coapis.app.approvals.models import PendingApproval
    from coapis.security.tool_guard.approval import ApprovalDecision

logger = logging.getLogger(__name__)

# ── 拦截哨兵（尾巴1：被拦下的工具卡在界面里显示绿色✅）─────────────
# 工具结果只有一条 ``output`` 字符串能到达前端卡片（``FunctionCallOutput``
# 只有 call_id / name / output 三个字段，没有 error 位），所以"这是被拦下
# 的"这件事只能随文本一起下发。前端 ``EnhancedToolCallCard`` 认出首行的
# 哨兵后，会把这一行剥掉，并把卡片渲染成 ⛔ 已拦下 + 拦截原因。
# 只下发给会渲染工具卡的控制台/网页通道，IM 通道（企微等）输出保持干净。
GUARD_BLOCK_SENTINEL = "[[coapis:tool-blocked]]"
GUARD_BLOCK_KIND_PLAN_PENDING = "plan_scope_pending"
GUARD_BLOCK_KIND_DENIED = "guard_denied"


def _guard_block_kind(guard_result: Any) -> str:
    """把拦截来源归一成前端能区分的 kind。"""
    try:
        findings = list(getattr(guard_result, "findings", None) or [])
    except Exception:  # pragma: no cover - 归一失败也只影响文案
        return GUARD_BLOCK_KIND_DENIED
    for finding in findings:
        rule_id = str(getattr(finding, "rule_id", "") or "")
        guardian = str(getattr(finding, "guardian", "") or "")
        if rule_id == "PLAN_SCOPE_PENDING" or guardian == "plan_scope":
            return GUARD_BLOCK_KIND_PLAN_PENDING
    return GUARD_BLOCK_KIND_DENIED


def _normalize_tool_guard_ui_lang(raw: Any) -> str:
    """Map language code to tool-guard UI bundle (en/zh/ru/ja)."""
    if not isinstance(raw, str) or not raw.strip():
        return "en"
    s = raw.strip().lower()
    if s in ("zh", "en", "ru", "ja"):
        return s
    for prefix in ("zh", "ru", "ja", "en"):
        if s.startswith(prefix):
            return prefix
    return "en"


def _tool_guard_t(lang: str, key: str) -> str:
    """Localized string for tool-guard user messages."""
    blob = _TOOL_GUARD_I18N.get(lang) or _TOOL_GUARD_I18N["en"]
    return blob.get(key) or _TOOL_GUARD_I18N["en"].get(key, key)


class _GuardAction:
    """Lightweight container for a guard decision made under lock."""

    __slots__ = ("kind", "tool_name", "tool_input", "guard_result")

    def __init__(
        self,
        kind: str,
        tool_name: str,
        tool_input: dict[str, Any],
        *,
        guard_result: Any = None,
    ) -> None:
        self.kind = kind
        self.tool_name = tool_name
        self.tool_input = tool_input
        self.guard_result = guard_result


def _append_guard_note(result: Any, note: str) -> None:
    """把闸的提示追加到工具结果尾部。

    只认本文件自己产出/消费的那种结果形状（dict + content 文本块列表）；
    形状不认识就直接放弃——宁可这次没提示，也不伪造一个模型看不懂的结果。
    """
    if not isinstance(result, dict):
        return
    content = result.get("content")
    if not isinstance(content, list):
        return
    content.append({"type": "text", "text": f"\n[循环闸提示] {note}"})


class ToolGuardMixin:
    """Mixin that adds tool-guard interception to a ReActAgent.

    At runtime this class is always combined with
    ``agentscope.agent.ReActAgent`` via MRO, so ``super()._acting``
    and ``super()._reasoning`` resolve to the concrete agent methods.
    """

    # ------------------------------------------------------------------
    # Lazy initialisation
    # ------------------------------------------------------------------

    def _init_tool_guard(self) -> None:
        """Lazy-init tool-guard components (called once)."""
        # C4: the unified engine is the ONLY guard engine. The legacy
        # ToolGuardEngine (rule_guardian + shell guardian chain) is retired,
        # so every decision — command rules, evasion, path layer, access
        # control — comes from one evaluator reading one config source.
        from coapis.security.tool_guard.unified_engine import get_unified_engine
        from coapis.app.approvals import ApprovalActor, get_approval_service

        self._tool_guard_engine = get_unified_engine()
        self._tool_guard_approval_service = get_approval_service()
        self._tool_guard_pending_info: dict | None = None
        self._tool_guard_lock = asyncio.Lock()

    def _ensure_tool_guard(self) -> None:
        if not hasattr(self, "_tool_guard_engine"):
            self._init_tool_guard()

    def _ensure_plan_tool_equipped(self, tool_name: str) -> None:
        """计划簿记工具按需装备（片0 · 计划收口）。

        懒注册把 finish_subtask 这类工具押在 plan-change hook 的触发时序上：
        hook 漏触发、或模型在计划建好之前抢跑调用时，toolkit 里查不到函数，
        直接 FunctionNotFoundError，计划收不了尾（2026-11-23 实测）。
        执行前兜一道：名字属于计划工具且尚未注册 → 立即装备。
        常驻 schema 成本为零，因此不必把工具提进 core 去换固定开销。
        """
        try:
            notebook = getattr(self, "plan_notebook", None)
            if notebook is None:
                return
            available = {fn.__name__: fn for fn in notebook.list_tools()}
        except Exception:  # pragma: no cover - 无计划本能力时静默跳过
            return
        if tool_name not in available:
            return
        toolkit = getattr(self, "toolkit", None)
        if toolkit is None or tool_name in getattr(toolkit, "tools", {}):
            return
        try:
            toolkit.register_tool_function(
                available[tool_name],
                namesake_strategy=getattr(
                    self,
                    "_namesake_strategy",
                    "override",
                ),
            )
            logger.info(
                "plan tool equipped on demand: %s",
                tool_name,
            )
        except Exception:
            logger.warning(
                "plan tool on-demand equip failed: %s",
                tool_name,
                exc_info=True,
            )

    def _plan_scope_covers(self, tool_name: str, tool_input: dict) -> bool:
        """是否被"已确认方案"的授权域覆盖（片0 · 方案授权域）。

        覆盖 → 本次动作免单独审批；破坏性动作与越界动作不覆盖，
        继续走正常审批流程。判定失败时按"不覆盖"处理（fail-open 到审批）。
        """
        session_id = str(self._request_context.get("session_id") or "")
        if not session_id:
            return False
        try:
            from coapis.plan.scope import evaluate_scope
        except Exception:  # pragma: no cover - 模块缺失时不影响主流程
            return False
        try:
            decision = evaluate_scope(session_id, tool_name, tool_input or {})
        except Exception:  # pragma: no cover
            logger.warning("plan-scope evaluation failed", exc_info=True)
            return False
        if decision.covered:
            logger.info(
                "plan-scope covered: tool=%s plan=%s session=%s (%s)",
                tool_name,
                decision.plan_id,
                session_id,
                decision.reason,
            )
            self._record_plan_scope_audit(tool_name, decision, approved=True)
            return True
        logger.debug(
            "plan-scope not covered: tool=%s session=%s (%s)",
            tool_name,
            session_id,
            decision.reason,
        )
        if decision.plan_id:
            self._record_plan_scope_audit(tool_name, decision, approved=False)
            self._observe_loop_plan_drift(tool_name, decision, tool_input)
            self._plan_scope_open_circuit(session_id, decision)
        return False

    def _plan_scope_open_circuit(self, session_id: str, decision: Any) -> None:
        """连续越界熔断（片0 · 方案授权域）。

        模型在同一方案里反复越界时，每次参数都不同，循环闸的"相同参数"
        尺子抓不到，只会一路挂起等审批、原地重试到超时（2026-11-23 实测
        30 分钟死循环）。累计越界达阈值就把方案置为 stalled，让后续越界
        动作走否决通道——模型会收到"停下来汇报"的明确指令，而不是无限重试。
        """
        try:
            from coapis.plan.scope import (
                PLAN_SCOPE_STRIKE_LIMIT,
                SCOPE_STATUS_EXECUTING,
                SCOPE_STATUS_STALLED,
                peek_scope,
            )
        except Exception:  # pragma: no cover - 模块缺失时不影响主流程
            return
        if decision.denials < PLAN_SCOPE_STRIKE_LIMIT:
            return
        scope = peek_scope(session_id)
        if scope is None or scope.status != SCOPE_STATUS_EXECUTING:
            return
        scope.status = SCOPE_STATUS_STALLED
        logger.warning(
            "plan-scope circuit open: plan=%s denials=%d session=%s",
            decision.plan_id,
            decision.denials,
            session_id,
        )

    def _plan_scope_veto(self, tool_name: str, tool_input: dict) -> Any:
        """执行域收口（stalled）时对有副作用的动作**留审批**而非硬拦死。

        计划级「等你确认」门已于 2026-12 撤除（小蜜蜂拍板）：待确认作用域不再
        在这里拦停，也不享受免审批面，动作一律回到既有审批分级逐条判断——
        低风险自动执行，高风险仍由审批卡拦下。这里只保留 stalled 一种拦停：
        那时已连续被拦、执行域收口，再放行只会越滚越大，必须让人介入。

        2026-12-15 修复（治"简单命令被拦还没审批"）：收口后原先走 auto_denied
        死路——用户连点"批准"的机会都没有，只能眼看任务卡死。改为 needs_approval
        走既有审批卡：用户可批准（执行）或拒绝/超时（拦下）。审批是阻塞等待 +
        超时兜底，模型不会因此空转重试；用户始终握有最终决定权，这正是"让人
        介入"的本意。每次否决仍写进治理台账并累计 strike。
        """
        session_id = str(self._request_context.get("session_id") or "")
        if not session_id:
            return None
        try:
            from coapis.plan.scope import (
                SCOPE_STATUS_STALLED,
                ScopeDecision,
                peek_scope,
            )
            from coapis.security.action_semantics import (
                ActionSemantics,
                classify_action,
                rank,
            )
            from uuid import uuid4
        except Exception:  # pragma: no cover - 模块缺失时不否决
            return None
        try:
            scope = peek_scope(session_id)
            # 只拦「执行域收口」。待确认（pending）不再在这里拦停：它拿不到免审批
            # 面，动作会落到下面的既有审批分级——低风险自动执行，高风险弹审批卡。
            if scope is None or scope.status != SCOPE_STATUS_STALLED:
                return None
            semantics = classify_action(tool_name, tool_input or {})
        except Exception:  # pragma: no cover - 判定失败回落审批链
            logger.warning("plan-scope veto check failed", exc_info=True)
            return None
        # 未确认的域不放行任何有副作用的动作：读类（READ/EXTERNAL_READ）
        # 照常放行，从本地写入起一律拦下——既不会把会话冻死，也不会让
        # 模型"先把三个文件写出来再说"。
        if rank(semantics) < rank(ActionSemantics.LOCAL_WRITE):
            return None
        title = str(getattr(scope, "title", "") or "")
        plan_id = getattr(scope, "plan_id", None)
        note = ("执行域已收口（连续被拦或计划被改名）。该动作超出已确认方案的范围，"
                "已转交用户审批：请用户批准后才会执行，不要自行反复重试。")
        logger.warning(
            "plan-scope veto -> approval: tool=%s session=%s plan=%s semantics=%s",
            tool_name,
            session_id,
            plan_id,
            semantics.value,
        )
        self._record_plan_scope_audit(
            tool_name,
            ScopeDecision(
                covered=False,
                reason=note,
                semantics=semantics,
                plan_id=plan_id,
            ),
            approved=False,
        )
        return _GuardAction(
            kind="needs_approval",
            tool_name=tool_name,
            tool_input=dict(tool_input or {}),
            guard_result=ToolGuardResult(
                tool_name=tool_name,
                params=dict(tool_input or {}),
                findings=[
                    GuardFinding(
                        id=f"plan-scope-{uuid4().hex[:12]}",
                        rule_id="PLAN_SCOPE_STALLED",
                        category=GuardThreatCategory.RESOURCE_ABUSE,
                        severity=GuardSeverity.HIGH,
                        title="方案执行域已收口，动作转交用户审批",
                        description=note,
                        tool_name=tool_name,
                        param_name="input",
                        matched_value=title[:200],
                        matched_pattern=None,
                        snippet=str(getattr(scope, "reason", "") or "")[:200],
                        remediation="该动作超出已确认方案范围，需用户批准：把动作与原因讲清楚，由用户在审批卡上确认",
                        guardian="plan_scope",
                    ),
                ],
                guardians_used=["plan_scope"],
            ),
        )

    def _record_plan_scope_audit(self, tool_name: str, decision, approved: bool) -> None:
        """把方案授权域的放行/回落写入审计日志（失败不影响主流程）。"""
        try:
            from .security.audit_logger import AuditLogger, create_audit_event

            ev = create_audit_event(
                event_type="tool_plan_scope",
                tool_name=tool_name,
                result="allowed" if approved else "fallback_to_approval",
                reason=decision.reason,
                metadata={
                    "plan_id": decision.plan_id,
                    "semantics": decision.semantics.value,
                },
            )
            AuditLogger.log(ev)
        except Exception:  # pragma: no cover - 审计不可用时静默
            pass

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _should_require_approval(self) -> bool:
        """``True`` when a ``session_id`` is available for approval."""
        return bool(self._request_context.get("session_id"))

    def _get_current_user_role(self) -> str:
        """Get current user's role from context.
        
        Returns:
            User role string (user/advanced/admin), defaults to 'user'
        """
        try:
            from coapis.config.context import get_current_user_role
            role = get_current_user_role()
            if role:
                return role
        except (ImportError, RuntimeError):
            pass
        return "user"

    def _get_tool_execution_level(self) -> ToolExecutionLevel:
        """Get current tool execution level.

        Priority:
        1. Explicit agent config (approval_level in agent.json)
        2. Role-based default (user=SMART, admin=AUTO)
        3. Fallback: AUTO
        """
        agent_config = getattr(self, "_agent_config", None)
        config_level = None

        if agent_config is not None:
            if isinstance(agent_config, dict):
                level_str = agent_config.get("approval_level")
            else:
                level_str = getattr(agent_config, "approval_level", None)
            if level_str:
                config_level = ToolExecutionLevel.from_config(level_str)

        # Apply role-based default when config doesn't specify
        from ..security.tool_guard.execution_level import get_effective_execution_level
        role = self._get_current_user_role()
        return get_effective_execution_level(config_level, role)

    def _tool_guard_ui_lang(self) -> str:
        """Locale for tool-guard alerts from agent language."""
        raw = getattr(self, "_language", None)
        if isinstance(raw, str) and raw.strip():
            return _normalize_tool_guard_ui_lang(raw)
        return "en"

    # ------------------------------------------------------------------
    # _acting override
    # ------------------------------------------------------------------

    def _get_tool_call_guard(self):
        """Get or create the per-session ToolCallGuard instance."""
        if not hasattr(self, "_tool_call_guard"):
            from .utils.tool_call_guard import ToolCallGuard
            self._tool_call_guard = ToolCallGuard()
        return self._tool_call_guard

    async def _acting(self, tool_call) -> dict | None:  # noqa: C901
        """Intercept sensitive tool calls before execution.

        1. **ToolCallGuard**: dedup and rate-limit check (NEW)
        2. If tool is in *denied_tools*, auto-deny unconditionally.
        3. If tool is in the guarded scope, check for a one-shot
           pre-approval, then run all guardians.
        4. For non-guarded tools, run only ``always_run`` guardians
           (e.g. sensitive file path checks).
        5. If findings exist, enter the approval flow.
        6. Otherwise, delegate to ``super()._acting``.

        The guard *decision* block is serialised via ``_tool_guard_lock``
        so that ``parallel_tool_calls=True`` does not cause state races
        on shared mixin attributes.  Actual tool execution (both
        pre-approved and non-guarded) runs **outside** the lock for
        true parallelism.
        """
        ctx = getattr(self, "_request_context", None) or {}

        # ── ToolCallGuard: programmatic dedup & rate limiting ──
        try:
            tool_name = getattr(tool_call, "name", "") or ""
            tool_input = tool_use_input(tool_call)
            guard = self._get_tool_call_guard()
            dedup_result = guard.check_and_dedup(tool_name, tool_input)
            self._observe_loop_dedup(dedup_result, tool_name)
            if dedup_result is not None:
                from coapis.compat import TextBlock
                from agentscope.tool import ToolResponse

                # If this is a strategy block or dedup warning, inject a structured system
                # prompt into memory so the LLM sees it in next reasoning and can adjust its plan
                if "[策略阻断]" in dedup_result or "[策略提示]" in dedup_result:
                    try:
                        from coapis.compat import Msg
                        block_hint = Msg(
                            "system",
                            f"[策略提示] 检测到工具 '{tool_name}' 的连续调用未产生有效结果或触发去重/限流保护。"
                            f"为避免无效循环，建议您：\n"
                            f"1. 调整输入参数或查询条件；\n"
                            f"2. 尝试使用其他相关工具或替代方法；\n"
                            f"3. 检查前置步骤的数据是否已更新或存在错误。",
                            "system",
                        )
                        await self.memory.add(block_hint)
                        logger.info(
                            "ToolCallGuard: injected strategy hint for %s into memory",
                            tool_name,
                        )
                    except Exception:
                        pass  # Non-blocking

                # Return dedup/warning as tool result directly
                return {
                    "content": [TextBlock(type="text", text=dedup_result)],
                    "metadata": {"tool_call_id": getattr(tool_call, "id", "")},
                }
        except Exception:
            pass  # Non-blocking: if guard unavailable, proceed
        # TODO: remove this
        if ctx.get("_headless_tool_guard", "true").lower() == "false":
            return await super()._acting(tool_call)  # type: ignore[misc]

        self._ensure_tool_guard()

        # ── ToolCallMonitor: behavioral blocking ──
        # Check if the user is blocked due to anomalous behavior patterns
        try:
            from ..security.tool_monitor import get_tool_call_monitor
            monitor = get_tool_call_monitor()
            username = ctx.get("username", "unknown")
            blocked, reason = monitor.should_block(username)
            if blocked:
                logger.warning(
                    "ToolCallMonitor blocked tool call for %s: %s",
                    username, reason,
                )
                # Write audit event for behavioral blocking
                try:
                    from .security.audit_logger import AuditLogger, create_audit_event
                    ev = create_audit_event(
                        event_type="tool_monitor_blocked",
                        tool_name=tool_name,
                        command=tool_input.get("command", ""),
                        result="blocked",
                        reason=reason,
                    )
                    ev.risk_level = "critical"
                    ev.confirm_result = "monitor_blocked"
                    AuditLogger.log(ev)
                except Exception:
                    pass
                return await super()._acting(tool_call)  # type: ignore[misc]
        except Exception:
            pass  # Non-blocking: if monitor unavailable, proceed

        action: _GuardAction | None = None
        async with self._tool_guard_lock:
            try:
                action = await self._decide_guard_action(tool_call)
            except Exception as exc:
                logger.warning(
                    "Tool guard check error (non-blocking): %s",
                    exc,
                    exc_info=True,
                )

        if action is not None:
            return await self._execute_guard_action(action, tool_call)

        result = await super()._acting(tool_call)  # type: ignore[misc]

        # ── Record tool call result for dedup cache ──
        try:
            tool_name = getattr(tool_call, "name", "") or ""
            tool_input = tool_use_input(tool_call)
            result_text = ""
            if result and isinstance(result, dict):
                content = result.get("content", [])
                if content:
                    for block in content:
                        if hasattr(block, "text"):
                            result_text += block.text
                        elif isinstance(block, dict):
                            result_text += block.get("text", "")
            if tool_name and result_text:
                self._get_tool_call_guard().record(
                    tool_name, tool_input, result_text,
                )
            # ③→④ 接线：失败签名观察。空输出也要观察（empty_result 是一类
            # 签名），所以不挂在 result_text 的 if 里。
            if tool_name:
                self._observe_loop_failure(tool_name, result_text, result)
                # 进展信号接线：喂 ReasoningLoopDetector（空结果也要喂——
                # "连续空/重复结果"正是停滞判据的输入）。观察件纪律：
                # 不改控制流，异常由外层 try 吞掉。
                det = getattr(self, "_reasoning_loop_detector", None)
                if det is None:
                    from .utils.tool_call_guard import ReasoningLoopDetector
                    det = self._reasoning_loop_detector = ReasoningLoopDetector()
                det.observe_result(tool_name, tool_input, result_text or "")
        except Exception:
            pass  # Non-blocking

        return result

    # pylint: disable=too-many-return-statements

    # ==================================================================
    # 循环闸观察链（B4）
    # ------------------------------------------------------------------
    # 闸链**不重造判定**：重复调用 / 空结果 / 思考停滞仍分别由
    # ToolCallGuard 与 ReasoningLoopDetector 判定；本链只做三件现成机制
    # 没有的事：归因稳定闸码、按门分桶计数、按门入台账（岗位 loop_gate）。
    # 承接的新增门只有"每轮调用预算"，默认关（预算 0 = 只计数不拦）。
    # ==================================================================

    def _loop_gates(self):
        """会话级闸链单例；异常一律返回 None，观察件不得影响主流程。"""
        chain = getattr(self, "_loop_gate_chain", None)
        if chain is not None:
            return chain
        try:
            from .loop_gates import GateThresholds, LoopGateChain

            ctx = getattr(self, "_request_context", None) or {}
            # 阈值走 hub 配置（A2）：改 decision_hub.json 即生效，不必重启。
            # 取不到配置时 hub=None，effective 退化为纯 env/默认，绝不抛。
            hub = None
            try:
                getter = getattr(self, "_decision_hub", None)
                hub = getter() if callable(getter) else None
            except Exception:  # pragma: no cover - 配置取不到不影响主链
                hub = None
            chain = LoopGateChain(
                thresholds=GateThresholds.effective(hub),
                session_id=str(ctx.get("session_id", "") or ""),
                chat_id=str(ctx.get("chat_id", "") or ""),
                user_id=str(ctx.get("user_id", "") or ""),
                agent_id=str(ctx.get("agent_id", "") or ""),
            )
            self._loop_gate_chain = chain
            return chain
        except Exception:  # pragma: no cover - 观察件不得影响主流程
            logger.debug("loop-gates chain unavailable", exc_info=True)
            return None

    def _observe_loop_dedup(self, text: str, tool_name: str) -> None:
        """把现成去重触发归因成闸码并计数（不改变返回给模型的内容）。"""
        try:
            chain = self._loop_gates()
        except Exception:  # pragma: no cover
            return
        if chain is None:
            return
        try:
            chain.observe_dedup(text, tool_name=tool_name)
        except Exception:  # pragma: no cover
            logger.debug("loop-gates observe_dedup failed", exc_info=True)

    def _observe_loop_failure(
        self,
        tool_name: str,
        output: str,
        result: Any = None,
    ) -> None:
        """③→④ 接线：失败签名命中才提示，新签名才请顾问开处方。

        和 `_observe_loop_round` 同一套纪律：观察件不改控制流、异常一律吞。
        差别在投递方式——工具结果已经产出，只能把提示追加到结果尾部（模型
        下一轮 reasoning 就能看到），不能像前置闸那样拦下调用。
        """
        chain = self._loop_gates()
        if chain is None:
            return
        try:
            verdict = chain.observe_failure(tool_name, output)
        except Exception:
            return
        if verdict is None:
            return
        if verdict.detail:
            _append_guard_note(result, verdict.detail)
        if verdict.code:
            # 同一个签名只惊动顾问一次：第 3、4、5 次只是重复报警，处方不会
            # 变，钱照付。顾问岗关着或没配决策模型时，fire_advisor 自己返回
            # None，这里只留一个请求位，不产生模型调用。
            seen = getattr(self, "_loop_advised_codes", None)
            if seen is None:
                seen = self._loop_advised_codes = set()
            if verdict.code not in seen:
                seen.add(verdict.code)
                self._loop_advise_pending = True

    def _take_loop_advice_request(self) -> bool:
        """消费一次"规则层请顾问看看"的请求（每轮最多消费一次）。"""
        pending = bool(getattr(self, "_loop_advise_pending", False))
        self._loop_advise_pending = False
        return pending

    def _observe_loop_round(self, tool_name: str) -> bool:
        """记录本轮调用；True 表示预算耗尽（本轮不再执行工具）。"""
        try:
            chain = self._loop_gates()
        except Exception:  # pragma: no cover
            return False
        if chain is None:
            return False
        try:
            verdict = chain.observe_round(tool_name=tool_name)
            return bool(verdict is not None and verdict.is_blocking)
        except Exception:  # pragma: no cover
            logger.debug("loop-gates observe_round failed", exc_info=True)
            return False

    def _observe_loop_plan_drift(self, tool_name: str, decision: Any,
                                 tool_input: dict | None = None) -> None:
        """计划越界的归因计数（判定仍由 _plan_scope_covers 做，不搬第二套）。"""
        try:
            chain = self._loop_gates()
        except Exception:  # pragma: no cover
            return
        if chain is None:
            return
        try:
            payload = tool_input or {}
            path = ""
            for key in ("file_path", "path", "abs_path", "target_path"):
                cand = str(payload.get(key, "") or "").strip()
                if cand:
                    path = cand
                    break
            chain.observe_plan_drift(
                getattr(decision, "approved_scope", None),
                tool_name,
                path=path,
            )
        except Exception:  # pragma: no cover
            logger.debug("loop-gates observe_plan_drift failed", exc_info=True)

    async def _decide_guard_action(
        self,
        tool_call: dict[str, Any],
    ) -> "_GuardAction | None":
        """Decide what guard action to take with execution level support.

        Returns a ``_GuardAction`` describing what to do, or ``None``
        to fall through to the default ``super()._acting`` path.
        No actual tool execution happens here.
        """
        engine = self._tool_guard_engine
        tool_name = str(tool_call.get("name", ""))
        tool_input = tool_use_input(tool_call)

        if not tool_name or not engine.enabled:
            return None

        # 循环闸·每轮调用预算（默认关：预算 0 只计数不拦）。命中即复用现成
        # auto_denied 通道降级——本轮不再执行工具，模型须转为文本汇报。
        if self._observe_loop_round(tool_name):
            logger.warning(
                "loop-gate: 本轮调用预算耗尽 tool=%s session=%s",
                tool_name,
                (getattr(self, "_request_context", None) or {}).get(
                    "session_id", "",
                ),
            )
            return _GuardAction(
                kind="auto_denied",
                tool_name=tool_name,
                tool_input=dict(tool_input),
                guard_result=None,
            )

        # 计划簿记工具按需装备（片0 · 计划收口）：懒注册把 finish_subtask 这类
        # 工具押在 plan-change hook 的触发时序上，hook 漏触发、或模型在计划建好
        # 之前抢跑调用时，toolkit 里查不到函数，直接 FunctionNotFoundError、
        # 计划收不了尾（2026-11-23 实测）。执行前兜一道，常驻 schema 成本为零。
        self._ensure_plan_tool_equipped(tool_name)

        # Get tool execution level and user role
        exec_level = self._get_tool_execution_level()
        user_role = self._get_current_user_role()

        # OFF mode: completely bypass guard
        if exec_level.is_disabled():
            logger.debug(
                "Tool guard: OFF mode, allowing tool '%s' without checks",
                tool_name,
            )
            return None

        # Check denied list (applies to all modes and all roles)
        if engine.is_denied(tool_name):
            logger.warning(
                "Tool guard: tool '%s' is in denied set, auto-denying "
                "(user=%s, role=%s)",
                tool_name,
                tool_name,
                user_role,
            )
            denied_result = engine.guard(tool_name, tool_input)
            return _GuardAction(
                "auto_denied",
                tool_name,
                tool_input,
                guard_result=denied_result,
            )

        # ── 方案授权域：已确认方案内、未越界的动作免单独审批 ──
        # 破坏性动作与越界动作不被覆盖，继续走下面的审批流程。
        if self._plan_scope_covers(tool_name, tool_input):
            return None

        # ── 方案未确认 → 否决有副作用的动作（F1 真拦）──────────────
        veto_action = self._plan_scope_veto(tool_name, tool_input)
        if veto_action is not None:
            return veto_action

        # ── InputGuardEngine: input content detection (ALL tools) ──
        # Detects prompt injection, data exfiltration, path traversal
        # across ALL tool inputs — not just shell commands.
        # Tool context awareness: non-shell tools skip command injection detection.
        ctx = getattr(self, "_request_context", None) or {}
        _ig_user = ctx.get("username", "")
        _ig_agent = ctx.get("agent_id", "")
        try:
            if not hasattr(self, "_input_guard_engine"):
                from ..security.input_guard.engine import InputGuardEngine
                self._input_guard_engine = InputGuardEngine()
            _ig_text = _json.dumps(tool_input, ensure_ascii=False) if tool_input else ""
            if _ig_text:
                _ig_result = self._input_guard_engine.check(
                    _ig_text, username=_ig_user, agent_id=_ig_agent, tool_name=tool_name,
                )
                if not _ig_result.is_safe:
                    _ig_findings = []
                    for _f in _ig_result.findings:
                        _ig_findings.append(GuardFinding(
                            id=_f.id,
                            rule_id=_f.rule_id,
                            category=GuardThreatCategory(_f.category.value),
                            severity=GuardSeverity(_f.severity.value),
                            title=_f.title,
                            description=_f.description,
                            tool_name=tool_name,
                            param_name="input",
                            matched_value=(_f.snippet or "")[:200],
                            matched_pattern=_f.matched_pattern,
                            snippet=_f.snippet,
                            remediation="Input content security violation",
                            guardian="input_guard_engine",
                        ))
                    logger.warning(
                        "InputGuardEngine: BLOCKED tool=%s findings=%d",
                        tool_name, len(_ig_findings),
                    )
                    return _GuardAction(
                        "auto_denied", tool_name, tool_input,
                        guard_result=ToolGuardResult(
                            tool_name=tool_name, params=tool_input,
                            findings=_ig_findings,
                            guardians_used=["input_guard_engine"],
                        ),
                    )
        except Exception as exc:
            logger.debug("InputGuardEngine error (non-blocking): %s", exc)

        # ── UnifiedToolGuardEngine: the single guard engine (C4) ──
        # Shell commands: command classification + global rules + evasion.
        # Every tool (shell or not): access control + file-path layer.
        # Input content detection (prompt injection / exfiltration) stays in
        # InputGuardEngine above.  The legacy engine chain is retired, so
        # exactly one evaluator produces exactly one decision per tool call.
        guard_result = None
        if tool_name:
            try:
                # Workspace-scoped demotion rules need the owner identity.
                _ug_ctx = getattr(self, "_request_context", None) or {}
                _ug_owner = _ug_ctx.get("user_id") or _ug_ctx.get("username", "")
                if _ug_owner:
                    engine._context["owner"] = _ug_owner

                _ue = engine.process_command(tool_name, tool_input)
                _ue_action = _ue.get("action", "allow")
                _ue_findings = [
                    GuardFinding(
                        id=f"unified-{_mr['id']}",
                        rule_id=_mr["id"],
                        category=GuardThreatCategory.COMMAND_INJECTION,
                        severity=GuardSeverity(_mr.get("severity", "HIGH")),
                        title=_mr["id"],
                        description=_mr.get("description", ""),
                        tool_name=tool_name,
                        param_name="command",
                        matched_value=_ue.get("command", "")[:200],
                        matched_pattern=_mr.get("matched_text", ""),
                        guardian="unified_tool_guard_engine",
                    )
                    for _mr in _ue.get("matched_rules", [])
                ]

                if _ue_action == "block":
                    logger.warning(
                        "UnifiedToolGuardEngine: BLOCK tool=%s level=%s reason=%s",
                        tool_name, _ue.get("level"), _ue.get("reason"),
                    )
                    return _GuardAction(
                        "auto_denied", tool_name, tool_input,
                        guard_result=ToolGuardResult(
                            tool_name=tool_name, params=tool_input,
                            findings=_ue_findings,
                            guardians_used=["unified_tool_guard_engine"],
                        ),
                    )
                if _ue_action == "confirm":
                    logger.info(
                        "UnifiedToolGuardEngine: CONFIRM tool=%s level=%s reason=%s",
                        tool_name, _ue.get("level"), _ue.get("reason"),
                    )
                    # Smart mode (admin): a plain "confirm" from the
                    # command-level policy is routine work (interpreters,
                    # package managers, git ...).  Auto-allow it when the
                    # rule is not high-risk (L0-L2) so document generation
                    # and other scripted tasks are not dead-ended in
                    # unattended chats.  L3/L4 keeps requiring approval.
                    _ue_level = str(_ue.get("level") or "")
                    if (
                        exec_level.is_smart_mode()
                        and user_role in ("admin", "superadmin")
                        and _ue_level in ("L0", "L1", "L2", "")
                    ):
                        logger.info(
                            "Tool guard: Admin smart-mode auto-allowing "
                            "confirmed tool '%s' (level: %s, reason: %s)",
                            tool_name, _ue_level or "-", _ue.get("reason"),
                        )
                        _ue["auto_allowed_by_smart_mode"] = True
                        _ue_action = "allow"
                    else:
                        return _GuardAction(
                            "needs_approval", tool_name, tool_input,
                            guard_result=ToolGuardResult(
                                tool_name=tool_name, params=tool_input,
                                findings=_ue_findings,
                                guardians_used=["unified_tool_guard_engine"],
                            ),
                        )
                # audit / allow → carry the very same evaluation into the
                # execution-level policy below (severity view).
                if _ue_action == "audit" or _ue.get(
                    "matched_rules",
                ) or _ue.get("evasion_flags"):
                    guard_result = engine.result_from_check(
                        tool_name, tool_input, _ue,
                    )
            except Exception as exc:
                logger.warning(
                    "UnifiedToolGuardEngine error (non-blocking): %s", exc,
                )

        # Admin smart mode: auto-allow low/medium risk for admin users
        if (
            user_role == "admin"
            and exec_level.is_smart_mode()
            and guard_result is not None
            and guard_result.max_severity
            in (GuardSeverity.INFO, GuardSeverity.LOW, GuardSeverity.MEDIUM)
        ):
            logger.info(
                "Tool guard: Admin auto-allowing tool '%s' "
                "(severity: %s, role: admin)",
                tool_name,
                guard_result.max_severity.value,
            )
            return None

        # STRICT mode: all tools need approval
        if exec_level.requires_approval_for_all_tools():
            if self._should_require_approval():
                # If no findings, create INFO-level finding for STRICT mode
                if guard_result is None or not guard_result.findings:
                    guard_result = self._create_info_guard_result(
                        tool_name,
                        tool_input,
                    )
                return _GuardAction(
                    "needs_approval",
                    tool_name,
                    tool_input,
                    guard_result=guard_result,
                )
            return None

        # No findings → tool executes normally
        if guard_result is None or not guard_result.findings:
            return None

        from coapis.security.tool_guard.utils import log_findings

        log_findings(tool_name, guard_result)

        # SMART mode: auto-allow low-risk findings
        if exec_level.is_smart_mode():
            max_sev = guard_result.max_severity
            if max_sev in (GuardSeverity.INFO, GuardSeverity.LOW):
                logger.info(
                    "Tool guard: SMART mode auto-allowing low-risk tool '%s' "
                    "(severity: %s)",
                    tool_name,
                    max_sev.value,
                )
                return None  # Allow

        # AUTO/SMART modes: medium+ risk needs approval
        if self._should_require_approval():
            return _GuardAction(
                "needs_approval",
                tool_name,
                tool_input,
                guard_result=guard_result,
            )

        return None

    def _create_risk_classifier_finding(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        classification: Any,
    ) -> ToolGuardResult:
        """Create a ToolGuardResult from CommandRiskClassifier CONFIRM result."""
        finding = GuardFinding(
            id="risk-classifier-confirm",
            rule_id="command_risk_classifier",
            category=GuardThreatCategory.COMMAND_INJECTION,
            severity=GuardSeverity.HIGH,
            title=f"Command Risk: CONFIRM ({classification.command_category.value})",
            description=classification.reason,
            tool_name=tool_name,
            param_name="command",
            matched_value=None,
            matched_pattern=None,
            snippet=None,
            remediation="User confirmation required for this command category",
            guardian="command_risk_classifier",
            metadata={
                "risk_level": classification.risk_level.value,
                "command_category": classification.command_category.value,
                "timeout_seconds": classification.timeout_seconds,
            },
        )

        return ToolGuardResult(
            tool_name=tool_name,
            params=tool_input,
            findings=[finding],
            guardians_used=["command_risk_classifier"],
        )

    def _log_approval_audit(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        guard_result,
        confirm_result: str,
    ) -> None:
        """Write an audit event for approval flow outcomes."""
        try:
            from .security.audit_logger import AuditLogger, create_audit_event
            risk_level = ""
            cmd_category = ""
            if guard_result is not None and guard_result.findings:
                for f in guard_result.findings:
                    if f.metadata:
                        risk_level = f.metadata.get("risk_level", risk_level)
                        cmd_category = f.metadata.get("command_category", cmd_category)
            ev = create_audit_event(
                event_type="tool_guard_approval",
                tool_name=tool_name,
                command=tool_input.get("command", ""),
                result=confirm_result,
                reason=f"approval {confirm_result}",
            )
            ev.risk_level = risk_level or "confirm"
            ev.command_category = cmd_category
            ev.confirm_result = confirm_result
            AuditLogger.log(ev)
        except Exception:
            pass

    def _create_info_guard_result(
        self,
        tool_name: str,
        tool_input: dict[str, Any],  # noqa: ARG002
    ) -> ToolGuardResult:
        """Create INFO-level guard result for STRICT mode."""
        finding = GuardFinding(
            id=str(_uuid.uuid4())[:8],
            rule_id="strict_mode",
            category=GuardThreatCategory.RESOURCE_ABUSE,
            severity=GuardSeverity.INFO,
            title="STRICT Mode Approval",
            description=(
                f"Tool '{tool_name}' requires approval in STRICT mode"
            ),
            tool_name=tool_name,
            param_name=None,
            matched_value=None,
            matched_pattern=None,
            snippet=None,
            remediation="Approve or deny this tool call",
            guardian="strict_mode",
            metadata={"reason": "strict_mode_enabled"},
        )

        return ToolGuardResult(
            tool_name=tool_name,
            params=tool_input,
            findings=[finding],
            guardians_used=["strict_mode"],
        )

    async def _execute_guard_action(
        self,
        action: "_GuardAction",
        tool_call: dict[str, Any],
    ) -> dict | None:
        """Execute the guard action decided under lock (runs outside lock)."""
        if action.kind == "auto_denied":
            return await self._acting_auto_denied(
                tool_call,
                action.tool_name,
                action.guard_result,
            )
        if action.kind == "needs_approval":
            return await self._acting_with_approval(
                tool_call,
                action.tool_name,
                action.guard_result,
            )
        return None

    # ------------------------------------------------------------------
    # Denied / Approval responses
    # ------------------------------------------------------------------

    async def _acting_auto_denied(
        self,
        tool_call: dict[str, Any],
        tool_name: str,
        guard_result=None,
    ) -> dict | None:
        """Auto-deny a tool call without offering approval."""
        from coapis.compat import ToolResultBlock
        from coapis.security.tool_guard.approval import (
            format_findings_summary,
        )

        # `tool_input` is referenced below (audit logging); it must be derived
        # from `tool_call` here — it is not a parameter of this method.
        tool_input = tool_use_input(tool_call) or {}

        lang = self._tool_guard_ui_lang()

        def tg(key: str) -> str:
            return _tool_guard_t(lang, key)

        if guard_result is not None and guard_result.findings:
            findings_text = format_findings_summary(guard_result)
            severity = guard_result.max_severity.value
            count = str(guard_result.findings_count)
        else:
            findings_text = f"- {tg('denied_list_msg')}"
            severity = tg("severity_denied")
            count = tg("na_count")

        # Adaptive format: markdown for supported channels, plain text otherwise
        channel = str(self._request_context.get("channel") or "")
        _MD_CHANNELS = {"wecom", "dingtalk", "discord", "telegram"}
        use_md = channel in _MD_CHANNELS or channel.startswith("wecom")

        if use_md:
            denied_text = (
                f"{tg('tool_blocked')}\n\n"
                f"- {tg('tool')}: `{tool_name}`\n"
                f"- {tg('severity')}: `{severity}`\n"
                f"- {tg('findings')}: `{count}`\n\n"
                f"{findings_text}\n\n"
                f"{tg('blocked_footer')}\n\n"
                f"---\n"
                f"**⛔ 此工具已被安全规则拦截。你必须立即停止当前任务，"
                f"不要尝试使用其他工具或方法来绕过。"
                f"此操作没有任何绕过路径：重试、修改参数或改用其他工具都只会被安全规则再次拦截。"
                f"请告知用户该操作已被拦截，并等待用户下一步指示。**"
            )
        else:
            denied_text = (
                f"{tg('tool_blocked')}\n\n"
                f"  {tg('tool')}: {tool_name}\n"
                f"  {tg('severity')}: {severity}\n"
                f"  {tg('findings')}: {count}\n\n"
                f"{findings_text}\n\n"
                f"{tg('blocked_footer')}\n\n"
                f"---\n"
                f"⛔ 此工具已被安全规则拦截。你必须立即停止当前任务，"
                f"不要尝试使用其他工具或方法来绕过。"
                f"此操作没有任何绕过路径：重试、修改参数或改用其他工具都只会被安全规则再次拦截。"
                f"请告知用户该操作已被拦截，并等待用户下一步指示。"
            )

        # 尾巴1：被拦下的工具以前在界面里显示绿色✅——前端只能看到一段文本，
        # 不知道"这个动作其实没执行"。这里给会渲染工具卡的通道下一枚哨兵，
        # 前端认出首行后剥掉它并把卡片画成 ⛔ 已拦下（附原因）。
        if not use_md:
            denied_text = (
                f"{GUARD_BLOCK_SENTINEL} kind="
                f"{_guard_block_kind(guard_result)}\n{denied_text}"
            )

        tool_res_msg = Msg(
            "system",
            [
                ToolResultBlock(
                    type="tool_result",
                    id=tool_call["id"],
                    name=tool_name,
                    output=[
                        {"type": "text", "text": denied_text},
                    ],
                ),
            ],
            "system",
        )

        await self.print(tool_res_msg, True)
        await self.memory.add(tool_res_msg)

        # Write audit event with risk classification fields
        try:
            from .security.audit_logger import AuditLogger, create_audit_event
            meta_extra = {}
            risk_level = ""
            cmd_category = ""
            if guard_result is not None and guard_result.findings:
                for f in guard_result.findings:
                    if f.metadata:
                        risk_level = f.metadata.get("risk_level", risk_level)
                        cmd_category = f.metadata.get("command_category", cmd_category)
            ev = create_audit_event(
                event_type="tool_guard_denied",
                tool_name=tool_name,
                command=tool_input.get("command", ""),
                result="denied",
                reason=f"auto_denied by tool guard",
                metadata=meta_extra,
            )
            ev.risk_level = risk_level or "block"
            ev.command_category = cmd_category
            ev.confirm_result = "denied"
            AuditLogger.log(ev)
        except Exception:
            pass

        return None

    async def _acting_with_approval(
        self,
        tool_call: dict[str, Any],
        tool_name: str,
        guard_result,
    ) -> dict | None:
        """Block and wait for user approval with heartbeat keep-alive.

        This method creates a Future, sends an approval request message to
        the user, then blocks waiting for the Future to be resolved by
        /approval approve or /approval deny command. During the wait,
        periodic heartbeat messages are sent to keep SSE connection alive.

        Works in all contexts (console, wecom, dingtalk, etc.) — the
        frontend polls /console/push-messages to discover pending
        approvals and renders interactive ApprovalCard widgets.
        """
        from coapis.security.tool_guard.approval import ApprovalDecision
        from coapis.config.session_context import get_current_chat_id

        # Audit logging below references `tool_input`; derive it from tool_call.
        tool_input = tool_use_input(tool_call) or {}

        session_id = str(self._request_context.get("session_id") or "")
        user_id = str(self._request_context.get("user_id") or "")
        channel = str(self._request_context.get("channel") or "")
        agent_id = str(self._request_context.get("agent_id", "unknown"))

        # Log approval request for all channels (streaming or not)
        logger.info(
            "Tool '%s' requires approval (level=L%d), channel=%s. "
            "Creating pending approval and waiting with heartbeat. "
            "Tool input: %s",
            tool_name,
            getattr(guard_result, 'level', 0) if hasattr(guard_result, 'level') else 0,
            channel,
            str(tool_call.get("input", {}))[:200],
        )

        # Get root_session_id for cross-session approval routing.
        # For console web chat, the actual chat UUID is stored in the
        # session context via set_current_chat_id(); the agent's
        # request_context only sees the channel-level session_id
        # (e.g. console:admin). The frontend polls by chat UUID, so we
        # must use that as the root_session_id for the ApprovalCard to
        # be discoverable. For other channels where current_chat_id is
        # not set, fall back to request_context.root_session_id or
        # session_id.
        current_chat_id = get_current_chat_id()
        
        # Debug: log session context
        logger.info(
            "[APPROVAL] Session context: "
            "current_chat_id=%s, "
            "request_context.session_id=%s, "
            "request_context.root_session_id=%s",
            current_chat_id,
            self._request_context.get("session_id"),
            self._request_context.get("root_session_id"),
        )
        
        root_session_id = str(
            current_chat_id
            or self._request_context.get("root_session_id")
            or session_id,
        )
        
        logger.info(
            "[APPROVAL] Using root_session_id=%s for approval request",
            root_session_id,
        )

        svc = self._tool_guard_approval_service
        tool_call_id = tool_call.get("id", "")

        # Cancel any stale pending approvals for this tool call
        if session_id and tool_call_id:
            await svc.cancel_stale_pending_for_tool_call(
                session_id,
                tool_call_id,
            )

        # Create pending approval with Future
        extra: dict[str, Any] = {"tool_call": tool_call}
        pending = await svc.create_pending(
            session_id=session_id,
            root_session_id=root_session_id,
            user_id=user_id,
            channel=channel,
            agent_id=agent_id,
            tool_name=tool_name,
            result=guard_result,
            timeout_seconds=TOOL_GUARD_APPROVAL_TIMEOUT_SECONDS,
            extra=extra,
        )
        
        logger.info(
            "[APPROVAL] Created pending approval: "
            "request_id=%s, "
            "session_id=%s, "
            "root_session_id=%s, "
            "tool_name=%s",
            pending.request_id[:8],
            pending.session_id,
            pending.root_session_id[:8] if pending.root_session_id else None,
            pending.tool_name,
        )

        # Send approval request message to user (with frontend metadata)
        await self._emit_waiting_for_approval_blocking(pending, guard_result)

        # **Block and wait** for approval decision with heartbeat
        try:
            decision = await self._wait_for_approval_with_heartbeat(
                pending.request_id,
                pending.future,
                timeout_seconds=TOOL_GUARD_APPROVAL_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            logger.error(
                "Wait for approval failed: %s",
                exc,
                exc_info=True,
            )
            decision = ApprovalDecision.TIMEOUT

        # Execute or deny based on decision
        if decision == ApprovalDecision.APPROVED:
            logger.info(
                "Tool '%s' approved by user, executing...",
                tool_name,
            )
            # Audit: approved
            self._log_approval_audit(tool_name, tool_input, guard_result, "approved")
            # Execute the tool
            return await super()._acting(tool_call)  # type: ignore[misc]
        elif decision == ApprovalDecision.DENIED:
            logger.info(
                "Tool '%s' denied by user",
                tool_name,
            )
            self._log_approval_audit(tool_name, tool_input, guard_result, "denied")
            return await self._acting_denied(
                tool_call,
                tool_name,
                guard_result,
            )
        else:  # TIMEOUT
            logger.warning(
                "Tool '%s' approval timeout (%ds)",
                tool_name,
                TOOL_GUARD_APPROVAL_TIMEOUT_SECONDS,
            )
            self._log_approval_audit(tool_name, tool_input, guard_result, "timeout")
            return await self._acting_timeout(
                tool_call,
                tool_name,
                guard_result,
            )

    # pylint: disable=unused-argument
    async def _wait_for_approval_with_heartbeat(
        self,
        request_id: str,
        future: "asyncio.Future[ApprovalDecision]",
        timeout_seconds: float,
        heartbeat_interval: float = (TOOL_GUARD_APPROVAL_HEARTBEAT_INTERVAL),
    ) -> "ApprovalDecision":
        """Wait for approval decision with timeout and cancellation support.

        Waits for approval Future while also listening for task cancellation.
        If the outer task is cancelled (e.g., user /stop), immediately
        auto-denies the approval and re-raises CancelledError.

        Args:
            request_id: Approval request ID
            future: Future to wait for
            timeout_seconds: Total timeout in seconds
            heartbeat_interval: Seconds between heartbeat messages

        Returns:
            ApprovalDecision (APPROVED/DENIED/TIMEOUT)
        """
        from coapis.compat import Msg
        from coapis.security.tool_guard.approval import (
            ApprovalDecision,
        )

        logger.debug(
            "[APPROVAL WAIT] Waiting for approval: request_id=%s "
            "timeout=%.0fs heartbeat=%.0fs",
            request_id[:8],
            timeout_seconds,
            heartbeat_interval,
        )

        # Create a wrapper task that can be cancelled
        async def wait_for_future():
            logger.debug(
                "[APPROVAL WAIT] wait_for_future started for request_id=%s",
                request_id[:8],
            )
            result = await future
            logger.debug(
                "[APPROVAL WAIT] wait_for_future completed for request_id=%s",
                request_id[:8],
            )
            return result

        wait_task = asyncio.create_task(wait_for_future())
        logger.debug(
            "[APPROVAL WAIT] Created wait_task for request_id=%s",
            request_id[:8],
        )

        # Heartbeat loop: send periodic keep-alive messages while waiting
        # for the approval Future to resolve. This keeps the SSE connection
        # alive so the frontend can continue receiving events.
        elapsed = 0.0
        try:
            while True:
                remaining = timeout_seconds - elapsed
                if remaining <= 0:
                    logger.warning(
                        "[APPROVAL WAIT] Timeout for request_id=%s "
                        "after %.0fs",
                        request_id[:8],
                        timeout_seconds,
                    )
                    wait_task.cancel()
                    # Persist the timeout on the record.  Without this the
                    # record stays ``pending`` forever, and every reader
                    # (push-messages poll, /approve) keeps handing the user a
                    # dead approval — the root of both "no card appears" and
                    # "/approve says approved but nothing happens".
                    try:
                        svc = self._tool_guard_approval_service
                        await svc.resolve_request(
                            request_id,
                            ApprovalDecision.TIMEOUT,
                            actor=ApprovalActor(source="agent"),
                        )
                    except Exception:  # pragma: no cover - defensive
                        logger.debug(
                            "[APPROVAL WAIT] Failed to persist timeout for "
                            "request_id=%s",
                            request_id[:8],
                            exc_info=True,
                        )
                    return ApprovalDecision.TIMEOUT

                chunk = min(heartbeat_interval, remaining)
                try:
                    decision = await asyncio.wait_for(
                        asyncio.shield(wait_task),
                        timeout=chunk,
                    )
                    # Future resolved — return decision
                    logger.info(
                        "[APPROVAL WAIT] Resolved request_id=%s "
                        "decision=%s elapsed=%.1fs",
                        request_id[:8],
                        decision.value
                        if hasattr(decision, "value")
                        else decision,
                        elapsed,
                    )
                    return decision
                except asyncio.TimeoutError:
                    # This chunk timed out — send heartbeat and continue
                    elapsed += chunk
                    try:
                        # W2.7 修复：print 是 async（react_agent.py:3220），
                        # 漏 await 会产生未等待协程告警且审批等待心跳
                        # 静默丢失（用户在审批等待期看不到任何反馈）。
                        # 2026-12-23 聊天全面验证探针实锤。
                        await self.print(
                            Msg(
                                role="assistant",
                                name=self.name,
                                content=(
                                    f"⏳ Waiting for approval... "
                                    f"({int(elapsed)}s/{int(timeout_seconds)}s)"
                                ),
                                metadata={
                                    "message_type": "tool_guard_heartbeat",
                                },
                            ),
                            False,
                        )
                    except Exception as hb_err:
                        logger.debug(
                            "[APPROVAL WAIT] Heartbeat send failed "
                            "(msg_queue disabled?): %s",
                            hb_err,
                        )
                    logger.debug(
                        "[APPROVAL WAIT] Heartbeat sent for "
                        "request_id=%s elapsed=%.0fs",
                        request_id[:8],
                        elapsed,
                    )
        except asyncio.CancelledError:
            # Task cancelled (e.g., user /stop or SSE disconnect)
            # Cancel the wait task and auto-deny the pending approval
            logger.debug(
                "[APPROVAL WAIT] CancelledError caught for request_id=%s, "
                "cancelling wait_task and auto-denying",
                request_id[:8],
            )
            wait_task.cancel()
            svc = self._tool_guard_approval_service
            await svc.resolve_request(
                request_id,
                ApprovalDecision.DENIED,
                actor=ApprovalActor(source="agent"),
            )
            logger.debug(
                "[APPROVAL WAIT] Auto-denied request_id=%s, re-raising "
                "CancelledError",
                request_id[:8],
            )
            # Re-raise to propagate cancellation
            raise

    async def _emit_waiting_for_approval_blocking(
        self,
        pending: "PendingApproval",
        guard_result: ToolGuardResult,
    ) -> None:
        """Emit approval request message with frontend metadata.

        The frontend will render this as an ApprovalCard with
        approve/deny buttons based on metadata.message_type.
        """
        from coapis.compat import TextBlock

        lang = self._tool_guard_ui_lang()
        tool_input = pending.extra.get("tool_call", {}).get("input", {})

        def tg(key: str) -> str:
            return _tool_guard_t(lang, key)

        # Format message text
        from coapis.security.tool_guard.approval import (
            format_findings_summary,
        )

        findings_text = format_findings_summary(guard_result)
        max_sev = guard_result.max_severity
        sev_emoji, sev_name = self._severity_emoji_and_localized_name(
            max_sev,
            lang,
        )

        params_text = _json.dumps(tool_input, ensure_ascii=False, indent=2)

        # Determine channel type for message format adaptation
        channel = str(self._request_context.get("channel") or "")
        # Channels that support native Markdown rendering
        _MD_CHANNELS = {"wecom", "dingtalk", "discord", "telegram"}
        # Telegram uses HTML internally but markdown_to_html covers it
        # Feishu/Weixin/QQ/Onebot/Xiaoyi: no native markdown
        use_markdown = channel in _MD_CHANNELS or channel.startswith("wecom")

        if use_markdown:
            message_text = (
                f"🛡️ **{tg('wait_title')}**\n\n"
                f"- {tg('tool')}: `{pending.tool_name}`\n"
                f"- {sev_emoji} {tg('severity')}: `{max_sev.value}` ({sev_name})\n"
                f"- {tg('findings')}: `{guard_result.findings_count}`\n"
                f"- {tg('risk_summary')}:\n{findings_text}\n\n"
                f"- {tg('parameters')}:\n```json\n{params_text}\n```\n\n"
                f"💡 **操作指令**\n"
                f"- 审批通过: `/approve` 或 `/approval approve`\n"
                f"- 拒绝执行: `/deny` 或 `/approval deny`\n"
                f"- 查看待审批: `/approval list`"
            )
        else:
            # Plain text format for non-markdown channels
            message_text = (
                f"🛡️ {tg('wait_title')}\n\n"
                f"  {tg('tool')}: {pending.tool_name}\n"
                f"  {sev_emoji} {tg('severity')}: {max_sev.value} ({sev_name})\n"
                f"  {tg('findings')}: {guard_result.findings_count}\n"
                f"  {tg('risk_summary')}:\n{findings_text}\n\n"
                f"  {tg('parameters')}:\n{params_text}\n\n"
                f"💡 操作指令\n"
                f"  审批通过: /approve 或 /approval approve\n"
                f"  拒绝执行: /deny 或 /approval deny\n"
                f"  查看待审批: /approval list"
            )

        # Create message with special metadata for frontend rendering
        msg = Msg(
            self.name,
            [TextBlock(type="text", text=message_text)],
            "assistant",
            metadata={
                # Frontend detection marker
                "message_type": "tool_guard_approval",
                "approval_request_id": pending.request_id,
                "session_id": pending.session_id,
                "agent_id": pending.agent_id,
                "tool_name": pending.tool_name,
                "severity": pending.severity,
                "findings_count": pending.findings_count,
                "findings_summary": pending.result_summary,
                "tool_params": tool_input,
                "created_at": pending.created_at,
            },
        )

        # Print to user but DO NOT add to memory
        # This is a temporary UI prompt, not part of conversation history
        await self.print(msg, True)

    async def _acting_denied(
        self,
        tool_call: dict[str, Any],
        tool_name: str,
        guard_result,
    ) -> dict | None:
        """Handle user denial of tool execution."""
        from coapis.compat import ToolResultBlock
        from coapis.security.tool_guard.approval import (
            format_findings_summary,
        )

        # Audit logging below references `tool_input`; derive it from tool_call.
        tool_input = tool_use_input(tool_call) or {}

        lang = self._tool_guard_ui_lang()

        def tg(key: str) -> str:
            return _tool_guard_t(lang, key)

        findings_text = (
            format_findings_summary(guard_result) if guard_result else ""
        )

        # Adaptive format: markdown for supported channels, plain text otherwise
        channel = str(self._request_context.get("channel") or "")
        _MD_CHANNELS = {"wecom", "dingtalk", "discord", "telegram"}
        use_md = channel in _MD_CHANNELS or channel.startswith("wecom")

        if use_md:
            denied_text = (
                f"🚫 **{tg('tool_blocked')}**\n\n"
                f"- {tg('tool')}: `{tool_name}`\n"
                f"- {tg('reason')}: {tg('reason_denied')}\n\n"
                f"{findings_text}\n\n"
                f"---\n"
                f"**⛔ 用户已明确拒绝此工具调用。你必须立即停止当前任务，"
                f"不要尝试使用其他工具或方法来绕过审批。"
                f"请直接告知用户该操作已被拒绝，并等待用户下一步指示。**"
            )
        else:
            denied_text = (
                f"🚫 {tg('tool_blocked')}\n\n"
                f"  {tg('tool')}: {tool_name}\n"
                f"  {tg('reason')}: {tg('reason_denied')}\n\n"
                f"{findings_text}\n\n"
                f"---\n"
                f"⛔ 用户已明确拒绝此工具调用。你必须立即停止当前任务，"
                f"不要尝试使用其他工具或方法来绕过审批。"
                f"请直接告知用户该操作已被拒绝，并等待用户下一步指示。"
            )

        tool_res_msg = Msg(
            "system",
            [
                ToolResultBlock(
                    type="tool_result",
                    id=tool_call["id"],
                    name=tool_name,
                    output=[{"type": "text", "text": denied_text}],
                ),
            ],
            "system",
        )

        await self.print(tool_res_msg, True)
        await self.memory.add(tool_res_msg)

        # Write audit event with risk classification fields
        try:
            from .security.audit_logger import AuditLogger, create_audit_event
            meta_extra = {}
            risk_level = ""
            cmd_category = ""
            if guard_result is not None and guard_result.findings:
                for f in guard_result.findings:
                    if f.metadata:
                        risk_level = f.metadata.get("risk_level", risk_level)
                        cmd_category = f.metadata.get("command_category", cmd_category)
            ev = create_audit_event(
                event_type="tool_guard_denied",
                tool_name=tool_name,
                command=tool_input.get("command", ""),
                result="denied",
                reason=f"auto_denied by tool guard",
                metadata=meta_extra,
            )
            ev.risk_level = risk_level or "block"
            ev.command_category = cmd_category
            ev.confirm_result = "denied"
            AuditLogger.log(ev)
        except Exception:
            pass

        return None

    async def _acting_timeout(
        self,
        tool_call: dict[str, Any],
        tool_name: str,
        guard_result,
    ) -> dict | None:
        """Handle approval timeout (auto-deny)."""
        from coapis.compat import ToolResultBlock
        from coapis.security.tool_guard.approval import (
            format_findings_summary,
        )

        # Audit logging below references `tool_input`; derive it from tool_call.
        tool_input = tool_use_input(tool_call) or {}

        lang = self._tool_guard_ui_lang()

        def tg(key: str) -> str:
            return _tool_guard_t(lang, key)

        findings_text = (
            format_findings_summary(guard_result) if guard_result else ""
        )

        reason_text = tg("reason_timeout").replace(
            "{timeout}",
            str(TOOL_GUARD_APPROVAL_TIMEOUT_SECONDS),
        )

        # Adaptive format: markdown for supported channels, plain text otherwise
        channel = str(self._request_context.get("channel") or "")
        _MD_CHANNELS = {"wecom", "dingtalk", "discord", "telegram"}
        use_md = channel in _MD_CHANNELS or channel.startswith("wecom")

        if use_md:
            timeout_text = (
                f"{tg('timeout_title')}\n\n"
                f"- {tg('tool')}: `{tool_name}`\n"
                f"- {tg('reason')}: {reason_text}\n\n"
                f"{findings_text}"
            )
        else:
            timeout_text = (
                f"{tg('timeout_title')}\n\n"
                f"  {tg('tool')}: {tool_name}\n"
                f"  {tg('reason')}: {reason_text}\n\n"
                f"{findings_text}"
            )

        tool_res_msg = Msg(
            "system",
            [
                ToolResultBlock(
                    type="tool_result",
                    id=tool_call["id"],
                    name=tool_name,
                    output=[{"type": "text", "text": timeout_text}],
                ),
            ],
            "system",
        )

        await self.print(tool_res_msg, True)
        await self.memory.add(tool_res_msg)

        # Write audit event with risk classification fields
        try:
            from .security.audit_logger import AuditLogger, create_audit_event
            meta_extra = {}
            risk_level = ""
            cmd_category = ""
            if guard_result is not None and guard_result.findings:
                for f in guard_result.findings:
                    if f.metadata:
                        risk_level = f.metadata.get("risk_level", risk_level)
                        cmd_category = f.metadata.get("command_category", cmd_category)
            ev = create_audit_event(
                event_type="tool_guard_denied",
                tool_name=tool_name,
                command=tool_input.get("command", ""),
                result="denied",
                reason=f"auto_denied by tool guard",
                metadata=meta_extra,
            )
            ev.risk_level = risk_level or "block"
            ev.command_category = cmd_category
            ev.confirm_result = "denied"
            AuditLogger.log(ev)
        except Exception:
            pass

        return None

    # ------------------------------------------------------------------
    # _reasoning override (guard-aware)
    # ------------------------------------------------------------------

    async def _reasoning(
        self,
        tool_choice: Literal["auto", "none", "required"] | None = None,
    ) -> Msg:
        """Delegate to parent ReActAgent reasoning.

        Tool guard approval is now handled synchronously in
        _acting_with_approval, so no special reasoning logic is needed.
        """
        return await super()._reasoning(  # type: ignore[misc]
            tool_choice=tool_choice,
        )

    @staticmethod
    def _severity_emoji_and_localized_name(
        severity: GuardSeverity,
        lang: str,
    ) -> tuple[str, str]:
        """Return (emoji, localized severity name) for the UI language."""
        high = (GuardSeverity.CRITICAL, GuardSeverity.HIGH)
        emoji = "🔴" if severity in high else "🟡"
        key = f"sev_{severity.value}"
        name = _tool_guard_t(lang, key)
        return emoji, name
