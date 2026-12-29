# -*- coding: utf-8 -*-
"""B2b：循环三件套 + 触发台账的原生中间件承接。

v1 三件（``react_agent.py``，2026-12-23 实测锚点）迁到原生钩子：

1. ``_auto_continue_if_text_only``（2506）→ ``on_reasoning``：模型只回
   文字不调工具时，注入语言匹配的系统提示（尾部带上一轮文字摘录供自查），
   并**重入** ``next_handler`` 再推理，直至出现 tool_call 或到
   ``_MAX_EXTRA`` 上限。原生 2.x 实测 ``next_handler(**kwargs)`` 是可重复
   调用的闭包（``_agent.py:1694``），故无需 v1 的 ``super()._reasoning``
   循环体。提示走原生官方 hint 通道 ``state.append_context(name,
   [HintBlock])``（``_agent.py:1645`` tool_retries 同款），对应 v1 的
   ``_MemoryMark.HINT`` 语义。
2. ``_observe_loop_stop_phrase``（3363）→ 每轮 reasoning 流耗尽后把
   （推理文本, 工具名）喂 ``_loop_gate_chain.observe_stop_phrase``。
3. ``_reset_loop_gates``（3375）→ ``on_reply`` 开头复位观察链
   （flush/new_round/会话身份刷新）。

收尾两件（触发因果台账，v1 技能触发闭环的 native 对位）：

4. ``get_trigger_tracker().begin_turn()``（v1 ``react_agent.py:757``）
   → ``on_reply`` 开轮：结算上一轮结局、清空本轮作用域。
5. 原生 Skill viewer（``Toolkit.builtin_skill_viewer``，工具名默认
   "Skill"）命中 → ``on_acting`` 记 ``trigger_method=
   "native_skill_viewer"`` 台账——native 轨技能命中的对拍证据
   （对应 v1 ``[TriggerDebug]`` 日志口径）。

**重复工具失败检测不自建**：原生 ``InjectionConfig.tool_retries_limit``
（默认 3，``_config.py:289``）+ ``tool_retries_hint`` 已承接。

安全姿态与其余 CoApis 中间件一致：观察/记账全部 try/except 包裹，
增强项失效不得影响问答主链；重入推理抛异常时保留首轮响应（v1
``except: keep prior response`` 语义对拍）。
"""

from __future__ import annotations

import json
import logging
from typing import Any, AsyncGenerator

from agentscope.message import HintBlock, Msg
from coapis.agents import native_loop_detection as _nld
from agentscope.middleware import MiddlewareBase

logger = logging.getLogger(__name__)

__all__ = ["LoopGuardMiddleware"]

# v1 react_agent.py:2465-2489 常量逐字对拍（改这里须同步改 v1 侧）
_MAX_EXTRA = 2
_TAIL_CHARS = 600

_HINT_EN = (
    "<system-hint>"
    "Your previous assistant turn had text only (no tool calls). "
    "Use the trailing excerpt in <previous-assistant-tail> (if present) "
    "plus the conversation to decide in this **reasoning** step: if the "
    "user's task still needs tools, emit tool_use now; if it is fully "
    "done, reply with a short text only (no tools). "
    "Do not stop with plans or code fences alone when tools are still "
    "needed."
    "</system-hint>"
)

_HINT_ZH = (
    "<system-hint>"
    "上轮助手仅文字、未调工具。请结合上下文与 <previous-assistant-tail> "
    "（若有）在本轮推理中判断：仍需执行则立刻 tool；已完结则简短收尾。"
    "需要操作时勿只输出计划或代码块。"
    "</system-hint>"
)


def get_trigger_tracker() -> Any:  # pragma: no cover - 测试 monkeypatch 点
    from coapis.agents.utils.trigger_tracker import get_trigger_tracker as _g

    return _g()


def _tool_call_names(msg: Msg | None) -> list[str]:
    names: list[str] = []
    if msg is None:
        return names
    try:
        for block in msg.content:
            if getattr(block, "type", "") == "tool_call":
                names.append(str(getattr(block, "name", "") or ""))
    except Exception:  # noqa: BLE001 - 观察项不炸主链
        pass
    return [n for n in names if n]


class LoopGuardMiddleware(MiddlewareBase):
    """循环闸 + 触发台账（on_reply / on_reasoning / on_acting 三钩子）.

    继承 ``MiddlewareBase`` 是硬契约：原生 Agent 构造按
    ``is_implemented(hook)`` 分链（``_agent.py:235-253``），不继承则
    三钩子进不了链、装配直接 AttributeError。
    """

    # ── on_reply：开轮复位（v1 _reset_loop_gates + begin_turn）──────

    async def on_reply(
        self,
        agent: Any,
        input_kwargs: dict,
        next_handler: Any,
    ) -> AsyncGenerator:
        self._begin_turn(agent)
        self._reset_loop_gates(agent)
        async for item in next_handler():
            yield item

    @staticmethod
    def _begin_turn(agent: Any) -> None:
        try:
            get_trigger_tracker().begin_turn()
        except Exception:  # noqa: BLE001 - 台账是增强项
            logger.debug("loop_guard: begin_turn failed", exc_info=True)

    @staticmethod
    def _reset_loop_gates(agent: Any) -> None:
        """v1 react_agent.py:3375 _reset_loop_gates 语义对拍."""
        chain = _nld.ensure_loop_chain(agent)
        if chain is None:
            return
        try:
            chain.flush()
            chain.new_round()
            ctx = getattr(agent, "_request_context", None) or {}
            chain.session_id = str(ctx.get("session_id", "") or "")
            chain.chat_id = str(ctx.get("chat_id", "") or "")
            chain.user_id = str(ctx.get("user_id", "") or "")
            chain.agent_id = str(ctx.get("agent_id", "") or "")
        except Exception:  # noqa: BLE001
            logger.debug("loop_guard: reset failed", exc_info=True)

    # ── on_reasoning：停止句观察 + text-only 自动续跑 ──────────────

    async def on_reasoning(
        self,
        agent: Any,
        input_kwargs: dict,
        next_handler: Any,
    ) -> AsyncGenerator:
        msg: Msg | None = None
        async for item in next_handler():
            if isinstance(item, Msg):
                msg = item
                # 停滞/打转判定（自 compat 轨 react_agent 检测段迁入）：
                # hint 注入提示；force_exit 剥掉本轮 tool_call 块。
                item = _nld.run_loop_detection(agent, item)
            yield item

        self._observe_stop_phrase(agent, msg)

        # ── 防提前收工自检（波次1，2026-12-26）──────────────────────
        # 三态：off=与改动前逐字节一致；shadow=行为不变+后台入账攒数据；
        # enforce=判 done 跳过续跑、判 continue 注入完成标准自检提示。
        # 决策模型依赖铁律：槽位空/异常/弃权一律 fail-open 回退现行为。
        from . import loop_prestop

        try:
            _th = loop_prestop.current_thresholds(agent)
            _mode = str(getattr(_th, "prestop_mode", "off") or "off")
            if _mode not in ("off", "shadow", "enforce"):
                _mode = "off"
            _bound = (
                max(1, int(getattr(_th, "prestop_max", _MAX_EXTRA)))
                if _mode == "enforce"
                else _MAX_EXTRA
            )
        except Exception:  # noqa: BLE001 - 自检读取失败按 off，主链照旧
            _mode, _bound = "off", _MAX_EXTRA

        extra = 0
        while extra < _bound and self._auto_continue_allowed(agent, msg):
            extra += 1
            if _mode == "enforce":
                _verdict = await loop_prestop.judge_prestop(
                    agent, self._tail_context(msg),
                )
                if _verdict is not None:
                    _judgment = str(_verdict.get("judgment") or "abstain")
                    _gated = _judgment == "done"
                    self._record_prestop(agent, _verdict, _gated)
                    if _gated:
                        # 判"真完成"：不续跑，当前 text-only 即本轮结论
                        logger.info(
                            "LoopGuard prestop: done verdict, finalize "
                            "without continuation (%d round)", extra,
                        )
                        break
                    if _judgment == "continue":
                        self._inject_prestop_hint(agent, _verdict)
                    else:
                        # 弃权：generic hint 照旧（fail-open）
                        self._inject_auto_continue_hint(agent, msg)
                else:
                    # 槽位空（结构性不发射）或异常：回退现行为
                    self._inject_auto_continue_hint(agent, msg)
            else:
                self._inject_auto_continue_hint(agent, msg)
                if _mode == "shadow":
                    loop_prestop.fire_prestop_shadow(
                        agent,
                        self._tail_context(msg),
                        getattr(agent, "_loop_gate_chain", None),
                    )
            logger.info(
                "LoopGuard auto-continue: text-only (%d/%d, prestop=%s); "
                "hint + re-reasoning",
                extra,
                _bound,
                _mode,
            )
            try:
                next_msg: Msg | None = None
                async for item in next_handler():
                    if isinstance(item, Msg):
                        next_msg = item
                    yield item
                # 重入仍 text-only 则继续循环判定；拿到 tool_call 即收工
                msg = next_msg if next_msg is not None else msg
            except Exception:  # noqa: BLE001 - v1: 保留上一响应，不炸会话
                logger.warning(
                    "LoopGuard auto-continue re-reasoning failed; keeping "
                    "prior response",
                    exc_info=True,
                )
                break

        # 末轮观察（重入后的最终消息才是本轮结论）
        if extra:
            self._observe_stop_phrase(agent, msg)

    @staticmethod
    def _auto_continue_allowed(agent: Any, msg: Msg | None) -> bool:
        """v1 react_agent.py:2521-2532 闸门序对拍."""
        if msg is None:
            return False
        try:
            if msg.has_content_blocks("tool_call"):
                return False
            from coapis.plan.hints import should_skip_auto_continue

            if should_skip_auto_continue(
                getattr(agent, "plan_notebook", None),
            ):
                return False
            cfg = getattr(agent, "_agent_config", None)
            running = getattr(cfg, "running", None)
            if running is None or not getattr(
                running, "auto_continue_on_text_only", False,
            ):
                return False
            return True
        except Exception:  # noqa: BLE001 - 增强项失效按"不续跑"处理
            return False

    @classmethod
    def _inject_auto_continue_hint(cls, agent: Any, msg: Msg | None) -> None:
        """原生官方 hint 通道（_agent.py:1645 tool_retries 同款）."""
        try:
            hint_body = cls._system_hint(agent)
            tail = cls._tail_context(msg)
            if tail:
                hint_body += (
                    "\n\n<previous-assistant-tail>\n"
                    f"{tail}\n"
                    "</previous-assistant-tail>"
                )
            agent.state.append_context(
                getattr(agent, "name", "user"),
                [HintBlock(source="loop_guard", hint=hint_body)],
            )
        except Exception:  # noqa: BLE001
            logger.debug("loop_guard: hint injection failed", exc_info=True)

    @staticmethod
    def _record_prestop(agent: Any, verdict: dict, gated: bool) -> None:
        """自检判定入账（enforce 轨）。链缺席就留白，不炸主链。"""
        try:
            chain = getattr(agent, "_loop_gate_chain", None)
            if chain is None:
                return
            chain.observe_prestop(
                judgment=str(verdict.get("judgment") or "abstain"),
                layer=str(verdict.get("layer") or ""),
                evidence=str(verdict.get("evidence") or ""),
                gated=bool(gated),
                mode="enforce",
            )
        except Exception:  # noqa: BLE001 - 台账是增强项
            logger.debug("loop_guard: prestop record failed", exc_info=True)

    @classmethod
    def _inject_prestop_hint(cls, agent: Any, verdict: dict) -> None:
        """完成标准自检提示（enforce 判 continue）：原话目标+证据一起给。

        与 generic hint 的区别：generic 只说"别停"，这条把**判官点名的
        缺口**和**用户原话**塞回去，续跑才有靶子——这是自检闸的价值所在，
        不是换个文案再喊一遍"继续"。
        """
        try:
            try:
                query = str(getattr(agent, "_current_query", "") or "")[:600]
            except Exception:  # noqa: BLE001
                query = ""
            evidence = str(verdict.get("evidence") or "").strip()
            parts = ["自动续跑：完成度自检发现还有未完成的项。"]
            if query:
                parts.append(f"用户原话需求：{query}")
            if evidence:
                parts.append(f"自检指出缺口：{evidence}")
            parts.append("请继续工作直到真正完成，不要停在半成品上。")
            agent.state.append_context(
                getattr(agent, "name", "user"),
                [HintBlock(source="loop_prestop", hint="\n".join(parts))],
            )
        except Exception:  # noqa: BLE001
            logger.debug("loop_guard: prestop hint injection failed",
                         exc_info=True)

    @staticmethod
    def _system_hint(agent: Any) -> str:
        """v1 react_agent.py:2487 _auto_continue_system_hint 对拍."""
        cfg = getattr(agent, "_agent_config", None)
        raw_lang = getattr(cfg, "language", None)
        lang = (raw_lang or "").strip().lower()
        if lang == "zh":
            return _HINT_ZH
        return _HINT_EN

    @staticmethod
    def _tail_context(msg: Msg | None) -> str:
        """v1 react_agent.py:2496 _auto_continue_tail_context 对拍."""
        try:
            raw = msg.get_text_content() if msg is not None else ""
        except Exception:  # noqa: BLE001
            return ""
        text = (raw or "").strip()
        if not text:
            return ""
        if len(text) <= _TAIL_CHARS:
            return text
        return text[-_TAIL_CHARS:].lstrip()

    @staticmethod
    def _observe_stop_phrase(agent: Any, msg: Msg | None) -> None:
        """v1 react_agent.py:3363 _observe_loop_stop_phrase 对拍."""
        chain = _nld.ensure_loop_chain(agent)
        if chain is None or msg is None:
            return
        tool_names = _tool_call_names(msg)
        if not tool_names:
            return
        try:
            text = msg.get_text_content() or ""
            for name in tool_names:
                chain.observe_stop_phrase(text, tool_name=str(name))
        except Exception:  # noqa: BLE001
            logger.debug("loop_guard: observe_stop_phrase failed",
                         exc_info=True)

    # ── on_acting：Skill viewer 命中记账（触发台账 native 对位）────

    async def on_acting(
        self,
        agent: Any,
        input_kwargs: dict,
        next_handler: Any,
    ) -> AsyncGenerator:
        self._record_skill_hit(agent, input_kwargs.get("tool_call"))
        async for item in next_handler():
            yield item

    @staticmethod
    def _record_skill_hit(agent: Any, tool_call: Any) -> None:
        try:
            name = str(getattr(tool_call, "name", "") or "")
            if not name:
                return
            viewer = getattr(
                getattr(agent, "toolkit", None), "builtin_skill_viewer", None,
            )
            viewer_name = str(
                getattr(getattr(viewer, "tool", None), "name", "") or "",
            )
            if name != viewer_name:
                return
            raw_input = getattr(tool_call, "input", "")
            if isinstance(raw_input, str):
                skill_name = str(
                    json.loads(raw_input).get("skill", "") or "",
                )
            elif isinstance(raw_input, dict):
                skill_name = str(raw_input.get("skill", "") or "")
            else:
                skill_name = ""
            if not skill_name:
                return
            ctx = getattr(agent, "_request_context", None) or {}
            get_trigger_tracker().record_trigger_event(
                skill_name=skill_name,
                trigger_method="native_skill_viewer",
                matched_keywords=[],
                user_message=str(
                    getattr(agent, "_current_query", "") or "",
                ),
                agent=str(ctx.get("agent_id", "default")),
                user=str(ctx.get("username", "unknown")),
                session_id=str(ctx.get("session_id", "")),
                scene_id=str(ctx.get("scene_id", "")),
                workspace_id=str(ctx.get("workspace_id", "")),
            )
        except Exception:  # noqa: BLE001 - 记账是增强项，不炸工具执行
            logger.debug("loop_guard: skill hit record failed",
                         exc_info=True)