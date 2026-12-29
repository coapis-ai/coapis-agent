# -*- coding: utf-8 -*-
"""结构化输出的唯一入口（agentscope 2.x 原生 API）。

agentscope 2.0.12 起，``ChatModelBase.__call__`` 的签名是
``(messages, tools=None, tool_choice=None, **kwargs)``，**已没有
``structured_model`` 参数**；多出来的 kwarg 会被当成"透传给底层 API"
一路塞进 OpenAI SDK，最终报::

    AsyncCompletions.create() got an unexpected keyword argument 'structured_model'

新版本把结构化输出独立成了 ``ChatModelBase.generate_structured_output``::

    async def generate_structured_output(
        self, messages, structured_model: type[BaseModel] | dict, **kwargs
    ) -> StructuredResponse

本模块提供**唯一**调用入口，做三件事：

1. 走 2.x 原生 ``generate_structured_output``（不再向 ``__call__`` 传旧参数）；
2. 结构化输出必须一次性拿到完整 JSON，因此临时关闭流式
   （``stream=True`` 的模型走 GSO 会在 SDK 层报错）；
3. 返回归一化为 ``ChatResponse``，解析结果同时挂在 ``.content`` 和
   ``.metadata`` 上，兼容内核里两种历史读法。

**禁止**在本模块之外再写 ``model(..., structured_model=...)`` —— 那是 1.x 的
调用方式，已被 2.x 移除。需要结构化输出时一律：

    from coapis.compat.structured_output import call_structured
    res = await call_structured(model, messages, schema)
    data = res.content          # 或 res.metadata
"""

from __future__ import annotations

import inspect
import logging
from typing import Any

from agentscope.message import Msg

logger = logging.getLogger(__name__)

__all__ = ["call_structured"]


def _supports_gso(model: Any) -> bool:
    """模型对象是否提供 2.x 原生结构化输出接口。"""
    return callable(getattr(model, "generate_structured_output", None))


def _as_messages(payload: Any) -> list[Msg]:
    """允许传单个 Msg 或 Msg 列表。"""
    if isinstance(payload, Msg):
        return [payload]
    return list(payload or [])


async def call_structured(
    model: Any,
    messages: Any,
    structured_model: Any,
    **kwargs: Any,
) -> Any:
    """用 2.x 原生接口拿结构化输出。

    Args:
        model: agentscope 2.x 模型对象（或被我方包装后的同接口对象）。
        messages: ``Msg`` 或 ``Msg`` 列表。
        structured_model: pydantic ``BaseModel`` 子类或其 JSON schema。
        **kwargs: 透传给 ``generate_structured_output`` 的额外参数。

    Returns:
        agentscope ``ChatResponse``；``.content`` 为解析出的 dict，
        ``.metadata`` 同样指向该 dict（兼容旧读法）。

    Raises:
        TypeError: 模型对象既不支持 GSO —— 说明传进来的不是 2.x 模型。
    """
    if structured_model is None:
        raise ValueError("call_structured 需要 structured_model")

    if not _supports_gso(model):
        raise TypeError(
            "%s 没有 generate_structured_output；agentscope 2.x 要求走该接口，"
            "不得再用 __call__(structured_model=...)" % type(model).__name__,
        )

    msgs = _as_messages(messages)

    # 出口统一转成 2.x 原生块：formatter 用 isinstance 分派块类型，
    # compat 层的 dict 形态块会被整条消息丢弃（messages 变空 → 网关 400）。
    from .native_blocks import native_messages

    msgs = native_messages(msgs)

    # GSO 内部走非流式；若模型被配成流式，临时关掉再还原，
    # 避免污染后续普通对话（对话侧仍要流式才有逐字输出）。
    had_stream = getattr(model, "stream", False)
    restore = False
    if had_stream:
        sig = inspect.signature(model.generate_structured_output)
        if "stream" in sig.parameters:
            kwargs.setdefault("stream", False)
        else:
            model.stream = False
            restore = True

    try:
        raw = await model.generate_structured_output(msgs, structured_model, **kwargs)
    finally:
        if restore:
            model.stream = had_stream

    content = getattr(raw, "content", None)
    metadata = getattr(raw, "metadata", None) or {}
    if not isinstance(content, dict):
        # GSO 正常返回 dict；非 dict 说明底层没按 schema 约束出结果。
        logger.warning(
            "call_structured 返回非 dict 内容（type=%s），按空 dict 处理",
            type(content).__name__,
        )
        content = {}

    # metadata 兜底也指向解析结果：内核里历史上有 res.metadata.get(...) 的读法。
    merged = dict(metadata)
    merged.update(content)

    try:
        raw.content = content
        raw.metadata = merged
        return raw
    except Exception:  # pragma: no cover - 只读属性等极端情况
        from agentscope.model._model_response import ChatResponse

        return ChatResponse(
            content=content,
            id=getattr(raw, "id", "") or "",
            created_at=getattr(raw, "created_at", "") or "",
            metadata=merged,
        )
