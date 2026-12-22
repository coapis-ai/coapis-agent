# -*- coding: utf-8 -*-
"""v1 形块 → agentscope 2.x 原生块。

为什么需要这一层
----------------
2.x 的 ``TextBlock`` / ``ToolCallBlock`` 等是 **pydantic 模型，不是 dict 的子
类**；官方 ``OpenAIChatFormatter.format`` 完全靠 ``isinstance(block, XxxBlock)``
分派，认不出的块只打一行 ``Unsupported block type ... skipped`` 就丢掉。
本层的 ``CompatBlock`` 是 dict，于是一条带工具调用的历史消息会被整条掏空，
请求体变成 ``[{"role": "assistant", "content": []}]``，网关直接 400。

正确姿势不是去改第三方库的 formatter（等于 fork 一份自己养），而是在**出站
边界**把数据整成对方要求的形状 —— 这就是本模块。

三条硬规矩（都是踩出来的）
--------------------------
1. **按块判，不按消息判。** ``compat.Msg`` 本身就是 ``agentscope.Msg`` 的
   子类，用 ``isinstance(msg, Msg)`` 判"要不要转"会永远判成不用转，块却还是
   dict。必须下沉到 content 里的每个块。
2. **换 content 不换消息类型。** 用 ``model_copy(update=...)``，业务侧拿到的
   仍是同一个 ``Msg`` 类，getter 全不受影响。
3. **认不出的块兜底成文本，绝不静默丢。** 丢内容会变成极难查的 400。

1.x 环境下没有这些原生块类，本模块退化为恒等层，行为与升级前一致。
"""
from __future__ import annotations

import json
import logging
import uuid
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "NATIVE_BLOCKS_AVAILABLE",
    "to_native_block",
    "to_native_content",
    "to_native_msg",
    "native_messages",
]

try:  # pragma: no cover - 取决于运行时 agentscope 版本
    from agentscope.message import (
        Base64Source,
        DataBlock,
        TextBlock,
        ThinkingBlock,
        ToolCallBlock,
        ToolResultBlock,
        URLSource,
    )

    NATIVE_BLOCKS_AVAILABLE = True
except Exception as exc:  # pragma: no cover - 1.x 或旧 2.x 无这些符号
    Base64Source = None  # type: ignore[assignment]
    DataBlock = None  # type: ignore[assignment]
    TextBlock = None  # type: ignore[assignment]
    ThinkingBlock = None  # type: ignore[assignment]
    ToolCallBlock = None  # type: ignore[assignment]
    ToolResultBlock = None  # type: ignore[assignment]
    URLSource = None  # type: ignore[assignment]
    NATIVE_BLOCKS_AVAILABLE = False
    logger.debug("native_blocks: 无 2.x 原生块，退化为恒等层：%s", exc)

#: 官方 formatter 认得的块类型；判定"要不要转"就以此为准。
_NATIVE_BLOCK_TYPES: tuple = tuple(
    cls for cls in (
        TextBlock,
        ThinkingBlock,
        ToolCallBlock,
        ToolResultBlock,
        DataBlock,
    ) if cls is not None
)

# v1 用 ``tool_use``，2.x 改名 ``tool_call``。
_V1_TYPE_TOOL_USE = "tool_use"
_V1_TYPE_TOOL_RESULT = "tool_result"

# 历史消息里的工具调用与结果都已是既成事实，给终态。两处取值**不同**，都是
# 靶场实测出来的，别想当然：
#   ToolCallState   = pending/asking/allowed/submitted/finished
#   ToolResultState = success/error/interrupted/denied/running  ← 没有 finished！
# 传错值会被 pydantic 拒（ValidationError），块就掉进文本兜底，工具结果变成
# 一段 JSON 字符串喂给模型。
_STATE_CALL_DONE = "finished"
_STATE_RESULT_OK = "success"


def _new_id() -> str:
    return uuid.uuid4().hex[:16]


def _get(block: Any, key: str, default: Any = None) -> Any:
    """dict 或对象都能取值。"""
    if isinstance(block, dict):
        return block.get(key, default)
    return getattr(block, key, default)


def _as_json_str(value: Any) -> str:
    """``ToolCallBlock.input`` 在 2.x 是 str；v1 侧可能是 dict。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except Exception:  # noqa: BLE001 - 兜底序列化不外抛
        return str(value)


def _fallback_text(block: Any, why: str) -> Any:
    """认不出的块转文本：宁可啰嗦，也绝不丢内容。"""
    logger.debug("native_blocks: 兜底为文本(%s): %r", why, block)
    if isinstance(block, str):
        body = block
    else:
        try:
            body = json.dumps(block, ensure_ascii=False, default=str)
        except Exception:  # noqa: BLE001
            body = str(block)
    return TextBlock(text=body)


def _to_source(src: Any) -> Any:
    """v1 的 ``source`` → 2.x 的 ``Base64Source`` / ``URLSource``。"""
    media_type = "application/octet-stream"
    if isinstance(src, dict):
        media_type = src.get("media_type") or media_type
        if src.get("type") == "url" and src.get("url"):
            return URLSource(url=str(src["url"]), media_type=media_type)
        return Base64Source(
            data=str(src.get("data") or ""),
            media_type=media_type,
        )
    if src is None:
        return Base64Source(data="", media_type=media_type)
    return Base64Source(data=str(src), media_type=media_type)


def to_native_block(block: Any) -> Any:
    """单个块 → 2.x 原生块；已是原生块的原样返回（幂等）。"""
    if not NATIVE_BLOCKS_AVAILABLE:
        return block

    if isinstance(block, _NATIVE_BLOCK_TYPES):
        return block
    if isinstance(block, str):
        return TextBlock(text=block)

    kind = _get(block, "type")

    try:
        if kind == "text":
            return TextBlock(
                text=str(_get(block, "text", "") or ""),
                id=str(_get(block, "id") or _new_id()),
            )

        if kind == "thinking":
            return ThinkingBlock(
                thinking=str(_get(block, "thinking", "") or ""),
                id=str(_get(block, "id") or _new_id()),
            )

        if kind in (_V1_TYPE_TOOL_USE, "tool_call"):
            return ToolCallBlock(
                id=str(_get(block, "id") or _new_id()),
                name=str(_get(block, "name", "") or ""),
                input=_as_json_str(_get(block, "input")),
                state=_STATE_CALL_DONE,
            )

        if kind == _V1_TYPE_TOOL_RESULT:
            raw = _get(block, "output", "")
            if isinstance(raw, (list, tuple)):
                output = [
                    item for item in (to_native_block(x) for x in raw)
                    if isinstance(item, (TextBlock, DataBlock))
                ] or [TextBlock(text="")]
            else:
                output = _as_json_str(raw) if raw else ""
            # 配对 id 必须来自 ``tool_use_id``：OpenAI 要求 tool 消息的
            # tool_call_id 与 assistant 的 tool_calls[].id 严格一致，取错会被
            # 网关拒（实测 v1 块里两个字段同时存在且不相等）。
            return ToolResultBlock(
                id=str(
                    _get(block, "tool_use_id")
                    or _get(block, "id")
                    or _new_id()
                ),
                name=str(_get(block, "name", "") or ""),
                output=output,
                state=_STATE_RESULT_OK,
            )

        if kind in ("data", "image", "audio"):
            name = str(_get(block, "name") or _get(block, "filename") or "")
            return DataBlock(
                id=str(_get(block, "id") or _new_id()),
                source=_to_source(_get(block, "source")),
                name=name or None,
            )

        return _fallback_text(block, f"未知块类型 {kind!r}")
    except Exception as exc:  # noqa: BLE001 - 出站边界不允许抛
        return _fallback_text(block, f"转换失败 {type(exc).__name__}: {exc}")


def to_native_content(content: Any) -> Any:
    """content（str 或块列表）整体转原生。

    注意 str 也要**包成块**：2.x 的 formatter 只从 ``get_content_blocks()``
    取内容，裸 str 取出来是空，整条消息会被无声丢掉 —— 实测 system 提示词
    和首轮 user 消息就是这么消失的，最后请求体空掉，网关 400。
    """
    if isinstance(content, str):
        return [TextBlock(text=content)] if content else []
    if isinstance(content, (list, tuple)):
        return [to_native_block(item) for item in content]
    if content is None:
        return []
    return [to_native_block(content)]


def needs_conversion(content: Any) -> bool:
    """content 里是否还混着非原生块。

    这是唯一的判据 —— 不能用消息类型判：``compat.Msg`` 本身就是原生 ``Msg``
    的子类，按消息判会漏掉所有 dict 块（实测导致请求体被掏空）。
    """
    if not NATIVE_BLOCKS_AVAILABLE:
        return False
    if content is None or content == []:
        return False
    if isinstance(content, str):
        # 裸 str 在 formatter 里取不出块，必须包成 TextBlock。
        return bool(content)
    if isinstance(content, (list, tuple)):
        return any(
            not isinstance(item, _NATIVE_BLOCK_TYPES) for item in content
        )
    return True


def to_native_msg(msg: Any) -> Any:
    """把一条消息的 content 换成 2.x 原生块，消息类型保持不变。

    不需要转时**原对象直接返回**（零拷贝，热路径友好）；转换失败也返回原对象
    并告警 —— 在这里静默丢消息比让上层按原路径报错更难查。

    dict 兜底（2026-12-23 聊天全面验证探针实锤）：``fit_prompt_to_budget``
    等按 OpenAI wire 契约会返回 ``dict(m)`` 形态的 rows；这种 dict 直入
    2.x 原生 ``generate_structured_output`` 会在 ``copied_messages[-1].role``
    处炸 ``AttributeError: 'dict' object has no attribute 'role'``，
    表现为后台压缩（compaction）每次触发都失败、历史永不收敛。
    出站边界在此把带 role 的 wire dict 重建回原生 Msg。
    """
    if not NATIVE_BLOCKS_AVAILABLE:
        return msg

    if isinstance(msg, dict):
        role = msg.get("role")
        if not role:
            return msg
        try:
            from agentscope.message import Msg as _NativeMsg

            rebuild_kwargs: dict[str, Any] = {}
            if msg.get("id"):
                rebuild_kwargs["id"] = msg["id"]
            if msg.get("metadata"):
                rebuild_kwargs["metadata"] = msg["metadata"]
            return _NativeMsg(
                name=msg.get("name") or role,
                content=to_native_content(msg.get("content")),
                role=role,
                **rebuild_kwargs,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "native_blocks: wire dict 重建 Msg 失败(%s)，按原对象透传: %s",
                type(exc).__name__,
                exc,
            )
            return msg

    content = getattr(msg, "content", None)
    if not needs_conversion(content):
        return msg

    try:
        return msg.model_copy(update={"content": to_native_content(content)})
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "native_blocks: content 原生化失败(%s)，按原对象透传: %s",
            type(exc).__name__,
            exc,
        )
        return msg


def native_messages(msgs: Any) -> Any:
    """一条或一批消息出站前原生化（保持输入形态）。"""
    if msgs is None:
        return msgs
    if isinstance(msgs, (list, tuple)):
        return [to_native_msg(msg) for msg in msgs]
    return to_native_msg(msgs)
