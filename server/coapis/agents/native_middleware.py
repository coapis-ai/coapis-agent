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