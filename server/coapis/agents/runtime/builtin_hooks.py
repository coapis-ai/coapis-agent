# -*- coding: utf-8 -*-
"""8 相位 Hook 总线的内置 hook（W2.7 从 v1 react_agent 抽出共享）。

v1（``CoApisAgent._register_runtime_hooks``）与 native（W2.7 桥接 mixin）
共用同一份注册逻辑，保证两轨的内置增强一致：

- ``_AuditLogHook``（POST_POST_PROCESS）：每相位审计落盘；
- ``_SceneEvolutionHook``（POST_EXECUTE）：场景共享记忆进化（分离任务，
  不拖慢回复）。

迁移原则：纯搬移——类体与 v1 原实现逐行一致（2026-12-22 W2.7 抽取）。
**v1 侧 react_agent._register_runtime_hooks 保持原样不动**（零回归优先），
本模块只供 native 轨使用；改 hook 行为时两处需同步（搜索
"_AuditLogHook"/"_SceneEvolutionHook" 可找到两份）。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)

__all__ = ["register_builtin_runtime_hooks"]


def register_builtin_runtime_hooks(manager: Any, agent: Any) -> None:
    """把内置 runtime hooks 注册进 8-Phase HookManager。

    内置 hook 先于同相位的用户注册 hook 运行。``agent`` 仅供
    ``_SceneEvolutionHook`` 取 ``agent.model``（场景进化引擎入参）。
    """
    from .hooks import (
        HookPhase,
        BaseHook,
        HookState,
    )

    class _AuditLogHook(BaseHook):
        builtin = True
        phase = HookPhase.POST_POST_PROCESS

        async def run(self, ctx):
            try:
                data = ctx.data or {}
                from ..tools.audit_log import audit_log
                await audit_log(
                    action="log",
                    actor=str(data.get("user_id") or data.get("agent_id") or "system"),
                    operation=f"agent.{ctx.phase.value.lower()}",
                    resource=str(data.get("agent_id") or ""),
                    result="success",
                    detail=f"latency_ms={data.get('latency_ms')} response_len={len(data.get('response', '') or '')}",
                )
            except Exception:
                pass
            return HookState.CONTINUE

    manager.register(_AuditLogHook())

    # Scene shared-memory evolution (POST_EXECUTE). A chat that runs inside
    # a scene evolves that scene's shared knowledge base. Scene identity is
    # passed explicitly by POST_EXECUTE. Non-scene chats are skipped, and
    # the work is detached so the reply is never delayed.
    _agent = agent

    class _SceneEvolutionHook(BaseHook):
        builtin = True
        phase = HookPhase.POST_EXECUTE

        async def run(self, ctx):
            data = ctx.data or {}
            scene_id = data.get("scene_id", "")
            message = data.get("message", "")
            response = data.get("response", "")
            if not scene_id or not message or not response:
                return HookState.CONTINUE
            # Personal memory is keyed by username (WORKSPACES_DIR /
            # username); request_context carries user_id, which the runner
            # resolves to the workspace owner.
            from ...evolution.scene_trigger import _run_scene_evolution  # 懒导入防循环
            asyncio.create_task(_run_scene_evolution(
                _agent,
                scene_id,
                data.get("scene_name", ""),
                message,
                response,
                data.get("username") or data.get("user_id") or "",
            ))
            return HookState.CONTINUE

    manager.register(_SceneEvolutionHook())