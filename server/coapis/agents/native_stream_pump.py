# -*- coding: utf-8 -*-
# Copyright 2026 蜜蜂 & CoApis Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# any later version.
#
# W2.3 §3.1 — 原生 reply_stream 事件 → v1 msg_queue 契约的桥接泵。
#
# 背景（审计文档 §3.1，2026-12-22）：
#   v1 内核用 ``print()`` 把 **累积快照 Msg** 塞进 msg_queue，上层
#   ``stream_utils.stream_agent_messages`` + agentscope_runtime 的
#   ``adapt_agentscope_message_stream`` 按 ``(Msg, last, speech)`` 三元组消费：
#   同一 ``msg.id`` 的快照文本** cumulative 增长**，适配器用 removeprefix
#   自行求增量；``last=True`` 标记该消息收尾。原生 2.x 没有 msg_queue，
#   ``reply_stream`` 直接 yield 类型化事件（TextBlockDeltaEvent 等）。
#
# 本模块把类型化事件流**翻译回** v1 快照形态，使 runner/workspace/适配器的
# 全部下游消费点零改动：
#
#   ModelCallStart ──► 新开 assistant 累加器（新 msg.id）
#   ThinkingDelta  ──► thinking 块 cumulative 快照（last=False）
#   TextDelta      ──► text 块 cumulative 快照（last=False）
#   TextBlockEnd   ──► 以事件携带的权威全文校准 text 块
#   ToolCallStart/Delta/End ──► 攒 input JSON 串，End 时定格 ToolCallBlock
#   ModelCallEnd   ──► 发 last=True 收尾快照，累加器复位
#   ToolResultStart/TextDelta/DataDelta/End ──► 独立 Msg（新 id）内的
#       ToolResultBlock 累积快照；block.id 复用 tool_call_id（适配器靠它把
#       结果关联回调用卡）
#   HintBlockEvent ──► 不入队（仅模型可见的运行环境内部提示；
#       v1 print_hint_msg 默认 False，从不进展示队列）
#   流末 Msg       ──► 作为 reply() 返回值原样交还，不再入队（避免适配器
#       因 msg.id 跳变重发全文）
#
# 快照内容用**原生 pydantic 块**（TextBlock/ThinkingBlock/ToolCallBlock/
# ToolResultBlock），保证 ``Msg.get_text_content()``/deepcopy 等下游兼容；
# tool_call→tool_use 的 dict 形态差异由既有边界 ``compat/runtime_blocks.py``
# 的 ``to_runtime_blocks`` 统一转换（runner 在把 msg 交给三方适配器前必过
# 这一层）。
from __future__ import annotations

import asyncio
import copy
import logging
import uuid
from typing import Any, AsyncIterator, Optional

from agentscope.message import (
    DataBlock,
    Msg,
    TextBlock,
    ThinkingBlock,
    ToolCallBlock,
    ToolResultBlock,
    URLSource,
    Base64Source,
)

logger = logging.getLogger(__name__)

__all__ = ["V1QueueEventPump"]


class V1QueueEventPump:
    """把原生 ``_reply()`` 事件流翻译成 v1 ``(Msg, last, speech)`` 入队契约。

    用法（CoApisAgentNative.reply 内部）::

        pump = V1QueueEventPump(agent_name=self.name, queue=self._msg_queue)
        return await pump.run(self._reply(inputs=inputs, ...))
    """

    def __init__(self, agent_name: str, queue: asyncio.Queue) -> None:
        self._name = agent_name
        self._queue = queue
        # 当前 assistant 累加器：{"id": str, "blocks": list}；None=无进行中消息
        self._acc: Optional[dict] = None
        # 当前 tool_result 累加器：{"msg_id","call_id","name","text","data"}
        self._res: Optional[dict] = None

    # ------------------------------------------------------------------
    # 入队原语（对齐 v1_agent_base.print：deepcopy + 让出事件循环）
    # ------------------------------------------------------------------
    async def _emit(self, msg: Msg, last: bool) -> None:
        try:
            await self._queue.put((copy.deepcopy(msg), last, None))
            await asyncio.sleep(0)
        except Exception:  # noqa: BLE001 - 泵不得因入队失败炸掉 reply
            logger.warning("V1QueueEventPump emit failed", exc_info=True)

    # ── 内部提示泄漏过滤（2026-12-24）─────────────────────────────────────
    # hint JSON / <system-reminder> 文本块永不进前端实时流。泄漏形态两桩
    # （会话 75982cb1 实锤）：①模型把内部 hint 原样回显进回复；②stringified
    # hint 文本孪生（写者在动态路径中，静态排查已穷尽已知写回点，见
    # native_runner_compat._scrub_internal_hint_twins 与落盘侧取证）。
    # 内部提示只给模型看；误伤成本可接受（与 kb_hint_guard 同内容过滤模式）。
    _INTERNAL_HINT_MARKERS = ('"type": "hint"', "<system-reminder>")

    def _filter_internal_hint_blocks(self, blocks: list) -> list:
        out = []
        for b in blocks:
            if getattr(b, "type", None) == "text":
                t = getattr(b, "text", "") or ""
                if any(mk in t for mk in self._INTERNAL_HINT_MARKERS):
                    continue
            out.append(b)
        return out

    def _assistant_snapshot(self, acc: dict, last: bool) -> Msg:
        return Msg(
            name=self._name,
            content=self._filter_internal_hint_blocks(list(acc["blocks"])),
            role="assistant",
            id=acc["id"],
        )

    async def _flush_acc(self, last: bool) -> None:
        if self._acc is not None:
            await self._emit(self._assistant_snapshot(self._acc, last), last)

    # ------------------------------------------------------------------
    # 累加器维护
    # ------------------------------------------------------------------
    @staticmethod
    def _upsert_single(acc: dict, kind: str, block: Any) -> None:
        """thinking/text 每轮至多一个块：原地替换，不存在则追加。"""
        for i, b in enumerate(acc["blocks"]):
            if getattr(b, "type", None) == kind:
                acc["blocks"][i] = block
                return
        acc["blocks"].append(block)

    def _new_acc(self) -> dict:
        self._acc = {"id": uuid.uuid4().hex, "blocks": []}
        return self._acc

    def _new_res(self, call_id: str, name: str) -> dict:
        self._res = {
            "msg_id": uuid.uuid4().hex,
            "call_id": call_id,
            "name": name,
            "text": "",
            "data": [],
        }
        return self._res

    def _res_snapshot(self, res: dict) -> Msg:
        output: list = []
        if res["text"]:
            output.append(TextBlock(type="text", text=res["text"]))
        output.extend(res["data"])
        # role 用 assistant：2.x Msg 校验器禁止 system 角色携带非文本块
        # （实测 "System message can only contain text blocks"）。v1 队列里
        # 的 role=system 形态在 2.x 下不可构造；适配器对 tool_result 自建
        # Message(role="tool")，不读 msg.role，改角色零影响。
        return Msg(
            name="system",
            content=[
                ToolResultBlock(
                    type="tool_result",
                    id=res["call_id"],
                    name=res["name"],
                    output=output,
                ),
            ],
            role="assistant",
            id=res["msg_id"],
        )

    # ------------------------------------------------------------------
    # 事件分派
    # ------------------------------------------------------------------
    async def _handle(self, evt: Any) -> None:
        etype = getattr(evt, "type", None)
        ename = str(getattr(etype, "value", etype))

        if ename == "MODEL_CALL_START":
            # 新一轮推理：复位上一轮未收尾的累加器（正常路径已在
            # MODEL_CALL_END 收尾，这里是防御性兜底）。
            await self._flush_acc(last=True)
            self._new_acc()

        elif ename == "THINKING_BLOCK_DELTA":
            acc = self._acc or self._new_acc()
            prev = ""
            for b in acc["blocks"]:
                if getattr(b, "type", None) == "thinking":
                    prev = b.thinking
            self._upsert_single(
                acc,
                "thinking",
                ThinkingBlock(type="thinking", thinking=prev + evt.delta),
            )
            await self._flush_acc(last=False)

        elif ename == "TEXT_BLOCK_DELTA":
            acc = self._acc or self._new_acc()
            prev = ""
            for b in acc["blocks"]:
                if getattr(b, "type", None) == "text":
                    prev = b.text
            self._upsert_single(
                acc,
                "text",
                TextBlock(type="text", text=prev + evt.delta),
            )
            await self._flush_acc(last=False)

        elif ename == "TEXT_BLOCK_END":
            acc = self._acc
            if acc is None:
                return
            full = getattr(evt, "text", None)
            if full:
                self._upsert_single(
                    acc, "text", TextBlock(type="text", text=full)
                )
                await self._flush_acc(last=False)

        elif ename == "TOOL_CALL_START":
            self._acc or self._new_acc()
            self._acc["_pending_calls"] = self._acc.get("_pending_calls", {})
            self._acc["_pending_calls"][evt.tool_call_id] = {
                "name": evt.tool_call_name,
                "input": "",
            }

        elif ename == "TOOL_CALL_DELTA":
            pending = (self._acc or {}).get("_pending_calls", {})
            slot = pending.get(evt.tool_call_id)
            if slot is not None:
                slot["input"] += evt.delta

        elif ename == "TOOL_CALL_END":
            acc = self._acc
            if acc is None:
                return
            slot = acc.get("_pending_calls", {}).pop(evt.tool_call_id, None)
            if slot is None:
                return
            # input 保持 JSON 字符串形态（ToolCallBlock 契约）；非法 JSON
            # 原样保留，由 runtime_blocks 边界层兜底。
            input_val = slot["input"] or "{}"
            acc["blocks"].append(
                ToolCallBlock(
                    type="tool_call",
                    id=evt.tool_call_id,
                    name=slot["name"],
                    input=input_val,
                ),
            )
            await self._flush_acc(last=False)

        elif ename == "MODEL_CALL_END":
            await self._flush_acc(last=True)
            self._acc = None

        elif ename == "TOOL_RESULT_START":
            await self._flush_res(last=True)
            self._new_res(evt.tool_call_id, evt.tool_call_name)
            await self._emit(self._res_snapshot(self._res), False)

        elif ename == "TOOL_RESULT_TEXT_DELTA":
            res = self._res
            if res is None:
                return
            res["text"] += evt.delta
            await self._emit(self._res_snapshot(res), False)

        elif ename == "TOOL_RESULT_DATA_DELTA":
            res = self._res
            if res is None:
                return
            if getattr(evt, "url", None):
                res["data"].append(
                    DataBlock(
                        type="data",
                        source=URLSource(
                            type="url",
                            url=evt.url,
                            media_type=evt.media_type or "",
                        ),
                    ),
                )
            elif getattr(evt, "data", None):
                res["data"].append(
                    DataBlock(
                        type="data",
                        source=Base64Source(
                            type="base64",
                            data=evt.data,
                            media_type=evt.media_type or "",
                        ),
                    ),
                )
            await self._emit(self._res_snapshot(res), False)

        elif ename == "TOOL_RESULT_END":
            await self._flush_res(last=True)
            self._res = None

        elif ename == "HINT_BLOCK":
            # 不入队：hint 是运行环境内部提示（当前时间/上下文长度等），原生已把它
            # append 进模型上下文，只给模型看。v1 print_hint_msg 默认 False，从不进
            # 展示队列；旧实现在这里转成 user 角色 Msg 推前端，导致
            # <system-reminder> 渲染进对话（2026-12-23 实锤，会话 4282d349；
            # 历史侧同源泄漏见 app/runner/utils.py 的 hint 块过滤）。
            return

        elif ename in ("REPLY_END", "EXCEED_MAX_ITERS"):
            # 收尾兜底：正常路径已在 MODEL_CALL_END 发过 last=True。
            await self._flush_acc(last=True)
            await self._flush_res(last=True)
            self._acc = None
            self._res = None

        # 其余事件（REPLY_START/MODEL_CALL_START 之外的生命周期事件、
        # RequireUserConfirm/ExternalExecution/Custom 等）不入队：
        # v1 队列契约里它们没有对应形态，前端按既有事件缺省处理。

    async def _flush_res(self, last: bool) -> None:
        if self._res is not None:
            await self._emit(self._res_snapshot(self._res), last)

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------
    async def run(self, stream: AsyncIterator[Any]) -> Msg:
        """消费 ``_reply()`` 流：事件入队，返回流末 final Msg。"""
        final_msg: Optional[Msg] = None
        try:
            async for item in stream:
                if isinstance(item, Msg):
                    # 流末 final Msg：作为返回值交还，不再入队——它的
                    # msg.id 与新快照不同，入队会触发适配器重发全文。
                    final_msg = item
                    continue
                await self._handle(item)
        finally:
            # 消费方取消/异常时也把悬空累加器收尾，避免前端卡片悬停。
            try:
                await self._flush_acc(last=True)
                await self._flush_res(last=True)
            except Exception:  # noqa: BLE001
                pass
        if final_msg is None:
            raise RuntimeError("Agent did not produce a final message.")
        return final_msg