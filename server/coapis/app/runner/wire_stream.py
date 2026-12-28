# -*- coding: utf-8 -*-
"""agentscope 原生事件流 → wire ``Event`` 流（B3 阶段二，自有实现）。

为什么不是"搬上游"
------------------
上游 ``adapters/agentscope/stream.py`` 有 683 行，实测其主体是**渲染层**：
增量文本 diff（``_last_full_text``）、工具调用快照关联、reasoning 收尾判定、
多模态 usage 估算……这些在 CoApis 已由两处自有实现承担：

* ``coapis/agents/native_stream_pump.py``（348 行，W2.3 产物）——原生事件 →
  会话事件，负责"渲染"；
* ``coapis/app/runner/runner.py::query_handler``——直接产出 wire ``Event``
  （``object="message"`` 增量帧 + ``object="response"`` 终帧），CoApis 的
  SSE 通道消费的正是这一形态。

因此这里**不复制上游的 683 行**，只承担上游 ``adapt_agentscope_message_stream``
在 CoApis 链路上**唯一实测在用**的职责：把 ``query_handler`` 产出的
agentscope ``Msg``/原生块，转成 wire ``Event`` 序列，并保证帧序契约不变。

契约（与上游逐条对齐的部分）
---------------------------
1. 输入项可能是 ``Msg`` 对象，也可能是 dict（``type_converters`` 兜底轨）；
2. ``Msg`` 的每个内容块产出一个 wire ``Message`` 帧，``object="message"``；
3. 文本块/thinking 块 → ``TextContent``；媒体块 → ``Image/Audio/VideoContent``；
   ``tool_use``/``tool_result`` 块 → ``DataContent``（承载 call_id/name/参数或
   结果，由调用侧归到 ``role="tool"`` 独立帧——wire 判别联合不收
   ``FunctionCall``/``ToolCall``，实测见 ``_content_from_block``）；
4. 终帧由调用方（``contract.coapis_stream_query``）负责打 ``completed``/``failed``，
   本模块只管内容帧——与上游一致（上游也在 Runner 层收口终帧）。

**明确不搬的上游分支**（实测为死路，避免搬死重）：
``_last_full_text`` 增量 diff、``_update_obj_attrs`` 的 ``input``/``arguments``
双字段兼容（CoApis 工具轨用自有 ``normalize_tool_use``）、多模态 usage 估算
（CoApis 由 ``native_stream_pump`` 的 token 事件供数）、``enable_brief``
（CoApis 无此配置）。
"""
from __future__ import annotations

import logging
import uuid
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional

from coapis.compat.runtime_schemas import (
    AgentResponse,
    AudioContent,
    DataContent,
    Error,
    Event,
    ImageContent,
    MessageType,
    Message,
    RunStatus,
    TextContent,
    VideoContent,
)

__all__ = ["adapt_stream_to_wire_events"]

logger = logging.getLogger(__name__)

#: 上游 ``adapt_agentscope_message_stream`` 签名中的可选注入点，本模块同样接受
#: （CoApis 不传，保留形参以免调用方改写时踩空）。
_INJECT_USAGE_CALLBACK = Optional[Callable[..., Any]]


def _enum_value(v: Any) -> str:
    """枚举 / 可调用 / 字符串 → 字符串（上游同名 helper 的语义）。"""
    if v is None:
        return ""
    if callable(v):
        v = v()
    return str(v.value if hasattr(v, "value") else v)


def _new_id() -> str:
    return uuid.uuid4().hex


def _msg_role(msg: Any) -> str:
    role = getattr(msg, "role", None) or getattr(msg, "name", None) or "assistant"
    return _enum_value(role) or "assistant"


def _block_kind(block: Any) -> str:
    """块类型（兼容 CompatBlock / 原生块 / dict）。

    实测：``compat.normalize_content`` 产出的是 **``CompatBlock``（dict 子类）**，
    其 ``type`` 已被归一化成 v1 语义 —— ``thinking`` / ``tool_use`` /
    ``tool_result`` / ``image`` / ``audio`` / ``video`` / ``text``，
    而**不是** agentscope 2.x 原生的 ``tool_call`` / ``data``。
    因此本仓统一按 compat 归一化形态分发（这也是 blocks.py 文档表的口径）。
    """
    t = None
    if isinstance(block, dict):
        t = block.get("type")
    else:
        t = getattr(block, "type", None)
    if isinstance(t, str) and hasattr(t, "value"):
        t = t.value
    return str(t) if t is not None else ""


def _blocks_of(msg: Any) -> List[Any]:
    """取 ``Msg`` 的内容块列表。

    实测陷阱：``compat.normalize_content`` 对**纯字符串 content 原样返回 str**
    （不是包成 text 块），若直接 ``list()`` 会逐字符迭代——曾导致"纯字符串
    回答产出 0 帧"。故 str 必须先短路成单个 text 块，再交给 normalize。
    """
    from coapis.compat import normalize_content

    content = getattr(msg, "content", None)
    if content is None:
        return []
    if isinstance(content, str):
        return [content] if content else []
    if isinstance(content, dict):
        return [content]
    try:
        return list(normalize_content(content))
    except Exception:  # noqa: BLE001 - 非标准内容形态，原样逐项处理
        return list(content)


def _field(block: Any, *names: str) -> Any:
    """CompatBlock(dict) 与原生对象统一取字段。"""
    for n in names:
        if isinstance(block, dict):
            if n in block:
                return block[n]
        elif hasattr(block, n):
            return getattr(block, n)
    return None


def _jsonish(raw: Any) -> str:
    """任意形态 → 稳定字符串（dict/list 走 JSON，str 原样）。"""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    import json

    try:
        return json.dumps(raw, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001 - 不可序列化时退化为 repr
        return str(raw)


def _content_from_block(block: Any) -> List[Any]:
    """内容块 → wire 内容块（按 compat 归一化形态分发，实测口径）。

    分发依据是 ``_block_kind`` 的实测取值：``text`` / ``thinking`` /
    ``tool_use`` / ``tool_result`` / ``image`` / ``audio`` / ``video``。

    **wire 判别联合硬约束**（实测）：``Message.content`` 只收
    Text/Image/Data/Audio/File/Refusal/Video 七类，``FunctionCall``/``ToolCall``
    都不是合法成员。故工具调用与结果统一以 ``DataContent.data``（Dict）承载，
    由调用侧归到 ``role="tool"`` 的独立帧，call_id 关联不断链。
    """
    from coapis.compat.agentscope_v2 import V2

    # 裸字符串块（Msg(content="...") 经 _blocks_of 短路后原样透传）：
    # str 没有 .text 属性，必须先短路，否则会掉进"未识别块"分支被丢弃。
    if isinstance(block, str):
        return [TextContent(type="text", text=block)] if block else []

    kind = _block_kind(block)

    if kind == "text" or (kind == "" and _field(block, "text") is not None):
        return [TextContent(type="text", text=_jsonish(_field(block, "text")))]

    if kind in ("thinking", "reasoning"):
        return [TextContent(type="text", text=_jsonish(_field(block, "thinking", "text")))]

    if kind in ("tool_use", "tool_call", "tool_result"):
        is_result = kind == "tool_result"
        payload: Dict[str, Any] = {
            "kind": "tool_result" if is_result else "tool_call",
            "call_id": _enum_value(_field(block, "id")) or _new_id(),
            "name": _enum_value(_field(block, "name")),
        }
        if is_result:
            payload["output"] = _jsonish(_field(block, "output", "content"))
        else:
            payload["arguments"] = _jsonish(_field(block, "input", "arguments"))
        return [DataContent(type="data", data=payload)]

    if kind in ("image", "audio", "video", "data"):
        return [_media_content(block, kind, V2)]

    # 未识别块：尽力取 text 字段，避免整条消息丢失
    text = _field(block, "text")
    if isinstance(text, str) and text:
        return [TextContent(type="text", text=text)]
    return []


def _media_content(block: Any, kind: str, v2: bool) -> Any:
    """媒体块 → wire 媒体内容。

    实测 ``CompatBlock`` 已把 ``source`` 摊平成顶层 ``url`` / ``media_type`` /
    ``data`` 字段，故优先取顶层；原生块则回退到 ``source``。

    wire 字段面（实测，**不是**上游 1.x 形态）：
    ``ImageContent{image_url}``、``AudioContent{data, format}``、
    ``VideoContent{video_url}``、``DataContent{data: Dict}``。
    """
    url = _enum_value(_field(block, "url"))
    data = _enum_value(_field(block, "data"))
    media_type = _enum_value(_field(block, "media_type"))

    source = _field(block, "source")
    if source is not None and not (url or data):
        if isinstance(source, dict):
            url = _enum_value(source.get("url"))
            data = _enum_value(source.get("data"))
            media_type = _enum_value(source.get("media_type")) or media_type
        else:
            url = _enum_value(getattr(source, "url", ""))
            data = _enum_value(getattr(source, "data", ""))
            media_type = _enum_value(getattr(source, "media_type", "")) or media_type

    if kind == "image" or media_type.startswith("image/"):
        return ImageContent(type="image", image_url=url or None)
    if kind == "audio" or media_type.startswith("audio/"):
        return AudioContent(
            type="audio",
            data=data or None,
            format=(media_type.split("/")[-1] or None) if media_type else None,
        )
    if kind == "video" or media_type.startswith("video/"):
        return VideoContent(type="video", video_url=url or None)

    # 其余 data 块：wire DataContent.data 必须是 Dict
    if data:
        return DataContent(type="data", data={"data": data, "media_type": media_type})
    if url:
        return DataContent(type="data", data={"url": url, "media_type": media_type})
    return DataContent(type="data", data={})


def _dict_item_to_event(item: Dict[str, Any]) -> Optional[Event]:
    """dict 形态输出 → wire Event（上游 ``type_converters`` 兜底轨的等价物）。"""
    obj = item.get("object") or item.get("type")
    if obj in ("response", None):
        return AgentResponse(**{k: v for k, v in item.items() if k != "object"})
    if obj == "message":
        return Message(
            id=item.get("id") or _new_id(),
            object="message",
            status=RunStatus(item["status"]) if item.get("status") else RunStatus.Created,
            role=item.get("role", "assistant"),
            content=item.get("content") or [],
        )
    if obj == "content":
        return item
    return None


async def adapt_stream_to_wire_events(
    source_stream: AsyncGenerator[Any, None],
    type_converters: Optional[Dict[str, Callable[..., Event]]] = None,
    enable_brief: Optional[bool] = None,
    inject_usage_callback: _INJECT_USAGE_CALLBACK = None,
) -> AsyncGenerator[Event, None]:
    """把 ``query_handler`` 的原生流转成 wire ``Event`` 流。

    只承担上游同名函数在 CoApis 链路上的实测职责（见模块 docstring）。
    ``enable_brief`` / ``inject_usage_callback`` 形参保留以兼容调用签名，
    CoApis 不使用。
    """
    if type_converters:
        logger.debug(
            "adapt_stream_to_wire_events: type_converters 未被使用；"
            "类型转换由自有块分发承担",
        )

    msg_ids: Dict[int, str] = {}

    async for item in source_stream:
        # ── 轨 1：已是 wire 事件（CoApis 的 runner 多数直接产出 Event）──
        if isinstance(item, (Event,)):
            yield item
            continue

        if isinstance(item, dict):
            ev = _dict_item_to_event(item)
            if ev is not None:
                yield ev
            continue

        # ── 轨 2：agentscope Msg → wire Message 帧 ──
        if not hasattr(item, "content") and not hasattr(item, "role"):
            continue

        key = id(item)
        if key not in msg_ids:
            msg_ids[key] = _new_id()

        blocks = _blocks_of(item)
        # 实测 wire 契约：Message.content 只收 7 类内容块，工具调用/结果以
        # DataContent 承载并归到 role=tool 的独立帧（见 _content_from_block）。
        # 因此这里按「内容帧 / 工具帧」分桶，各自成帧，不混在一个 Message 里。
        text_contents: List[Any] = []
        tool_payloads: List[Any] = []
        for block in blocks:
            try:
                for c in _content_from_block(block):
                    if isinstance(c, DataContent) and isinstance(c.data, dict) and c.data.get("kind") in (
                        "tool_call",
                        "tool_result",
                    ):
                        tool_payloads.append(c)
                    else:
                        text_contents.append(c)
            except Exception as exc:  # noqa: BLE001 - 单块失败不炸整条消息
                # 显式告警 + 块类型：静默跳过曾让两个字段形态 bug 藏了很久，
                # 这里必须留下可检索的证据，而不是只留一句 warning。
                logger.warning(
                    "wire 内容块转换失败（已跳过该块）: block_type=%r err=%s",
                    _block_kind(block),
                    exc,
                )

        base_role = _msg_role(item)

        if text_contents:
            yield Message(
                id=msg_ids[key],
                object="message",
                status=RunStatus.InProgress,
                role=base_role,
                content=text_contents,
            )

        if tool_payloads:
            yield Message(
                id=msg_ids[key],
                object="message",
                status=RunStatus.InProgress,
                # Message.role 是 Literal['assistant','system','user','tool']，
                # 工具帧归到 tool 角色，与内容帧区分（实测字段类型）。
                role="tool",
                content=tool_payloads,
            )