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

"""native 轨工具安全闸（W2.4 第一阶段迁移，2026-12-30 安全审计 P0）。

镜像 v1 ``ToolGuardMixin._acting`` 的三道安全闸到 native 轨。审计实锤：
三道闸（ToolCallMonitor 行为阻断 / InputGuardEngine 内容安全 /
UnifiedToolGuardEngine 命令策略+路径层）此前**只存在于 compat mixin**，
native 轨一道都没有——而 ``COAPIS_AGENT_NATIVE=1`` 自 2026-12-23 起就是
运行轨，等于整个工具安全策略层在真流量里空转 7 天。

闸序镜像 v1（位于 ToolCallGuard dedup 之后、循环闸之前）：

1. ``ToolCallMonitor.should_block``   → 硬阻断
2. ``InputGuardEngine.check``         → 硬阻断（is_safe=False）
3. ``UnifiedToolGuardEngine.process_command``：
   - ``block``   → 硬阻断
   - ``confirm`` → 分级处置：
       * L3/L4 且有命中规则（rm -rf、凭据文件等真危险）→ 审批泵
         （W2.4 第二阶段：native_approval_pump 镜像 v1 审批对话框——
         create_pending + 企微按钮卡/前端 ApprovalCard + /approval 裁决）
       * 其余（L0-L2 例行操作：pip/npm/git …）→ **shadow 放行** + 告警日志
         （W2.4 第二阶段接审批泵后转为真正确认流；现在硬拦会把正常
         工作流全部卡死）
   - ``audit`` / ``allow`` → 放行

返回契约（W2.4 第二阶段升级）：``None`` 放行；``("block", text)`` 硬阻断
短路（text 以 ``[策略阻断]`` 开头喂回模型）；``("approval", details)`` 转
审批泵（native_approval_pump.request_approval，v1 审批对话框对位）。

fail-open 原则与循环闸一致：闸自身故障不挡工具执行（记 debug 日志）；
但策略命中（block / 高危 confirm / IG 不安全 / monitor 阻断）一律短路。
"""
from __future__ import annotations

import json as _json
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)


def _get_input_guard(agent: Any):
    """解析单条用户消息检查用的 InputGuardEngine。

    agent 上预置的 ``_native_input_guard_engine`` 优先（测试/覆盖钩子，
    test_native_security_gates 的注入即走此路）。否则返回全局单例——
    与控制台 /input-guard 路由 CRUD、reload 的是同一实例——页面改规则
    立即生效。旧实现每 agent 新建 ``InputGuardEngine()`` 并缓存，构造时
    读一次 YAML，页面改动在 agent 重建/重启前到不了运行中的闸。
    """
    guard = getattr(agent, "_native_input_guard_engine", None)
    if guard is not None:
        return guard

    from coapis.security.input_guard.engine import get_input_guard_engine

    return get_input_guard_engine()


def security_gate_check(
    agent: Any,
    tool_call: Any,
    tool_name: str,
) -> Optional[Any]:
    """执行前安全三闸。

    None → 放行；("block", text) → 硬阻断短路；("approval", details) →
    转审批泵（details 含 level / reason / engine_result / params / owner）。"""
    try:
        from coapis.compat import tool_use_input

        params = tool_use_input(tool_call) or {}
        ctx = getattr(agent, "_request_context", None) or {}

        # v1 逃生舱对位：_headless_tool_guard=false 时跳过安全闸。
        if str(ctx.get("_headless_tool_guard", "true")).lower() == "false":
            return None

        username = str(ctx.get("username") or ctx.get("user_id") or "")

        # ── 1) ToolCallMonitor：行为模式阻断 ──
        try:
            from coapis.security.tool_monitor import get_tool_call_monitor

            blocked, reason = get_tool_call_monitor().should_block(
                username or "unknown",
            )
            if blocked:
                logger.warning(
                    "native-security: ToolCallMonitor block user=%s tool=%s",
                    username, tool_name,
                )
                return ("block", (
                    "[策略阻断] 账户因异常行为模式被临时限制（ToolCallMonitor）："
                    f"{reason}。请稍后重试或联系管理员。"
                ))
        except Exception:  # noqa: BLE001 - 闸故障不挡执行
            logger.debug("native-security: monitor gate skipped", exc_info=True)

        # 总开关对位（v1 ToolGuardMixin._decide_guard_action 入口同款语义）：
        # access_control.enabled=False 时跳过闸 2（InputGuard）与闸 3（统一引擎）；
        # 闸 1（ToolCallMonitor）在总开关之前、恒开（v1 同序）。
        try:
            from coapis.security.tool_guard.unified_engine import (
                get_unified_engine,
            )

            if not get_unified_engine().enabled:
                logger.debug(
                    "native-security: master switch off, gates 2/3 skipped "
                    "(monitor still active)",
                )
                return None
        except Exception:  # noqa: BLE001 - 开关读取故障落到后续闸（各自 fail-open）
            logger.debug(
                "native-security: enabled check skipped", exc_info=True,
            )

        # ── 2) InputGuardEngine：注入/外泄/路径穿越内容检测 ──
        try:
            text = _json.dumps(params, ensure_ascii=False) if params else ""
            if text:
                result = _get_input_guard(agent).check(
                    text,
                    username=username,
                    agent_id=str(ctx.get("agent_id") or ""),
                    tool_name=tool_name,
                )
                if not getattr(result, "is_safe", True):
                    findings = getattr(result, "findings", None) or []
                    top = findings[0] if findings else None
                    rule = getattr(top, "rule_id", "") or "input_guard"
                    title = getattr(top, "title", "") or "敏感内容"
                    logger.warning(
                        "native-security: InputGuard block tool=%s rule=%s",
                        tool_name, rule,
                    )
                    return ("block", (
                        f"[策略阻断] 工具 '{tool_name}' 的输入未通过内容安全检测"
                        f"（规则 {rule}：{title}）。请调整输入后重试；"
                        "不要原样重试敏感内容。"
                    ))
        except Exception:  # noqa: BLE001
            logger.debug("native-security: input guard skipped", exc_info=True)

        # ── 3) UnifiedToolGuardEngine：命令策略 + 路径层 + 跨工作区层 ──
        try:
            from coapis.security.tool_guard.unified_engine import get_unified_engine

            engine = get_unified_engine()
            owner = str(ctx.get("user_id") or ctx.get("username") or "")
            if owner:
                # v1 mixin 同款：每次调用前刷新 owner（单例上的会话身份）。
                engine._context["owner"] = owner
            ue = engine.process_command(tool_name, params)
            action = str(ue.get("action", "allow"))
            if action == "block":
                rules = ue.get("matched_rules") or []
                ids = ",".join(
                    str(r.get("id")) for r in rules[:3] if isinstance(r, dict)
                )
                logger.warning(
                    "native-security: engine BLOCK tool=%s reason=%s",
                    tool_name, ue.get("reason"),
                )
                return ("block", (
                    f"[策略阻断] 工具 '{tool_name}' 被安全策略禁止执行"
                    f"（规则 {ids or '-'}：{ue.get('reason', '')}）。"
                    "该操作命中高危命令/敏感路径黑名单，请改用安全方式；"
                    "确需执行时请把命令原样告知用户，由用户本人决定。"
                ))
            if action == "confirm":
                level = str(ue.get("level") or "")
                rules = ue.get("matched_rules") or []
                if level in ("L3", "L4") and rules:
                    ids = ",".join(
                        str(r.get("id")) for r in rules[:3] if isinstance(r, dict)
                    )
                    logger.warning(
                        "native-security: confirm-high -> approval pump "
                        "tool=%s level=%s rules=%s reason=%s user=%s",
                        tool_name, level, ids, ue.get("reason"), owner or "?",
                    )
                    return ("approval", {
                        "level": level,
                        "rule_ids": ids,
                        "reason": str(ue.get("reason") or ""),
                        "engine_result": ue,
                        "params": params,
                        "owner": owner,
                    })
                # L0-L2 / 无规则命中的 confirm：shadow 放行 + 告警留痕。
                logger.warning(
                    "native-security: confirm-shadow tool=%s level=%s "
                    "reason=%s user=%s",
                    tool_name, level or "-", ue.get("reason"), owner or "?",
                )
            # audit / allow → 放行（引擎内部已自行审计）
        except Exception:  # noqa: BLE001
            logger.debug("native-security: unified engine skipped", exc_info=True)

        return None
    except Exception:  # noqa: BLE001 - 安全闸故障不挡执行（与循环闸同 doctrine）
        logger.debug("native security gate skipped", exc_info=True)
        return None