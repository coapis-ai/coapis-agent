# -*- coding: utf-8 -*-
"""reasoning 消息收尾守卫：修复「思考卡永不折叠」。

背景（2026-12-17 探针实测复现，锚点见 MEMORY）：
库适配器 ``adapt_agentscope_message_stream``
（agentscope_runtime/adapters/agentscope/stream.py）只在「本轮最后一条」
或「工具调用开始」两个时机给 reasoning 消息补 ``completed()``。两种场景
会漏发，reasoning 永远停在 ``in_progress``：

  * S2 —— thinking 与正文被拆成两条不同 ``msg.id`` 的消息：前一条 reasoning
    既等不到 ``last`` 也等不到 ``tool_start``，被库直接放弃；
  * S4 —— 流结束时 reasoning 仍挂着（``last`` 从没置 True）。

前端思考卡（``OperateCard/preset/Thinking``）折叠的唯一依据是 reasoning
消息 ``status`` 翻到 ``completed``（``Reasoning.js``：
``loading = status === in_progress``）。收不到 completed 就 loading 恒真，
思考卡永不收起 —— 即用户反馈的「有的卡片正常折叠、思考不折叠」。

对策（不改第三方库，落在 coapis 侧）：
跟踪「收到 ``in_progress`` 但始终没等到 ``completed``」的 reasoning 消息 id；
在 ①新一轮 reasoning 开始、②流结束 时，把这些悬空 id 交回调用方
（``stream_query``），由调用方补发 completed 事件。前端 ``Builder.handleMessage``
对不带 content 的 completed 事件会保留已累积文本、只翻状态，因此思考文本
不丢、卡片正常收起。

判定口径：只认 ``object=message`` 且 ``type=reasoning`` 的消息事件；content
增量、工具消息等一律放行、不改内部状态。纯 additive —— 正常路径
（reasoning 正常收到 completed）行为完全不变。

⚠️ 本模块刻意 **不导入 agentscope_runtime**（as2 迁移棘轮只减不增，见
``server/tests/test_as2_import_gate.py``）：只认字符串状态字面量 + getattr
读事件属性；completed 事件的构造由调用方（runner，已在白名单内）负责。
"""
from __future__ import annotations

# 与 agentscope_runtime RunStatus 取值一致（字符串常量，避免导入 runtime）
_IN_PROGRESS = "in_progress"
_COMPLETED = "completed"


class ReasoningCompletionGuard:
    """跟踪悬空的 reasoning 消息 id，交回调用方补发 completed。

    用法（stream_query 内）::

        guard = ReasoningCompletionGuard()
        async for event in super().stream_query(request, **kwargs):
            for rid in guard.feed(event):     # 需在「该事件之前」补收尾的 id
                yield _reasoning_completed_event(rid)
            yield event                       # 再放行当前事件
        for rid in guard.flush():             # 流结束兜底
            yield _reasoning_completed_event(rid)
    """

    __slots__ = ("_pending",)

    def __init__(self) -> None:
        # dict 保持插入顺序：先 in_progress 的先收尾（最旧的最可能已悬空）
        self._pending: dict[str, bool] = {}

    def feed(self, event) -> list[str]:
        """喂入一个流事件，返回需在「该事件之前」补收尾的 reasoning id。

        只关心 reasoning 消息事件；其余事件返回空列表、不改内部状态。
        """
        out: list[str] = []
        if (
            getattr(event, "object", None) == "message"
            and getattr(event, "type", None) == "reasoning"
        ):
            rid = getattr(event, "id", None)
            status = getattr(event, "status", None)
            if rid and status == _IN_PROGRESS:
                # 新一轮 reasoning 开始：此前仍挂着的 reasoning 已被库放弃
                # （没发 completed），逐个交回收尾 —— 前端先折叠旧卡再展开新卡。
                # 收尾后立即移出 pending，否则 flush 会对同一 id 重复补发。
                for pid in list(self._pending):
                    if pid != rid:
                        out.append(pid)
                        self._pending.pop(pid, None)
                self._pending[rid] = True
            elif rid and status == _COMPLETED:
                self._pending.pop(rid, None)
        return out

    def flush(self) -> list[str]:
        """流结束：交回所有仍悬空的 reasoning id。"""
        out = list(self._pending)
        self._pending.clear()
        return out