# -*- coding: utf-8 -*-
"""agentscope 原生事件流 → wire ``Event`` 流（B3 阶段二 + 2026-12-28 状态机移植）。

演进史
------
B3 阶段二首版本模块是"自有简化实现"：每个喂入项按 ``id(item)`` 独立成帧、
全量快照、全部 ``in_progress``、thinking 当正文。真流量帧审计（2026-12-28）
坐实这丢失了上游 ``adapters/agentscope/stream.py`` 的三条核心语义：

1. **msg.id 分组**——上游按 ``msg.id`` 切段，同段快照累积进同一个 wire
   ``Message``（一个 id = 前端一个气泡）；旧实现按 Python 对象 id 分帧，
   每条回复的每帧快照各得一个 id → "1 条回复 17 个气泡"；
2. **增量 diff**——上游用 ``removeprefix`` 对累积快照求增量、yield
   ``delta=True`` 内容帧；旧实现每帧全量快照 → 前端收到 N 份重复全文；
3. **reasoning 分流**——上游把 ``thinking`` 块导入 ``type="reasoning"`` 的
   独立 ``Message``；旧实现当普通正文 → 英文思考过程直接糊在回答里。

本版本把上游状态机**原样移植**到轨 2（轨 1 wire Event 直通、dict 兜底轨
保持不变），输入形态与上游一致：真实 ``query_handler`` 产出
``(to_runtime_blocks(msg), last)``（runner.py:3515），pump
（``agents/native_stream_pump.py``）保证**累积快照 + 同段同 msg.id +
段尾 last=True** —— 正是上游 diff 逻辑的预期输入。

对上游的有意适配（每条都有实锤依据，勿"顺手改回"）
----------------------------------------------------
* **text/reasoning 各自独立槽位索引**（``text_index``/``reasoning_index``）：
  上游两条分支共用一个 ``index`` 变量——段中途再出现 thinking 快照时，
  reasoning 分支收尾把 ``index`` 复位 None，正文延续帧就会另开新槽
  （实测探针：槽0"你好"+槽1"，世界"+空槽），文本被劈碎。CoApis 的泵
  （``_upsert_single``）整段保留 thinking 块，每帧必踩。移植时拆成两个
  索引，每段正文/推理各积累一个槽。
* **yield 点快照**（``model_copy(deep=True)``）：上游对同一 ``Message``
  对象多次 yield（in_progress → completed），惰性 SSE 下消费方持有的旧帧
  引用会被后续就地改写——contract.py:270 已为此修过 AgentResponse 的同款
  bug（实测 seq=[3,3,2,3]）。状态机帧同理，每次 yield 出独立快照。
* **metadata 用 getattr**：上游直接 ``msg.metadata``，compat/v1 Msg 未必
  携带该属性，缺失不得崩流。
* **不二次 deepcopy**：上游每帧 ``copy.deepcopy(msg)``；CoApis 的泵侧已
  ``deepcopy`` 后入队（native_stream_pump._emit），单消费者链路，跳过以
  省长流 O(n²) 拷贝。适配器对 ``msg.content`` 只作重绑定，不改块内容。
* **媒体块走 ``_media_content``**：compat 已把 ``source`` 摊平为顶层
  ``url``/``media_type``/``data``（见 ``_media_content`` 文档），上游只读
  ``source`` dict 的分支对 compat 块取不到值；且媒体一律新开内容槽
  （不复用文本索引），规避上游"文本后随媒体"时 delta 路径
  ``pre_content.text += new_content.text`` 的属性错误/字段污染。
* **tool_use input 为 str 时原样透传**：上游假定 input 是 dict 直接
  ``json.dumps``；compat 归一化通常已把 JSON 字符串解码成 dict
  （``compat/msg.py::_decode_input`` / ``runtime_blocks`` 同款），但非法
  JSON 会保留字符串，此时再 dumps 会双重编码。
* **段切换/流末补收尾**：上游在 ``msg.id`` 跳变时直接丢弃未收尾消息、
  流末也不收尾（依赖生产方必发 last=True）。CoApis 加两道防御性收尾：
  段切换前与流末对残留消息/推理消息补 ``completed``，前端不会永挂
  in-progress 气泡。真实泵路径段尾必有 last=True，此分支常态空转。
* **thinking 段尾不复位 ``should_start_reasoning_message``**：上游原文即
  如此（text 分支有复位、thinking 分支没有），忠实移植不修——真实泵
  每段至多一个思考段（``_upsert_single`` 原地替换），触发不了；要修
  另开批次。

**明确不搬的上游分支**：``type_converters``（``out_type_converters`` 实测
恒为空 dict，runner/base.py:44，无人注入）；``enable_brief``/
``inject_usage_callback``（CoApis 无此配置，形参保留兼容签名）。
"""
from __future__ import annotations

import json
import logging
import uuid
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional

from coapis.compat.runtime_schemas import (
    AgentResponse,
    AudioContent,
    DataContent,
    Event,
    FileContent,
    FunctionCall,
    FunctionCallOutput,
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

#: 已知块词表（compat 归一化形态）。不在表内的 dict 块走 text 字段兜底，
#: 兜底不到则告警跳过——不把 dict repr 塞进对话（上游是 ``f"{element}"``
#: 整块字符串化，会把 Python dict 原文喷给用户）。
_KNOWN_BLOCK_TYPES = frozenset(
    {
        "text",
        "thinking",
        "reasoning",
        "tool_use",
        "tool_result",
        "image",
        "audio",
        "video",
        "file",
        "data",
    }
)


def _enum_value(v: Any) -> str:
    """枚举 / 可调用 / 字符串 → 字符串（上游同名 helper 的语义）。"""
    if v is None:
        return ""
    if callable(v):
        v = v()
    return str(v.value if hasattr(v, "value") else v)


def _new_id() -> str:
    return uuid.uuid4().hex


def _update_obj_attrs(obj: Any, **attrs: Any) -> Any:
    """只 setattr 对象已有的属性（上游 ``adapters/utils.py`` 原样移植）。"""
    for key, value in attrs.items():
        if hasattr(obj, key):
            setattr(obj, key, value)
    return obj


def _block_kind(block: Any) -> str:
    """块类型（兼容 CompatBlock / 原生块 / dict）。

    实测：``compat.normalize_content`` 产出的是 **``CompatBlock``（dict 子类）**，
    其 ``type`` 已被归一化成 v1 语义 —— ``thinking`` / ``tool_use`` /
    ``tool_result`` / ``image`` / ``audio`` / ``video`` / ``text``，
    而**不是** agentscope 2.x 原生的 ``tool_call`` / ``data``。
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


def _media_content(block: Any, kind: str) -> Any:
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


def _mcp_call_cls() -> Any:
    """McpCall 延迟取类（避免顶层 import 面扩大；MCP 工具块才用到）。"""
    from coapis.compat.runtime_schemas import McpCall

    return McpCall


def _mcp_call_output_cls() -> Any:
    from coapis.compat.runtime_schemas import McpCallOutput

    return McpCallOutput


async def adapt_stream_to_wire_events(
    source_stream: AsyncGenerator[Any, None],
    type_converters: Optional[Dict[str, Callable[..., Event]]] = None,
    enable_brief: Optional[bool] = None,
    inject_usage_callback: _INJECT_USAGE_CALLBACK = None,
) -> AsyncGenerator[Event, None]:
    """把 ``query_handler`` 的原生流转成 wire ``Event`` 流。

    轨 2 为上游 ``adapt_agentscope_message_stream`` 状态机的移植版
    （msg.id 分组 + removeprefix 增量 + reasoning 分流 + 工具调用/结果
    独立帧），适配清单见模块 docstring。
    """
    if type_converters:
        logger.debug(
            "adapt_stream_to_wire_events: type_converters 未被使用；"
            "类型转换由自有块分发承担",
        )

    # ── 上游状态机初始化（stream.py:33-55 原样；index 拆双份见 docstring） ──
    msg_id: Optional[str] = None
    last_content = ""
    metadata = None
    usage = None
    tool_start = False
    message = Message(type=MessageType.MESSAGE, role="assistant")
    reasoning_message = Message(type=MessageType.REASONING, role="assistant")
    local_truncate_memory = ""
    local_truncate_reasoning_memory = ""
    should_start_message = True
    should_start_reasoning_message = True
    tool_use_messages_dict: Dict[Any, Message] = {}
    tool_result_messages_dict: Dict[Any, Message] = {}
    text_index: Optional[int] = None
    reasoning_index: Optional[int] = None

    async for item in source_stream:
        # wave-2 W2-2：保活帧无 msg 语义，直接跳过状态机，防无 id 提升触发
        # 换段复位、丢掉在途累积。
        if isinstance(item, dict) and item.get("type") == "heartbeat":
            continue
        # 真实 query_handler 产出 ``(msg, last)`` 元组（runner.py:3515）。
        # B3 首版漏解包 → 0 帧空壳（2026-12-28 实锤）；二版解包后丢 ``last``
        # → 状态机收不到段尾信号、消息永不 completed。两处都在这补齐。
        last = False
        if isinstance(item, tuple):
            if len(item) > 1:
                last = bool(item[1])
            item = item[0]

        # ── 轨 1：已是 wire 事件，直通 ──
        if isinstance(item, Event):
            yield item
            continue

        if isinstance(item, dict):
            ev = _dict_item_to_event(item)
            if ev is not None:
                yield ev
            continue

        # ── 轨 2：Msg 形态 → 上游状态机 ──
        if not hasattr(item, "content") and not hasattr(item, "role"):
            continue

        # msg.id 分组（上游 stream.py:64-84）：新段 → 全状态复位。
        mid = _enum_value(getattr(item, "id", None)) or f"obj:{id(item)}"
        if mid != msg_id:
            # CoApis 补强（上游无）：换段前把上一段残留消息收尾，避免前端
            # 永挂 in-progress 气泡。真实泵/内核段尾必发 last=True，常态空转。
            if not should_start_message and message.content:
                yield message.completed().model_copy(deep=True)
            if not should_start_reasoning_message and reasoning_message.content:
                yield reasoning_message.completed().model_copy(deep=True)

            local_truncate_memory = ""
            local_truncate_reasoning_memory = ""
            last_content = ""

            message = Message(type=MessageType.MESSAGE, role="assistant")
            reasoning_message = Message(
                type=MessageType.REASONING,
                role="assistant",
            )
            should_start_message = True
            should_start_reasoning_message = True
            text_index = None
            reasoning_index = None
            # 工具调用块只会出现在段尾快照（上游注释原样）
            tool_start = False
            msg_id = mid

        # content 取值：str 走上游 last_content 轨（流末统一收尾），
        # 列表走块分发。
        raw_content = getattr(item, "content", None)
        if raw_content is None:
            continue
        if isinstance(raw_content, str):
            if raw_content:
                last_content = raw_content
            continue

        blocks = _blocks_of(item)

        # tool_use 块拆分（上游 stream.py:86-104 原样）：段内首个含工具块的
        # 快照整块处理并置 tool_start；其后再含工具块的快照只处理工具块
        # （用于给已开启的调用卡补参数/收尾）。
        if blocks:
            new_blocks: List[Any] = []
            new_tool_blocks: List[Any] = []
            for block in blocks:
                if _block_kind(block) == "tool_use":
                    new_tool_blocks.append(block)
                else:
                    new_blocks.append(block)
            if new_tool_blocks:
                if tool_start:  # only for close the last msg
                    blocks = new_tool_blocks
                else:
                    tool_start = True
            else:
                blocks = new_blocks

        if not blocks:
            continue

        usage = getattr(item, "usage", None)
        metadata = getattr(item, "metadata", None)

        for element in blocks:
            # 非 dict/str 元素兜底：正常链路（to_runtime_blocks /
            # normalize_content）已全数 dict 化；漏网的 pydantic 块尝试
            # model_dump，再不行告警跳过——上游此处会 AttributeError 崩流。
            if not isinstance(element, (str, dict)):
                dumper = getattr(element, "model_dump", None)
                element = None
                if callable(dumper):
                    try:
                        dumped = dumper()
                        if isinstance(dumped, dict):
                            element = dumped
                    except Exception:  # noqa: BLE001
                        element = None
                if element is None:
                    logger.warning("wire 跳过无法识别的内容项: %r", type(element).__name__)
                    continue

            # 字符串元素（上游 stream.py:117-137 原样）：直接增量 yield，
            # 不参与 removeprefix diff。
            if isinstance(element, str):
                if element:
                    if should_start_message:
                        text_index = None
                        message = _update_obj_attrs(
                            message, metadata=metadata, usage=usage,
                        )
                        yield message.in_progress().model_copy(deep=True)
                        should_start_message = False
                    text_delta_content = message.add_delta_content(
                        new_content=TextContent(delta=True, index=text_index, text=element),
                    )
                    text_index = text_delta_content.index
                    yield text_delta_content
                continue

            etype = _enum_value(element.get("type")) or _block_kind(element)

            # 未知块：兜底取 text 字段（旧 B3 行为），取不到告警跳过。
            if etype not in _KNOWN_BLOCK_TYPES:
                fallback_text = element.get("text")
                if isinstance(fallback_text, str) and fallback_text:
                    if should_start_message:
                        text_index = None
                        message = _update_obj_attrs(
                            message, metadata=metadata, usage=usage,
                        )
                        yield message.in_progress().model_copy(deep=True)
                        should_start_message = False
                    text_delta_content = message.add_delta_content(
                        new_content=TextContent(
                            delta=True, index=text_index, text=fallback_text,
                        ),
                    )
                    text_index = text_delta_content.index
                    yield text_delta_content
                else:
                    logger.warning("wire 跳过未知内容块: type=%r", etype)
                continue

            # ── text 块（上游 stream.py:181-227 移植；index→text_index） ──
            if etype == "text":
                text = element.get("text", "")
                if text:
                    if should_start_message:
                        text_index = None
                        message = _update_obj_attrs(
                            message, metadata=metadata, usage=usage,
                        )
                        yield message.in_progress().model_copy(deep=True)
                        should_start_message = False

                    text_delta_content = TextContent(
                        delta=True,
                        index=text_index,
                        text=text.removeprefix(local_truncate_memory),
                    )
                    local_truncate_memory = element.get("text", "")
                    text_delta_content = message.add_delta_content(
                        new_content=text_delta_content,
                    )
                    text_index = text_delta_content.index

                    if text_delta_content.text:
                        yield text_delta_content

                    if last or tool_start:
                        completed_content = message.content[text_index]
                        if completed_content.text:
                            completed_content.completed()
                            yield completed_content.model_copy(deep=True)
                        message = _update_obj_attrs(
                            message, metadata=metadata, usage=usage,
                        )
                        yield message.completed().model_copy(deep=True)
                        message = Message(
                            type=MessageType.MESSAGE, role="assistant",
                        )
                        text_index = None
                        should_start_message = True

            # ── thinking 块 → 独立 reasoning 消息（上游 stream.py:229-283
            #    移植；index→reasoning_index）。注意上游段尾收尾后**不复位**
            #    should_start_reasoning_message，忠实移植不修，见 docstring。 ──
            elif etype in ("thinking", "reasoning"):
                reasoning = element.get("thinking", "") or element.get("text", "") or ""
                if reasoning:
                    if should_start_reasoning_message:
                        reasoning_index = None
                        reasoning_message = _update_obj_attrs(
                            reasoning_message, metadata=metadata, usage=usage,
                        )
                        yield reasoning_message.in_progress().model_copy(deep=True)
                        should_start_reasoning_message = False
                    text_delta_content = TextContent(
                        delta=True,
                        index=reasoning_index,
                        text=reasoning.removeprefix(local_truncate_reasoning_memory),
                    )
                    # 同源存储（2026-12-29 审计阶段二 #10h / P3-16）：记忆
                    # 必须存"刚读出来的那个累积快照"本身。 旧版只存
                    # element["thinking"]，块以 text 字段承载时存成 ""，
                    # removeprefix 变 no-op → 每快照全量重发 → 前端追加合并
                    # 后推理文本逐快照翻倍。
                    local_truncate_reasoning_memory = reasoning
                    text_delta_content = reasoning_message.add_delta_content(
                        new_content=text_delta_content,
                    )
                    reasoning_index = text_delta_content.index

                    if text_delta_content.text:
                        yield text_delta_content

                    if last or tool_start:
                        completed_content = reasoning_message.content[reasoning_index]
                        if completed_content.text:
                            completed_content.completed()
                            yield completed_content.model_copy(deep=True)
                        reasoning_message = _update_obj_attrs(
                            reasoning_message, metadata=metadata, usage=usage,
                        )
                        yield reasoning_message.completed().model_copy(deep=True)
                        reasoning_message = Message(
                            type=MessageType.REASONING, role="assistant",
                        )
                        reasoning_index = None

            # ── tool_use 块 → 独立 plugin_call 消息（上游 stream.py:285-364） ──
            elif etype == "tool_use":
                call_id = element.get("id")
                if element.get("tool_type", "plugin") == "mcp":
                    msg_type = MessageType.MCP_TOOL_CALL
                    fc_cls = _mcp_call_cls()
                    fc_kwargs = {"server_label": element.get("server_label")}
                else:
                    msg_type = MessageType.PLUGIN_CALL
                    fc_cls = FunctionCall
                    fc_kwargs = {}

                plugin_call_message = tool_use_messages_dict.get(call_id)
                if plugin_call_message is None:
                    plugin_call_message = Message(type=msg_type, role="assistant")
                    data_delta_content = DataContent(
                        index=None if last else 0,
                        data=fc_cls(
                            call_id=call_id,
                            name=element.get("name"),
                            arguments="",
                            **fc_kwargs,
                        ).model_dump(),
                        delta=False,
                    )
                    plugin_call_message = _update_obj_attrs(
                        plugin_call_message, metadata=metadata, usage=usage,
                    )
                    yield plugin_call_message.in_progress().model_copy(deep=True)
                    data_delta_content.msg_id = plugin_call_message.id
                    yield data_delta_content.in_progress()
                    tool_use_messages_dict[call_id] = plugin_call_message

                # CoApis 适配：input 已是 str（非法 JSON 透传形态）时不再
                # 二次编码；dict/list 走 json.dumps（上游语义）。
                raw_input = element.get("input")
                if isinstance(raw_input, str):
                    json_str = raw_input
                else:
                    json_str = json.dumps(raw_input, ensure_ascii=False)

                data_delta_content = DataContent(
                    index=None if last else 0,
                    data=fc_cls(
                        call_id=call_id,
                        name=element.get("name"),
                        arguments=json_str,
                        **fc_kwargs,
                    ).model_dump(),
                    delta=False,
                )
                plugin_call_message = _update_obj_attrs(
                    plugin_call_message, metadata=metadata, usage=usage,
                )
                if last:
                    plugin_call_message.add_content(new_content=data_delta_content)
                    yield data_delta_content.completed()
                    yield plugin_call_message.completed().model_copy(deep=True)
                else:
                    data_delta_content.msg_id = plugin_call_message.id
                    yield data_delta_content.in_progress()

            # ── tool_result 块 → 独立 plugin_call_output 消息（上游 366-457） ──
            elif etype == "tool_result":
                call_id = element.get("id")
                msg_type = MessageType.PLUGIN_CALL_OUTPUT
                fc_cls = FunctionCallOutput
                plugin_call_message = tool_use_messages_dict.get(call_id)
                if plugin_call_message is not None:
                    # 结果帧类型跟随调用帧（MCP 调用 → MCP 输出）
                    if plugin_call_message.type == MessageType.MCP_TOOL_CALL:
                        msg_type = MessageType.MCP_TOOL_CALL_OUTPUT
                        fc_cls = _mcp_call_output_cls()

                plugin_output_message = tool_result_messages_dict.get(call_id)
                if plugin_output_message is None:
                    plugin_output_message = Message(type=msg_type, role="tool")
                    data_delta_content = DataContent(
                        index=0,
                        data=fc_cls(
                            call_id=call_id,
                            name=element.get("name"),
                            output="",
                        ).model_dump(),
                        delta=False,
                    )
                    plugin_output_message = _update_obj_attrs(
                        plugin_output_message, metadata=metadata, usage=usage,
                    )
                    yield plugin_output_message.in_progress().model_copy(deep=True)
                    data_delta_content.msg_id = plugin_output_message.id
                    yield data_delta_content.in_progress()
                    tool_result_messages_dict[call_id] = plugin_output_message

                try:
                    json_str = json.dumps(element.get("output"), ensure_ascii=False)
                except Exception:  # noqa: BLE001 - 非 JSON 输出退化为 str()
                    json_str = str(element.get("output"))

                data_delta_content = DataContent(
                    index=None if last else 0,
                    data=fc_cls(
                        call_id=call_id,
                        name=element.get("name"),
                        output=json_str,
                    ).model_dump(),
                    delta=False,
                )
                plugin_output_message = _update_obj_attrs(
                    plugin_output_message, metadata=metadata, usage=usage,
                )
                if last:
                    plugin_output_message.add_content(new_content=data_delta_content)
                    yield data_delta_content.completed()
                    yield plugin_output_message.completed().model_copy(deep=True)
                    # 上游语义：工具结果收尾后开启新的正文消息槽
                    message = Message(type=MessageType.MESSAGE, role="assistant")
                    should_start_message = True
                    text_index = None
                else:
                    data_delta_content.msg_id = plugin_output_message.id
                    yield data_delta_content.in_progress()

            # ── 媒体块（CoApis 适配：_media_content + 恒新开内容槽） ──
            elif etype in ("image", "audio", "video", "data"):
                if should_start_message:
                    text_index = None
                    message = _update_obj_attrs(
                        message, metadata=metadata, usage=usage,
                    )
                    yield message.in_progress().model_copy(deep=True)
                    should_start_message = False
                delta_content = _media_content(element, etype)
                delta_content = message.add_delta_content(new_content=delta_content)
                # 有意不更新 text_index：媒体各占新槽；复用文本索引会踩上游
                # "文本后随媒体"的 delta 路径污染（见模块 docstring）。
                yield delta_content

            # ── file 块（上游 594-628 移植，恒新开槽） ──
            elif etype == "file":
                if should_start_message:
                    text_index = None
                    message = _update_obj_attrs(
                        message, metadata=metadata, usage=usage,
                    )
                    yield message.in_progress().model_copy(deep=True)
                    should_start_message = False
                kwargs: Dict[str, Any] = {"filename": element.get("filename")}
                source = element.get("source")
                if isinstance(source, dict):
                    if source.get("type") == "url":
                        kwargs["file_url"] = source.get("url")
                    elif source.get("type") == "base64":
                        media_type = source.get("media_type", "application/octet-stream")
                        base64_data = source.get("data", "")
                        kwargs["file_url"] = f"data:{media_type};base64,{base64_data}"
                delta_content = FileContent(delta=True, index=None, **kwargs)
                delta_content = message.add_delta_content(new_content=delta_content)
                yield delta_content

    # ── CoApis 防御性收尾（上游无）：流末残留消息补 completed ──────────
    # 裸 Msg 喂法（契约测试形态）与异常生产者退出时没人打段尾信号；
    # 不收尾 → 前端永挂 in-progress 气泡。收尾后复位状态，让下方上游
    # last_content 收尾从干净状态起帧。
    if not should_start_message and message.content:
        yield message.completed().model_copy(deep=True)
    if not should_start_reasoning_message and reasoning_message.content:
        yield reasoning_message.completed().model_copy(deep=True)
    should_start_message = True
    should_start_reasoning_message = True
    message = Message(type=MessageType.MESSAGE, role="assistant")
    reasoning_message = Message(type=MessageType.REASONING, role="assistant")

    # ── 上游字符串 content 收尾（stream.py:649-683 原样） ──────────────
    # 注意上游语义：last_content 在 msg.id 跳变时被清空，故只有**最后一个**
    # 字符串 content 消息能走到这里收尾（中途的会被丢弃）。忠实保留。
    if last_content:
        if should_start_message:
            text_index = None
            message = _update_obj_attrs(message, metadata=metadata, usage=usage)
            yield message.in_progress().model_copy(deep=True)
        text_delta_content = TextContent(delta=True, index=text_index, text=last_content)
        text_delta_content = message.add_delta_content(new_content=text_delta_content)
        yield text_delta_content
        message = _update_obj_attrs(message, metadata=metadata, usage=usage)
        yield message.completed().model_copy(deep=True)