# -*- coding: utf-8 -*-
"""B5b W1.4 — native middleware components for the 2.x agent kernel.

``ThinkingBudgetMiddleware`` lifts the "apply the thinking shape before the
model call, restore it afterwards" concern out of
``CoPawAgent._reasoning`` and into a reusable native middleware.

Why this is safe to land as a first increment
---------------------------------------------
* **Shared logic, not a re-implementation.** Classification and shape mutation
  are delegated to the exact same helpers the v1 inline path uses
  (``ThinkingBudgetManager`` / ``apply_thinking_shape`` /
  ``restore_thinking_shape`` / ``complexity_to_effort`` /
  ``ComplexityClassifier.pop_effort``). There is no second copy of the decision
  rules that could drift out of sync.
* **Hook choice mirrors v1.** The v1 path applies the shape immediately before
  ``super()._reasoning`` (which performs the model call) and restores it in a
  ``finally`` immediately after. ``on_model_call`` wraps exactly that model call
  and is handed the live model as ``input_kwargs["current_model"]``, so
  apply/restore map 1:1.
* **Streaming is handled.** When the model call yields an async generator the
  shape is restored only after the stream is exhausted — a lazy generator sends
  its request on first iteration, so restoring earlier would clear the shape
  before the request goes out.
* **Failure degrades, never crashes.** The whole classify+apply block is wrapped
  so a broken thinking-budget path falls back to "no budget control" (same
  contract as the v1 inline block) instead of taking the chat down.
"""
from __future__ import annotations

import inspect
import logging
from typing import Any, AsyncGenerator

from agentscope.middleware import MiddlewareBase

logger = logging.getLogger(__name__)


class ThinkingBudgetMiddleware(MiddlewareBase):
    """Apply a per-call thinking budget (effort/shape) around each model call."""

    def __init__(self) -> None:
        # Lazy so a broken thinking_budget import can't break construction.
        self._mgr: Any = None

    # ------------------------------------------------------------------ utils
    def _manager(self) -> Any:
        if self._mgr is None:
            from .utils.thinking_budget import ThinkingBudgetManager

            self._mgr = ThinkingBudgetManager()
        return self._mgr

    @staticmethod
    def _last_user_text(messages: Any) -> str:
        """Text of the most recent user message (classification input)."""
        for m in reversed(messages or []):
            if getattr(m, "role", None) == "user":
                try:
                    return m.get_text_content() or ""
                except Exception:  # noqa: BLE001
                    content = getattr(m, "content", "")
                    return content if isinstance(content, str) else ""
        return ""

    @staticmethod
    def _history_dicts(messages: Any) -> list:
        """Recent messages in the dict shape ``classify`` consumes.

        Native content blocks are pydantic models, but ``classify`` probes
        blocks with ``isinstance(block, dict)`` — so dump them to dicts.
        """
        out: list = []
        for m in (messages or [])[-10:]:
            content = getattr(m, "content", "")
            if isinstance(content, list):
                content = [
                    b.model_dump() if hasattr(b, "model_dump") else b
                    for b in content
                ]
            out.append({"content": content, "role": getattr(m, "role", "")})
        return out

    # ------------------------------------------------------------------ hook
    async def on_model_call(
        self,
        agent: Any,
        input_kwargs: dict,
        next_handler: Any,
    ) -> Any:
        model = input_kwargs.get("current_model")
        if model is None:  # nothing to shape — pass through
            return await next_handler()

        restore = None
        try:
            from .plan_gate import ComplexityClassifier
            from .utils.thinking_budget import (
                apply_thinking_shape,
                complexity_to_effort,
                restore_thinking_shape,
            )

            messages = input_kwargs.get("messages")
            user_query = self._last_user_text(messages)
            complexity = self._manager().classify(
                user_query,
                self._history_dicts(messages),
            )
            # Prefer the judge's effort; fall back to the keyword rules.
            judge_effort = ComplexityClassifier.pop_effort(user_query)
            effort = judge_effort or complexity_to_effort(complexity)
            restore = apply_thinking_shape(
                model,
                effort,
                model_label=(
                    getattr(model, "model_name", "")
                    or getattr(model, "model", "")
                ),
            )
        except Exception as exc:  # noqa: BLE001 — budget control must not crash chat
            logger.warning(
                "[thinking-mw] shape dispatch failed, degrading to no budget "
                "control: %r",
                exc,
                exc_info=True,
            )
            return await next_handler()

        try:
            result = await next_handler()
        except Exception:
            restore_thinking_shape(restore)
            raise

        if inspect.isasyncgen(result):
            return self._restore_after_stream(result, restore)
        restore_thinking_shape(restore)
        return result

    async def _restore_after_stream(
        self,
        gen: AsyncGenerator,
        restore: dict,
    ) -> AsyncGenerator:
        """Yield a streaming response, restoring the shape once exhausted."""
        from .utils.thinking_budget import restore_thinking_shape

        try:
            async for chunk in gen:
                yield chunk
        finally:
            restore_thinking_shape(restore)


class ThinkingLanguageMiddleware(MiddlewareBase):
    """A1（2026-12-25 甲案拍板）：Q3 思考语言增强 — 出站侧追加语言约束。

    6 轮裸调 Q3 对照实验（2026-12-25）：思考语言呈概率性，系统提示语言指令
    在带工具场景是弱信号（约 1/3 中文），用户级指令是最强信号（无工具场景
    5/5 中文）。本 middleware 在 on_model_call 出站边界，把一句约束追加到
    最后一条含 TextBlock 的 user 消息的最后一个文本块末尾，调用结束（含流
    耗尽）后还原——不写会话记忆、不污染会话历史。

    language != zh 时不动：英文环境不注入中文指令；对 Claude/GPT 等遵循系统
    指令的模型该句无害，但按语言设置保持一致。
    """

    _SUFFIX = "（请全程使用中文进行思考）"

    @staticmethod
    def _inject_param_constraints(input_kwargs: dict, lang: str) -> None:
        """参数级思考语言约束（2026-12-25 小蜜蜂拍板：参数中加约束，不报错即可）。

        走 OpenAI SDK 官方 ``extra_body`` 机制把约定字段并入请求体顶层：
        - ``chat_template_kwargs.thinking_language``：vLLM/SGLang/llama.cpp
          系服务的惯用透传字段；
        - ``thinking_language``：顶层简字段。
        当前 strata/Qwen4 服务对未知字段静默忽略（2026-12-25 curl 实测不
        报错）；服务端或 chat 模板将来支持时即刻生效。对 DashScope/OpenAI
        官方等 provider，extra_body 为官方容忍机制，未知顶层字段同样忽略。
        注入失败绝不阻断模型调用。
        """
        try:
            eb = dict(input_kwargs.get("extra_body") or {})
            ctk = dict(eb.get("chat_template_kwargs") or {})
            ctk.setdefault("thinking_language", lang)
            eb["chat_template_kwargs"] = ctk
            eb.setdefault("thinking_language", lang)
            input_kwargs["extra_body"] = eb
        except Exception:  # noqa: BLE001
            pass

    async def on_model_call(
        self,
        agent: Any,
        input_kwargs: dict,
        next_handler: Any,
    ) -> Any:
        lang = getattr(agent, "_language", "zh") or "zh"
        # 2026-12-25 停用 extra_body 参数注入（Paw，工作流深测期间）：
        # 当前 agentscope 版本 _call_model 的 execute_chain 签名固定为
        # (current_model, messages, tools, tool_choice)，middleware 往
        # input_kwargs 里加 extra_body 会随 **kwargs 灌进 execute_chain
        # 直接 TypeError，所有原生模型调用全挂（dev 实测）。extra_body
        # 要生效必须走模型实例的生成参数，不能走 middleware kwargs——
        # 待原方案 owner 改造后再启用。文本注入（下方甲案）不受影响。
        # self._inject_param_constraints(input_kwargs, lang)
        if lang != "zh":
            return await next_handler()
        messages = input_kwargs.get("messages") or []
        slot = self._find_injection_slot(messages)
        if slot is None:
            return await next_handler()
        owner, attr, orig_text = slot
        if orig_text.endswith(self._SUFFIX):
            return await next_handler()  # 幂等：本轮已注入
        setattr(owner, attr, orig_text + self._SUFFIX)
        try:
            result = await next_handler()
        except Exception:
            setattr(owner, attr, orig_text)
            raise
        if inspect.isasyncgen(result):
            return self._restore_after_stream(result, owner, attr, orig_text)
        setattr(owner, attr, orig_text)
        return result

    def _find_injection_slot(self, messages: list) -> tuple | None:
        """从消息序列尾部找离生成点最近的可注入文本位（2026-12-25 增强）。

        旧版只注入最后一条 user 消息——工具场景里生成点位于末尾 tool_result
        之后，user 消息距生成点远，约束成弱信号（6 轮对照实验：带工具仅约
        1/3 中文）。现从尾扫第一个可安全承载文本的块：
        - ToolResultBlock str 输出 → ``output`` 属性；
        - ToolResultBlock 列表输出 → 最后一个 TextBlock 的 ``text``；
        - user 消息的 TextBlock → ``text``；
        - assistant 文本块跳过：不伪造模型自己的话。
        返回 ``(owner, attr, orig_text)``；找不到返回 ``None``。
        """
        for m in reversed(messages):
            role = getattr(m, "role", None)
            content = getattr(m, "content", None)
            if not isinstance(content, list):
                continue
            for b in reversed(content):
                btype = getattr(b, "type", None)
                if btype == "tool_result":
                    out = getattr(b, "output", None)
                    if isinstance(out, str):
                        return b, "output", out
                    if isinstance(out, list):
                        for tb in reversed(out):
                            if getattr(tb, "type", None) == "text":
                                return tb, "text", getattr(tb, "text", "") or ""
                elif btype == "text" and role == "user":
                    return b, "text", getattr(b, "text", "") or ""
        return None

    async def _restore_after_stream(
        self,
        gen: AsyncGenerator,
        owner: Any,
        attr: str,
        orig_text: str,
    ) -> AsyncGenerator:
        try:
            async for chunk in gen:
                yield chunk
        finally:
            try:
                setattr(owner, attr, orig_text)
            except Exception:  # noqa: BLE001
                pass
