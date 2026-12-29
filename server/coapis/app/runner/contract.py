# -*- coding: utf-8 -*-
"""CoApis 自有 wire 契约生命周期原语（B3 阶段二）。

背景（实测 2026-12-27，逐行读完上游 1306 行）
--------------------------------------------
``agentscope_runtime`` 的 ``Runner``（355 行）与 ``AgentApp``（951 行）里，
CoApis 真正消费的只有两小块：

* ``Runner.stream_query``：session/user id 兜底 → seq 编号 → 首帧
  ``AgentResponse`` + ``in_progress`` 帧 → ``query_handler`` 流式适配 →
  末尾 ``completed``/``failed`` 帧；
* ``AgentApp`` 的 12 条路由（``/process``、``/process/task``、
  ``/process/task/{id}``、``/health``、``/``、``/shutdown``、``/admin/*``、
  4 条 OpenAPI 文档路由）——其余 939 行是 celery worker、A2A/AGUI 协议适配、
  redis 中断后端、四种非 agentscope 框架分支、OTel tracing、``deploy()``，
  CoApis **全部不用**（``agent_app.protocol_adapters = []`` 显式关闭）。

这两个类此前直接继承/实例化上游对象，导致删包必须连带搬 1306 行死重。
本模块把上游**实测在用的语义原语**收进 CoApis 自己的一等公民代码：

* ``SequenceNumberGenerator`` — 逐行对齐上游同名类（含默认起点 0）；
* ``coapis_stream_query`` — 对齐 ``Runner.stream_query`` 的帧序与语义，
  但只保留 ``framework_type == "agentscope"`` 一条轨（CoApis 唯一轨），
  其余四轨与 ``identity_stream_adapter`` 兜底不搬（实测 CoApis 从不设其他值）。

**语义对齐纪律**：帧序（首帧 → in_progress → 内容帧* → completed/failed）、
seq 起点、``response.usage`` 取值时机、异常转 ``Error`` 的行为，一律与上游
逐条对齐；偏离处只有一处且是有意收敛——上游对非 ``AppBaseException`` 会包成
``UnknownAgentException``，本模块保留原始异常类型（CoApis 的异常映射由
``coapis.exceptions.convert_model_exception`` 负责，包一层反而丢类型）。

schema 类本体仍由 ``coapis.compat.runtime_schemas`` 单一入口提供，本模块
不再另立第二套 schema，避免类对象分裂。
"""
from __future__ import annotations

import traceback
import uuid
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple, Union

from coapis.compat.runtime_schemas import (
    AgentRequest,
    AgentResponse,
    Error,
    Event,
    Message,
    RunStatus,
)

__all__ = [
    "SequenceNumberGenerator",
    "coapis_stream_query",
    "message_to_msgs",
]


class SequenceNumberGenerator:
    """流式事件序号生成器（逐行对齐上游同名类）。

    上游 ``engine/schemas/agent_schemas.py`` 的同名类只做两件事：自增与
    就地打号。这里保持完全一致的契约（``next()`` 返回自增前的值、
    ``yield_with_sequence`` 返回同一对象），因为前端与 CLI 都按 seq 排序消费。
    """

    def __init__(self, start: int = 0) -> None:
        self._current = start

    def next(self) -> int:
        """返回自增前的值（与上游一致，不是自增后的值）。"""
        current = self._current
        self._current += 1
        return current

    def yield_with_sequence(self, event: Event) -> Event:
        """就地打号并返回同一事件对象。"""
        event.sequence_number = self.next()
        return event


async def _call_handler_streaming(handler, *args, **kwargs):
    """调用 handler 并按流式产出（async 生成器 / 同步生成器 / 协程 / 直返）。

    逐行对齐上游 ``Runner._call_handler_streaming`` 的四分支，一个不少：
    ``AgentRunner.query_handler`` 是 async 生成器，但 mission/skill 短路路径
    存在同步返回的可能，四分支保证任一路径都不会退化成"只拿到第一个值"。
    """
    import asyncio
    import inspect

    result = handler(*args, **kwargs)

    if inspect.isasyncgenfunction(handler):
        async for item in result:
            yield item
    elif inspect.isgenerator(result):
        for item in result:
            yield item
    elif asyncio.iscoroutine(result):
        res = await result
        yield res
    else:
        yield result


def _content_block_to_msg_block(blk: Any) -> Optional[Any]:
    """wire 内容块 → agentscope 原生内容块（对齐上游 ``_message_block_to_msg``）。

    **与上游的实测差异（重要，不是漏抄）**：上游按 1.x 的
    ``ImageBlock/AudioBlock/VideoBlock`` 分发，而 agentscope 2.x 已把三者
    合并为单一 ``DataBlock(source=URLSource|Base64Source)``（实测
    ``.venv-lock/.../agentscope/message/_block.py`` 只导出
    ``TextBlock/ThinkingBlock/DataBlock/HintBlock/ToolCallBlock/ToolResultBlock``）。
    照抄上游分支会构造出不存在的类，故这里按 2.x 真值分发；上游对
    ``plugin_call/plugin_result/mcp_tool_call/mcp_tool_result/FunctionCall/FunctionCallOutput``
    的分发在本仓同样是死路——实测 CoApis 入站只造
    ``MessageType.MESSAGE`` + ``Role.USER``（``app/channels/base.py:605``、
    ``agents/workspace.py`` 四处），工具调用一律走工具轨而非入站消息轨。
    """
    from coapis.compat import TextBlock, make_media_block

    btype = getattr(blk, "type", None)
    if isinstance(btype, str) and hasattr(btype, "value"):
        btype = btype.value
    btype = str(btype) if btype is not None else ""

    if btype == "text" or (btype == "" and getattr(blk, "text", None) is not None):
        # 上游：_message_block_to_text_msg
        return TextBlock(text=blk.text)

    media_url = getattr(blk, "image_url", None) or getattr(blk, "url", None)
    media_data = getattr(blk, "data", None)

    if btype in ("image", "audio", "video"):
        # 走 compat 跨版本工厂：v1 用 Image/Audio/VideoBlock，v2 用 DataBlock
        # （上游直接构造 1.x 类，在 2.x 下会 NameError）
        if media_url is not None:
            return make_media_block(btype, str(media_url))
        if media_data is not None:
            return _base64_media_block(btype, str(media_data))
        return None

    return None


def _base64_media_block(kind: str, data: str) -> Optional[Any]:
    """base64 媒体块——版本分发下沉到 compat 层。

    业务层（本文件在 ``coapis/app/runner/`` 下，不属 as2 棘轮豁免区）禁止
    直连 v1 专用符号 ``ImageBlock/AudioBlock/VideoBlock``（棘轮实测拦截），
    故一律走 ``compat.make_base64_media_block``。
    """
    from coapis.compat import make_base64_media_block

    return make_base64_media_block(kind, data)


def message_to_msgs(input_messages: List[Any], type_converters: Optional[Dict[str, Any]] = None) -> List[Any]:
    """wire ``Message`` 列表 → agentscope ``Msg`` 列表。

    对齐上游 ``adapters/agentscope/message.py::message_to_agentscope_msg`` 的
    实测在用语义（393 行逐行读完），保留三条活路径：

    1. **original_id 分组**：分组键取 ``metadata["original_id"]``，无 metadata
       时回落 ``msg.id``；同组**只保留首条的 name/role/metadata**，后续同组
       消息的 content 被追加到首条 Msg（逐行对齐上游 ``message.py:363-388``）。
       CoApis 的附件/多段入站靠这个，因此必须保留。
    2. **role 多态**：上游 ``role()`` 可调用、可为枚举；一并兼容。
    3. **多模态块**：按 agentscope 2.x 的 ``DataBlock`` 真值分发（见
       ``_content_block_to_msg_block``）。

    不搬的路径（实测为死路）：``plugin_call`` / ``plugin_result`` /
    ``mcp_tool_call`` / ``mcp_tool_result`` / ``FunctionCall`` /
    ``FunctionCallOutput`` / ``reasoning`` / ``hint`` 入站分发——CoApis 入站
    只造 ``MessageType.MESSAGE`` + ``Role.USER``，且上游的 MCP 客户端探测
    （``get_client_for_session`` 遍历 toolkit）在 CoApis 恒为空集。
    """
    from collections import OrderedDict

    from coapis.compat import Msg

    if type_converters:
        import logging

        logging.getLogger(__name__).debug(
            "message_to_msgs: type_converters is not used; "
            "the type conversion is done by the type converter",
        )

    # ── 逐条转换（对齐上游 ``_convert_one`` 的实测在用语义）──────────────
    converted: List[Tuple[Any, Any]] = []  # (wire_msg, agentscope_Msg)

    for msg in input_messages:
        role = getattr(msg, "role", None) or "user"
        if callable(role):
            role = role()
        role = str(role.value if hasattr(role, "value") else role)

        # 上游：metadata 里可覆盖 name（original_name）与内嵌 metadata
        metadata = getattr(msg, "metadata", None)
        name = getattr(msg, "name", None) or role
        inner_metadata: Any = None
        if isinstance(metadata, dict):
            if metadata.get("original_name"):
                name = metadata["original_name"]
            if "metadata" in metadata:
                inner_metadata = metadata["metadata"]

        blocks = [
            blk
            for blk in (
                _content_block_to_msg_block(b) for b in (getattr(msg, "content", None) or [])
            )
            if blk is not None
        ]

        am = Msg(name=name, content=blocks, role=role, metadata=inner_metadata)
        converted.append((msg, am))

    # ── 按 original_id 分组（逐行对齐上游 message.py:363-388）────────────
    # 上游语义（实测，与我最初的假设不同，故照此实现）：
    #   * 分组键 = ``metadata["original_id"]``，无 metadata 时回落 ``msg.id``；
    #   * 同组**只保留首条的 name/role/metadata**，后续同组消息的 content
    #     被 ``extend`` 追加到首条 Msg 上；
    #   * 结果 Msg 的 ``id`` 被显式设为分组键。
    grouped: "OrderedDict[Any, Any]" = OrderedDict()
    for wire_msg, am in converted:
        metadata = getattr(wire_msg, "metadata", None)
        if metadata:
            orig_id = metadata.get("original_id", am.id)
        else:
            orig_id = getattr(wire_msg, "id", None) or am.id

        if orig_id not in grouped:
            am.id = orig_id
            grouped[orig_id] = am
        else:
            grouped[orig_id].content.extend(am.content)

    return list(grouped.values())


async def coapis_stream_query(
    runner: Any,
    request: Union[AgentRequest, dict],
    **kwargs: Any,
) -> AsyncGenerator[Event, None]:
    """CoApis 版 ``Runner.stream_query``：帧序与上游逐条对齐。

    与上游的唯一有意差异（见模块 docstring「语义对齐纪律」）：异常不再被包成
    ``UnknownAgentException``，原始异常类型与 traceback 原样进 ``Error``，
    由 ``coapis.exceptions.convert_model_exception`` 统一映射。

    Args:
        runner: 提供 ``query_handler`` / ``in_type_converters`` /
            ``out_type_converters`` 的 runner 实例。
        request: wire 请求对象或等价 dict。
    """
    if isinstance(request, dict):
        request = AgentRequest(**request)

    # session/user id 兜底：与上游一致（user_id 缺省回落 session_id）
    request.session_id = request.session_id or str(uuid.uuid4())
    request.user_id = request.user_id or request.session_id

    seq_gen = SequenceNumberGenerator()

    response = AgentResponse(id=request.id)
    response.session_id = request.session_id

    # ── 与上游的一处**有意修正**（实测出的真缺陷，不是风格差异）──────────
    # 上游把同一个 ``AgentResponse`` 对象 yield 多次（首帧 → in_progress →
    # 终帧），而 ``in_progress()``/``completed()`` 返回的都是**同一对象**
    # （实测 ``r.in_progress() is r`` 为 True），``yield_with_sequence`` 又就地
    # 改写 ``sequence_number``。SSE 生成器是惰性的：消费方持有的前一帧引用会被
    # 后续打号就地覆盖，实测发出序变成 ``seq=[3,3,2,3]``（应 ``[0,1,2,3]``），
    # 前端按 seq 排序/去重就会错乱。
    #
    # 修法：每个 response 帧 yield 一份**独立快照**（model_copy），使各帧的
    # seq 与 status 互不干扰。内容帧（Message）本就是独立对象，不受影响。
    yield seq_gen.yield_with_sequence(response.model_copy(deep=True))

    response.in_progress()
    yield seq_gen.yield_with_sequence(response.model_copy(deep=True))

    query_kwargs: Dict[str, Any] = {"request": request, "response": response}

    # CoApis 唯一轨：framework_type == "agentscope"。上游此处按
    # framework_type 五路分支，其余四轨 CoApis 从不设置，故不搬。
    query_kwargs["msgs"] = message_to_msgs(
        request.input,
        type_converters=getattr(runner, "in_type_converters", None),
    )

    from coapis.app.runner.wire_stream import adapt_stream_to_wire_events

    error: Optional[Error] = None
    try:
        async for event in adapt_stream_to_wire_events(
            source_stream=_call_handler_streaming(
                runner.query_handler,
                **query_kwargs,
            ),
            type_converters=getattr(runner, "out_type_converters", None),
        ):
            if event.status == RunStatus.Completed and event.object == "message":
                response.add_new_message(event)
            yield seq_gen.yield_with_sequence(event)
    except Exception as exc:  # noqa: BLE001 - 上游同样在此吞掉并转 Error 帧
        import logging

        error = Error(code=getattr(exc, "code", "internal_error"), message=str(exc))
        logging.getLogger(__name__).error(
            "%s: %s",
            error.model_dump(),
            traceback.format_exc(),
        )

    # usage 取最后一条 output 的 usage（与上游一致；空 output 走 IndexError 兜底）
    try:
        if response.output:
            response.usage = response.output[-1].usage
    except IndexError:
        pass

    if error:
        response.failed(error)
    else:
        response.completed()
    # 终帧同样出独立快照（见上方注释：避免 seq 被后续打号覆盖）
    yield seq_gen.yield_with_sequence(response.model_copy(deep=True))