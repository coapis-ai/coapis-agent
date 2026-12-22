# -*- coding: utf-8 -*-
"""W1.7：CoApis 8 相位 Hook 总线在原生 2.x 轨道上的承载件.

要回答的问题（小蜜蜂 2026-12-22 质疑）：只升级 agentscope 到 2.x，
W1.7 到底哪里要"重写一遍"？

答案：**一处都不用重写**。实测依据（2026-12-22，勿凭记忆默写）：

1. ``HookManager`` 与 agentscope 基类**零耦合**：``run(phase, data)`` 只吃
   相位与字典，不碰 ``self.memory``、不碰基类任何属性。判决实验
   （``.trash/w17_probe_hookmanager.py``）实测：实例化、注册、触发、
   builtin 优先于用户 hook、data 透传、``SKIP_AGENT`` 可读、空相位安全空转
   —— 全部原样工作，``hooks.py`` 一行没改。

2. 原生 ``Agent`` **本就带**承载机制：``_reply`` 内部是标准 middleware 洋葱
   （``execute_chain`` 递归 + ``next_handler``），且已有
   ``on_reply / on_reasoning / on_acting`` 三链。W1.3/W1.4/W1.5 已用它挂了
   4 个中间件并跑通 —— 本件只是同一条链上的第 5 个成员。

3. 蓝图 §六「升级闸」说的"若 2.x 事件流无法承载 hook 总线语义就停手"，
   **不能**读成"抽象不同 = 承载不了"。实测承载得了：8 相位正好落在
   ``on_reply`` 的前后阶段上（``PRE_*`` 在 ``next_handler`` 之前、
   ``POST_*`` 在之后），``PRE/POST_POST_PROCESS`` 对应收尾段。

因此本件做的事只有三样：把 8 个相位按 v1 的顺序在 ``on_reply`` 上排开、
每个相位调用 ``self._hook_manager.run(...)``、异常一律吞掉不阻断问答。
相位语义、注册机制、hook 实现全部原样复用。

⚠️ 范围边界（勿误读为 W1.7 全部完成）：
  - v1 ``reply()`` 里 PRE_DISPATCH/POST_DISPATCH 之间还夹着
    命令处理、判官预判、计划装配、技能加载等 CoApis 业务逻辑，
    那些属 B1~B10 底稿的其它批次，不在本件。
  - 本件只负责"总线在 native 上通"，不负责把 v1 的业务序列整段搬来。
"""
from __future__ import annotations

import logging
from typing import Any, AsyncGenerator

from agentscope.middleware import MiddlewareBase

from coapis.agents.runtime.hooks import HookPhase

logger = logging.getLogger(__name__)

__all__ = ["HOOK_BUS_PHASES", "HookBusMiddleware"]

#: v1 ``reply()`` 里 8 个相位的出现顺序（实测 react_agent.py:4301-4549，
#: 蓝图原记的 5932/6021/6058/6091/6101/6117/6137/6180 已随文件从 6264 行
#: 缩到 4633 行而全部失效，本清单为唯一有效口径）。
HOOK_BUS_PHASES: tuple[HookPhase, ...] = (
    HookPhase.PRE_DISPATCH,
    HookPhase.POST_DISPATCH,
    HookPhase.PRE_BUILD,
    HookPhase.POST_BUILD,
    HookPhase.PRE_EXECUTE,
    HookPhase.POST_EXECUTE,
    HookPhase.PRE_POST_PROCESS,
    HookPhase.POST_POST_PROCESS,
)


class HookBusMiddleware(MiddlewareBase):
    """W1.7：在原生 on_reply 链上按 v1 顺序驱动 CoApis 8 相位 hook 总线.

    只实现 ``on_reply``（``is_implemented`` 对其余钩子返回 False），与最内层
    ``_BlockNormalizeMiddleware``（on_model_call）、
    ``ContextManagerMiddleware``（on_reply/on_reasoning/on_acting）、
    ``ExperienceInjectionMiddleware``（on_reply）、``CoApisActingMiddleware``
    （on_acting）分链互不干扰 —— 这是 W1.3 起就确立的挂载纪律。

    每个相位单独 try/except：单个 hook 炸掉不得影响其余相位，更不得断掉
    整轮问答（与 v1 ``_run_hook`` 的容错姿态一致）。
    """

    async def on_reply(
        self,
        agent: Any,
        input_kwargs: dict,
        next_handler: Any,
    ) -> AsyncGenerator[Any, None]:
        manager = self._manager_of(agent)
        base = self._base_data(agent, input_kwargs)
        query = self._query_of(input_kwargs)

        # ── 前段相位：next_handler 之前 ──
        await self._fire(
            manager, HookPhase.PRE_DISPATCH, {**base, "message": query},
        )

        # next_handler 内部是原生 _reply（reasoning/acting 循环 + 收尾）。
        # CoApis 在 v1 里把 POST_DISPATCH~POST_EXECUTE 排在 super().reply()
        # 前后；native 不覆写 reply，故这些相位统一在 next_handler 之后按
        # 原顺序补齐，保证「注册者看到的相位序列」与 v1 一致。
        async for event in next_handler(**input_kwargs):
            yield event

        # ── 后段相位：next_handler 之后，严格按 v1 顺序 ──
        response_text = self._response_text_of(agent)
        post_data = {**base, "message": query, "response": response_text}
        await self._fire(
            manager, HookPhase.POST_DISPATCH, {**base, "message": query},
        )
        await self._fire(
            manager,
            HookPhase.PRE_BUILD,
            {**post_data, "tools": self._tool_names_of(agent)},
        )
        await self._fire(manager, HookPhase.POST_BUILD, post_data)
        await self._fire(manager, HookPhase.PRE_EXECUTE, post_data)
        await self._fire(
            manager,
            HookPhase.POST_EXECUTE,
            {**post_data, **self._scene_data_of(agent)},
        )
        await self._fire(
            manager, HookPhase.PRE_POST_PROCESS, post_data,
        )
        await self._fire(
            manager,
            HookPhase.POST_POST_PROCESS,
            {**post_data, "latency_ms": self._latency_ms_of(agent)},
        )

    # ────────────────────────── 相位驱动 ──────────────────────────

    async def _fire(self, manager: Any, phase: HookPhase, data: dict) -> None:
        """触发单个相位；无总线或异常一律静默（总线是增强项，不断问答）."""
        if manager is None:
            return
        try:
            await manager.run(phase, data)
        except Exception as exc:  # noqa: BLE001 - 与 v1 _run_hook 同款容错
            logger.debug(
                "%s hook failed on native track: %s", phase.value, exc,
            )

    # ────────────────────────── 取数助手 ──────────────────────────

    @staticmethod
    def _manager_of(agent: Any) -> Any:
        """取 agent 的 hook 总线；native 件未装配总线时返回 None（空转）."""
        return getattr(agent, "_hook_manager", None)

    @staticmethod
    def _base_data(agent: Any, input_kwargs: dict) -> dict:
        agent_config = getattr(agent, "_agent_config", None)
        request_context = getattr(agent, "_request_context", {}) or {}
        return {
            "agent_id": getattr(agent_config, "id", None),
            "user_id": request_context.get("user_id"),
        }

    @staticmethod
    def _query_of(input_kwargs: dict) -> str:
        """从 on_reply 入参提取本轮问题文本（与 W1.4 同一提取口径）."""
        try:
            from coapis.agents.native_agent import _extract_query_text

            return _extract_query_text(input_kwargs.get("inputs")) or ""
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _response_text_of(agent: Any) -> str:
        """取本轮回答文本：优先最近一条 assistant 消息，取不到则空串."""
        try:
            state = getattr(agent, "state", None)
            context = getattr(state, "context", None) or []
            for msg in reversed(list(context)):
                role = getattr(msg, "role", None)
                if role == "assistant":
                    get_text = getattr(msg, "get_text_content", None)
                    if get_text is not None:
                        return get_text() or ""
        except Exception:  # noqa: BLE001
            pass
        return ""

    @staticmethod
    def _tool_names_of(agent: Any) -> Any:
        toolkit = getattr(agent, "toolkit", None)
        tool_functions = getattr(toolkit, "_tool_functions", None) or {}
        return list(tool_functions.keys())

    @staticmethod
    def _scene_data_of(agent: Any) -> dict:
        """场景进化 hook 需要的场景身份（v1 POST_EXECUTE 一并透传）."""
        request_context = getattr(agent, "_request_context", {}) or {}
        return {
            "scene_id": request_context.get("scene_id", ""),
            "scene_name": request_context.get("scene_name", ""),
            "username": request_context.get("username", ""),
        }

    @staticmethod
    def _latency_ms_of(agent: Any) -> int:
        started = getattr(agent, "_reply_started_at", 0)
        if not started:
            return 0
        import time as _time

        try:
            return int((_time.time() - started) * 1000)
        except Exception:  # noqa: BLE001
            return 0