# -*- coding: utf-8 -*-
# Copyright 2026 蜜蜂 & CoApis Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""native 轨审批泵（W2.4 第二阶段，2026-12-30 安全审计 P0 整改）。

v1 ``ToolGuardMixin._acting_with_approval`` 的 native 对位。安全闸返回
confirm（L3/L4 + 规则命中）时，v1 轨转审批对话框并阻塞等待用户裁决；
native 轨此前 fail-closed 硬阻断（第一阶段权宜），pip/npm/git 等例行
高危操作被误杀。本模块补上审批泵，闸序与等待语义逐段镜像 v1：

1. 引擎裁决 dict → ``ToolGuardResult``（matched_rules → findings）
2. ``ApprovalService.create_pending``（与 v1 同进程单例 → 前端
   ApprovalCard 轮询 / 企微模板卡 / ``/approval`` 命令自动可见，
   轨道无关；console push-messages 读同一单例）
3. 审批提示 Msg（``metadata.message_type=tool_guard_approval`` +
   ``approval_request_id``）put 进 ``agent._msg_queue``
   （v1 ``print(msg, True)`` 对位；企微卡片分发器按 message_type
   匹配渲染按钮卡，``last=True`` 表示单条消息收尾，非流结束）
4. 心跳等待：``TOOL_GUARD_APPROVAL_TIMEOUT_SECONDS`` 总超时 +
   ``TOOL_GUARD_APPROVAL_HEARTBEAT_INTERVAL`` 周期心跳
   （``message_type=tool_guard_heartbeat``，v1 用 ``last=False``）
5. 裁决：APPROVED → 返回 None（中间件继续执行工具）；
   DENIED / TIMEOUT → 返回 error ToolResponse（喂回模型）
6. CancelledError（/stop、SSE 断开）→ 自动 DENIED + re-raise
   （v1 对位：不留僵尸 pending）
7. 超时落账：resolve_request(TIMEOUT)（v1 实锤教训：不落账则记录
   永远 pending，/approve 对着死审批空转）
8. 审计：``tool_guard_approval`` 事件（approved/denied/timeout）

fail-soft 纪律：队列发射失败不挡审批主链（前端轮询与 /approval 命令
仍可见可裁决，只是企微卡缺席）；泵自身异常由调用方
（acting_middleware）兜住，降级为第一阶段的硬阻断文本。
"""
from __future__ import annotations

import asyncio
import copy
import json as _json
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

__all__ = ["build_guard_result", "request_approval"]


# ─────────────────────────────────────────────────────────────────────────
# 引擎裁决 → ToolGuardResult
# ─────────────────────────────────────────────────────────────────────────


def build_guard_result(
    tool_name: str,
    params: dict,
    engine_result: dict,
) -> Any:
    """把 ``UnifiedToolGuardEngine.process_command`` 的裁决 dict 转成
    ``ToolGuardResult``（create_pending / 卡片摘要 / 审计都要它）。

    severity 取值：规则自带 severity 优先；否则按级别映射
    L4→CRITICAL、L3→HIGH、其余→MEDIUM。category 同理（规则缺省时
    落 COMMAND_INJECTION——审批分支的命中主体是命令规则）。
    """
    from coapis.security.tool_guard.models import (
        GuardFinding,
        GuardSeverity,
        GuardThreatCategory,
        ToolGuardResult,
    )

    level = str(engine_result.get("level") or "")
    reason = str(engine_result.get("reason") or "")
    fallback_sev = {
        "L4": GuardSeverity.CRITICAL,
        "L3": GuardSeverity.HIGH,
    }.get(level, GuardSeverity.MEDIUM)

    findings: list = []
    for idx, rule in enumerate(engine_result.get("matched_rules") or []):
        if not isinstance(rule, dict):
            continue
        rule_id = str(rule.get("id") or f"native-gate-{idx}")
        try:
            sev = GuardSeverity(str(rule.get("severity") or "").upper())
        except ValueError:
            sev = fallback_sev
        try:
            cat = GuardThreatCategory(str(rule.get("category") or ""))
        except ValueError:
            cat = GuardThreatCategory.COMMAND_INJECTION
        desc = str(rule.get("description") or rule_id)
        findings.append(
            GuardFinding(
                id=rule_id,
                rule_id=rule_id,
                category=cat,
                severity=sev,
                title=desc,
                description=desc if not reason else f"{desc}（{reason}）",
                tool_name=tool_name,
                param_name="command" if "command" in params else None,
                matched_value=str(rule.get("matched_text") or "") or None,
                remediation="用户审批通过后方可执行",
                guardian="unified_tool_guard_engine",
                metadata={"risk_level": level, "native_track": True},
            ),
        )

    if not findings:
        # 防御兜底：审批分支以「规则命中」为前提，正常不可达；
        # 真到这一步也要给出可展示的 finding，不让 create_pending 拿空结果。
        findings.append(
            GuardFinding(
                id="native-confirm",
                rule_id="native_confirm",
                category=GuardThreatCategory.COMMAND_INJECTION,
                severity=fallback_sev,
                title="命令安全策略要求审批",
                description=reason or "命中高危命令策略（L3/L4）",
                tool_name=tool_name,
                param_name="command" if "command" in params else None,
                remediation="用户审批通过后方可执行",
                guardian="unified_tool_guard_engine",
                metadata={"risk_level": level, "native_track": True},
            ),
        )

    return ToolGuardResult(
        tool_name=tool_name,
        params=params,
        findings=findings,
        guardians_used=["unified_tool_guard_engine"],
    )


# ─────────────────────────────────────────────────────────────────────────
# 消息发射（v1 print() 对位）
# ─────────────────────────────────────────────────────────────────────────


async def _emit(agent: Any, msg: Any, last: bool = True) -> bool:
    """把 Msg 放进 v1 队列契约 ``(Msg, last, speech)``。

    队列未启用 / 发射失败都只记 debug 日志：审批的权威可见面是
    ApprovalService（前端轮询 + /approval 命令），企微卡与心跳是增强
    面，缺席不挡主链（与 V1QueueEventPump._emit 同 doctrine）。
    """
    queue = getattr(agent, "_msg_queue", None)
    if queue is None or getattr(agent, "_disable_msg_queue", True):
        return False
    try:
        await queue.put((copy.deepcopy(msg), last, None))
        await asyncio.sleep(0)
        return True
    except Exception:  # noqa: BLE001
        logger.debug("native-approval: queue emit failed", exc_info=True)
        return False


def _ui_lang(agent: Any) -> str:
    """v1 ``_tool_guard_ui_lang`` 对位：agent 语言 → 规范化管理。"""
    raw = getattr(agent, "_language", None)
    if isinstance(raw, str) and raw.strip():
        try:
            from coapis.agents.tool_guard_mixin import (
                _normalize_tool_guard_ui_lang,
            )

            return _normalize_tool_guard_ui_lang(raw)
        except Exception:  # noqa: BLE001
            return raw.strip().lower()
    return "en"


def _t(lang: str, key: str) -> str:
    """v1 i18n 表复用（导入失败退化为 key 本身，不挡审批）。"""
    try:
        from coapis.agents.tool_guard_mixin import _tool_guard_t

        return _tool_guard_t(lang, key)
    except Exception:  # noqa: BLE001
        return key


def _severity_emoji_and_name(severity: Any, lang: str) -> tuple:
    """(emoji, 本地化名)——v1 ``_severity_emoji_and_localized_name`` 对位。"""
    value = str(getattr(severity, "value", severity) or "").upper()
    emoji = "🔴" if value in ("CRITICAL", "HIGH") else "🟡"
    return emoji, _t(lang, f"sev_{value}")


def _build_prompt_msg(
    agent: Any,
    pending: Any,
    guard_result: Any,
    tool_input: dict,
    channel: str,
) -> Any:
    """审批提示 Msg——文本与 metadata 逐字段镜像 v1
    ``_emit_waiting_for_approval_blocking``（企微卡分发器与前端
    ApprovalCard 都按这里的 metadata 渲染）。"""
    from agentscope.message import Msg, TextBlock

    lang = _ui_lang(agent)
    findings_text = _format_findings(guard_result)
    max_sev = getattr(guard_result, "max_severity", None)
    sev_emoji, sev_name = _severity_emoji_and_name(max_sev, lang)
    params_text = _json.dumps(tool_input, ensure_ascii=False, indent=2)
    tool_name = str(getattr(pending, "tool_name", ""))
    findings_count = int(getattr(pending, "findings_count", 0))
    severity = str(getattr(pending, "severity", "") or "medium")

    _MD_CHANNELS = {"wecom", "dingtalk", "discord", "telegram"}
    use_markdown = channel in _MD_CHANNELS or channel.startswith("wecom")

    if use_markdown:
        message_text = (
            f"🛡️ **{_t(lang, 'wait_title')}**\n\n"
            f"- {_t(lang, 'tool')}: `{tool_name}`\n"
            f"- {sev_emoji} {_t(lang, 'severity')}: "
            f"`{getattr(max_sev, 'value', max_sev)}` ({sev_name})\n"
            f"- {_t(lang, 'findings')}: `{findings_count}`\n"
            f"- {_t(lang, 'risk_summary')}:\n{findings_text}\n\n"
            f"- {_t(lang, 'parameters')}:\n```json\n{params_text}\n```\n\n"
            "💡 **操作指令**\n"
            "- 审批通过: `/approve` 或 `/approval approve`\n"
            "- 拒绝执行: `/deny` 或 `/approval deny`\n"
            "- 查看待审批: `/approval list`"
        )
    else:
        message_text = (
            f"🛡️ {_t(lang, 'wait_title')}\n\n"
            f"  {_t(lang, 'tool')}: {tool_name}\n"
            f"  {sev_emoji} {_t(lang, 'severity')}: "
            f"{getattr(max_sev, 'value', max_sev)} ({sev_name})\n"
            f"  {_t(lang, 'findings')}: {findings_count}\n"
            f"  {_t(lang, 'risk_summary')}:\n{findings_text}\n\n"
            f"  {_t(lang, 'parameters')}:\n{params_text}\n\n"
            "💡 操作指令\n"
            "  审批通过: /approve 或 /approval approve\n"
            "  拒绝执行: /deny 或 /approval deny\n"
            "  查看待审批: /approval list"
        )

    return Msg(
        name=str(getattr(agent, "name", "") or "CoApis"),
        content=[TextBlock(type="text", text=message_text)],
        role="assistant",
        metadata={
            "message_type": "tool_guard_approval",
            "approval_request_id": str(
                getattr(pending, "request_id", "") or "",
            ),
            "session_id": str(getattr(pending, "session_id", "") or ""),
            "agent_id": str(getattr(pending, "agent_id", "") or ""),
            "tool_name": tool_name,
            "severity": severity,
            "findings_count": findings_count,
            "findings_summary": str(
                getattr(pending, "result_summary", "") or "",
            ),
            "tool_params": tool_input,
            "created_at": float(getattr(pending, "created_at", 0.0) or 0.0),
        },
    )


def _format_findings(guard_result: Any) -> str:
    try:
        from coapis.security.tool_guard.approval import (
            format_findings_summary,
        )

        return format_findings_summary(guard_result)
    except Exception:  # noqa: BLE001
        return ""


def _build_heartbeat_msg(agent: Any, elapsed: float, timeout: float) -> Any:
    from agentscope.message import Msg, TextBlock

    return Msg(
        name=str(getattr(agent, "name", "") or "CoApis"),
        content=[
            TextBlock(
                type="text",
                text=(
                    f"⏳ Waiting for approval... "
                    f"({int(elapsed)}s/{int(timeout)}s)"
                ),
            ),
        ],
        role="assistant",
        metadata={"message_type": "tool_guard_heartbeat"},
    )


# ─────────────────────────────────────────────────────────────────────────
# 等待循环（v1 _wait_for_approval_with_heartbeat 对位）
# ─────────────────────────────────────────────────────────────────────────


async def _wait_decision(
    agent: Any,
    pending: Any,
    timeout_seconds: float,
    heartbeat_interval: float,
) -> Any:
    """心跳等待审批裁决。返回 ApprovalDecision；CancelledError 自动
    DENIED 后 re-raise（v1 对位：/stop 不留僵尸 pending）。"""
    from coapis.app.approvals.service import (
        ApprovalActor,
        get_approval_service,
    )
    from coapis.security.tool_guard.approval import ApprovalDecision

    request_id = str(pending.request_id)

    async def wait_for_future():
        return await pending.future

    wait_task = asyncio.create_task(wait_for_future())
    logger.info(
        "native-approval: waiting request_id=%s timeout=%.0fs heartbeat=%.0fs",
        request_id[:8],
        timeout_seconds,
        heartbeat_interval,
    )

    elapsed = 0.0
    try:
        while True:
            remaining = timeout_seconds - elapsed
            if remaining <= 0:
                logger.warning(
                    "native-approval: TIMEOUT request_id=%s after %.0fs",
                    request_id[:8],
                    timeout_seconds,
                )
                wait_task.cancel()
                # 超时必须落账（v1 实锤：不落账则记录永远 pending，
                # 前端与 /approve 对着死审批空转）。
                try:
                    svc = get_approval_service()
                    await svc.resolve_request(
                        request_id,
                        ApprovalDecision.TIMEOUT,
                        actor=ApprovalActor(source="agent"),
                    )
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "native-approval: persist timeout failed "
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
                logger.info(
                    "native-approval: RESOLVED request_id=%s decision=%s "
                    "elapsed=%.1fs",
                    request_id[:8],
                    getattr(decision, "value", decision),
                    elapsed,
                )
                return decision
            except asyncio.TimeoutError:
                elapsed += chunk
                try:
                    # v1 W2.7 教训：心跳发射失败不得中断等待。
                    await _emit(
                        agent,
                        _build_heartbeat_msg(agent, elapsed, timeout_seconds),
                        last=False,
                    )
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "native-approval: heartbeat emit failed "
                        "request_id=%s",
                        request_id[:8],
                        exc_info=True,
                    )
    except asyncio.CancelledError:
        logger.debug(
            "native-approval: CANCELLED request_id=%s → auto-deny",
            request_id[:8],
        )
        wait_task.cancel()
        try:
            svc = get_approval_service()
            await svc.resolve_request(
                request_id,
                ApprovalDecision.DENIED,
                actor=ApprovalActor(source="agent"),
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                "native-approval: auto-deny persist failed request_id=%s",
                request_id[:8],
                exc_info=True,
            )
        raise


# ─────────────────────────────────────────────────────────────────────────
# 审计（v1 _log_approval_audit 对位）
# ─────────────────────────────────────────────────────────────────────────


def _log_approval_audit(
    tool_name: str,
    tool_input: dict,
    guard_result: Any,
    confirm_result: str,
) -> None:
    try:
        from coapis.agents.security.audit_logger import (
            AuditLogger,
            create_audit_event,
        )

        risk_level = ""
        cmd_category = ""
        if guard_result is not None:
            for f in getattr(guard_result, "findings", None) or []:
                meta = getattr(f, "metadata", None) or {}
                if meta:
                    risk_level = meta.get("risk_level", risk_level)
                    cmd_category = meta.get("command_category", cmd_category)
        ev = create_audit_event(
            event_type="tool_guard_approval",
            tool_name=tool_name,
            command=str(tool_input.get("command", "")),
            result=confirm_result,
            reason=f"approval {confirm_result}",
        )
        ev.risk_level = risk_level or "confirm"
        ev.command_category = cmd_category
        ev.confirm_result = confirm_result
        AuditLogger.log(ev)
    except Exception:  # noqa: BLE001
        logger.debug("native-approval: audit log failed", exc_info=True)


# ─────────────────────────────────────────────────────────────────────────
# 主入口
# ─────────────────────────────────────────────────────────────────────────


async def request_approval(
    agent: Any,
    tool_call: Any,
    tool_name: str,
    details: dict,
) -> Optional[Any]:
    """审批泵主入口（acting_middleware 安全闸 confirm 分支调用）。

    返回 ``None`` → 用户已批准，调用方继续执行工具；
    返回 ``ToolResponse``（error 态）→ 拒绝/超时，调用方短路喂回模型。

    ``details`` 为安全闸 approval 分支的载荷：level / reason /
    engine_result（引擎裁决 dict）/ params / owner。
    """
    from coapis import constant
    from coapis.app.approvals.service import get_approval_service
    from coapis.compat import tool_use_input
    from coapis.config.session_context import get_current_chat_id
    from coapis.security.tool_guard.approval import ApprovalDecision

    ctx = getattr(agent, "_request_context", None) or {}
    session_id = str(ctx.get("session_id") or "")
    user_id = str(ctx.get("user_id") or ctx.get("username") or "")
    channel = str(ctx.get("channel") or "")
    agent_id = str(ctx.get("agent_id") or "unknown")

    tool_input = dict(tool_use_input(tool_call) or {})
    tool_call_id = str(getattr(tool_call, "id", "") or "")

    timeout_seconds = float(
        getattr(constant, "TOOL_GUARD_APPROVAL_TIMEOUT_SECONDS", 300.0),
    )
    heartbeat_interval = float(
        getattr(constant, "TOOL_GUARD_APPROVAL_HEARTBEAT_INTERVAL", 15.0),
    )

    engine_result = details.get("engine_result") or {}
    guard_result = build_guard_result(tool_name, tool_input, engine_result)

    # root_session_id：控制台网页聊天的真实 chat UUID 存在 session
    # context（v1 同款三保险回落链），ApprovalCard 靠它被发现。
    try:
        current_chat_id = get_current_chat_id()
    except Exception:  # noqa: BLE001
        current_chat_id = None
    root_session_id = str(
        current_chat_id
        or ctx.get("root_session_id")
        or session_id,
    )

    svc = get_approval_service()

    # 同一 tool_call 的陈旧 pending 先撤（v1 对位，防重复卡）。
    if session_id and tool_call_id:
        try:
            await svc.cancel_stale_pending_for_tool_call(
                session_id,
                tool_call_id,
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                "native-approval: cancel stale failed", exc_info=True,
            )

    extra: dict = {
        "tool_call": {
            "id": tool_call_id,
            "name": tool_name,
            "input": tool_input,
        },
    }
    pending = await svc.create_pending(
        session_id=session_id,
        root_session_id=root_session_id,
        user_id=user_id,
        channel=channel,
        agent_id=agent_id,
        tool_name=tool_name,
        result=guard_result,
        timeout_seconds=timeout_seconds,
        extra=extra,
    )
    logger.info(
        "native-approval: CREATED request_id=%s session=%s tool=%s "
        "level=%s user=%s channel=%s",
        pending.request_id[:8],
        session_id[:16],
        tool_name,
        details.get("level") or "-",
        user_id or "?",
        channel or "-",
    )

    # 审批提示入队（企微按钮卡 + 前端 ApprovalCard；v1 print(msg, True)）
    try:
        await _emit(
            agent,
            _build_prompt_msg(agent, pending, guard_result, tool_input, channel),
            last=True,
        )
    except Exception:  # noqa: BLE001
        logger.debug("native-approval: prompt emit failed", exc_info=True)

    decision = await _wait_decision(
        agent,
        pending,
        timeout_seconds,
        heartbeat_interval,
    )

    _log_approval_audit(
        tool_name,
        tool_input,
        guard_result,
        str(getattr(decision, "value", decision) or "unknown"),
    )

    if decision == ApprovalDecision.APPROVED:
        logger.info(
            "native-approval: APPROVED tool=%s request_id=%s → executing",
            tool_name,
            pending.request_id[:8],
        )
        return None

    findings_text = _format_findings(guard_result)
    cmd_echo = (
        f"\n被拒命令：`{tool_input['command']}`"
        if tool_input.get("command") else ""
    )
    if decision == ApprovalDecision.DENIED:
        logger.info(
            "native-approval: DENIED tool=%s request_id=%s",
            tool_name,
            pending.request_id[:8],
        )
        from agentscope.message import TextBlock
        from agentscope.tool import ToolResponse

        return ToolResponse(
            content=[
                TextBlock(
                    text=(
                        f"[审批拒绝] 用户拒绝执行工具 '{tool_name}'"
                        f"（request {pending.request_id[:8]}）。"
                        f"{cmd_echo}\n"
                        f"风险摘要：\n{findings_text}\n"
                        "请勿原样重试该操作；如确有必要，请把风险原样"
                        "告知用户，由用户本人决定。"
                    ),
                ),
            ],
            state="error",
        )

    # TIMEOUT（_wait_decision 已落账 timed_out）
    from agentscope.message import TextBlock
    from agentscope.tool import ToolResponse

    return ToolResponse(
        content=[
            TextBlock(
                text=(
                    f"[审批超时] 工具 '{tool_name}' 在 "
                    f"{int(timeout_seconds)} 秒内未获审批，已按默认拒绝"
                    f"处理（request {pending.request_id[:8]}，台账 timed_out）。"
                    f"{cmd_echo}\n"
                    f"风险摘要：\n{findings_text}\n"
                    "如仍需要该操作，请让用户重新发起，并在审批提示出现时"
                    "及时裁决。"
                ),
            ),
        ],
        state="error",
    )