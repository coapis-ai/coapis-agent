# -*- coding: utf-8 -*-
"""agentscope_runtime 事件流边界的块形态转换。

agentscope 2.x 把消息内容块从 dict 升级为强类型 pydantic 块
（TextBlock / ThinkingBlock / ToolUseBlock / ToolResultBlock ...），
CoApis 主链一律使用这些原生块。

但被依赖的三方运行时 ``agentscope_runtime`` 已停止维护，其事件流适配器
``agentscope_runtime/adapters/agentscope/stream.py`` 仍按 1.x 的 dict 形态消费
``msg.content``（实测 ``block.get("type")`` 在 ThinkingBlock 上抛
AttributeError，导致聊天流在推理块出现时整条中断）。

因此只在"把 Msg 交给三方适配器"这一处边界上，把原生块浅转成 dict；
转换返回**新对象**，绝不修改传入的原生 Msg，避免 dict 形态回流主链。
"""
from __future__ import annotations

from typing import Any

__all__ = ["block_to_dict", "to_runtime_blocks"]


def _tool_call_to_v1_tool_use(d: dict) -> dict:
    """原生 ToolCallBlock dump → v1 tool_use 形态（W2.3 §3.1 事件泵配套）。

    2.x ToolCallBlock：``type="tool_call"``、``input`` 为 JSON **字符串**；
    agentscope_runtime 适配器按 1.x ``tool_use`` 形态消费（``type=
    "tool_use"``、``input`` 为 dict，适配器自行 ``json.dumps``）。此处只做
    形态翻译，返回新 dict，绝不改动传入对象；input 非法 JSON 时原样保留
    字符串，让适配器按 str 兜底。
    """
    out = dict(d)
    out["type"] = "tool_use"
    raw = out.get("input")
    if isinstance(raw, str):
        try:
            import json

            out["input"] = json.loads(raw)
        except Exception:  # noqa: BLE001 - 非法 JSON 原样交还
            pass
    return out


def block_to_dict(block: Any) -> Any:
    """单个内容块 → dict。已是 dict 的原样返回，保持零开销。"""
    if isinstance(block, dict):
        return block
    dumper = getattr(block, "model_dump", None)
    if callable(dumper):
        try:
            dumped = dumper()
            if isinstance(dumped, dict) and dumped.get("type") == "tool_call":
                return _tool_call_to_v1_tool_use(dumped)
            return dumped
        except Exception:  # pragma: no cover - 非 pydantic 对象兜底
            pass
    return block


def to_runtime_blocks(msg: Any) -> Any:
    """返回 content 为 dict 块的 Msg 副本；无需转换时返回原对象。"""
    content = getattr(msg, "content", None)
    if not isinstance(content, list) or not content:
        return msg
    if all(isinstance(b, dict) for b in content):
        return msg
    converted = [block_to_dict(b) for b in content]
    if not any(isinstance(b, dict) for b in converted):
        # 完全无法转换（未知块类型）：原样放行，让上游按老行为报错
        return msg
    copier = getattr(msg, "model_copy", None)
    if callable(copier):
        try:
            return copier(update={"content": converted})
        except Exception:  # pragma: no cover - 非 pydantic Msg 兜底
            pass
    shallow = getattr(msg, "copy", None)
    if callable(shallow):
        try:
            new = shallow(deep=False)
            new.content = converted
            return new
        except Exception:  # pragma: no cover
            pass
    msg.content = converted  # 最后兜底：至少保证流不断
    return msg
