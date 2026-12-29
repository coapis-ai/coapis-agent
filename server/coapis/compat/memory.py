"""agentscope 2.x 记忆兼容层 —— ``InMemoryMemory`` 行为等价复刻.

为什么必须复刻而不是改名
------------------------
2.x 删掉了 ``agentscope.memory`` 整个模块，对话历史改为直接放在
``Agent.state.context: list[Msg]`` 里。但本项目的存量会话数据是按 v1
``InMemoryMemory.state_dict()`` 的**落盘格式**存的，格式为::

    {
      "_compressed_summary": "",
      "content": [ [ {msg dict}, ["mark", ...] ], ... ]   # (Msg, marks) 对
    }

只要这个格式变了，历史会话就再也读不出来。所以 v2 侧必须**逐字段**复刻，
而不是随便找个容器顶上。

版本策略
--------
- v1（agentscope < 2）：直接透传真品 ``agentscope.memory.InMemoryMemory``，
  行为与升级前完全一致，零风险。
- v2：用本模块的 ``_InMemoryMemoryCompat``，API 与存储格式对齐 v1。

v1 契约（实测 1.0.21）
---------------------
``add(memories, marks=None, allow_duplicates=False)`` / ``clear()`` /
``delete(msg_ids)`` / ``delete_by_mark(mark)`` /
``get_memory(mark=None, exclude_mark=None, prepend_summary=True)`` /
``size()`` / ``update_compressed_summary(summary)`` /
``update_messages_mark(new_mark, old_mark=None, msg_ids=None)`` 为协程；
``state_dict()`` / ``load_state_dict(state_dict, strict=True)`` 为同步。
属性 ``content: list[tuple[Msg, list[str]]]``。
"""
from __future__ import annotations

import enum
from typing import Any

from .msg import Msg
from .msg import is_msg

from .agentscope_v2 import V2, msg_to_dict

__all__ = ["InMemoryMemory", "MemoryBase", "MemoryMark"]


class MemoryMark(str, enum.Enum):
    """对齐 v1 私有枚举 ``agentscope.agent._react_agent._MemoryMark``。"""

    HINT = "hint"
    COMPRESSED = "compressed"


try:  # pragma: no cover - 优先取真品枚举值, 保证与 v1 号段一致
    from agentscope.agent._react_agent import _MemoryMark as _RealMark  # type: ignore

    if _RealMark.HINT.value != MemoryMark.HINT.value:  # 防 v1 改了字面值
        raise ValueError("v1 _MemoryMark.HINT 值与 compat 不一致")
    if _RealMark.COMPRESSED.value != MemoryMark.COMPRESSED.value:
        raise ValueError("v1 _MemoryMark.COMPRESSED 值与 compat 不一致")
except Exception:  # pragma: no cover - v2 上没有该私有符号, 用本模块定义
    pass


class _InMemoryMemoryCompat:
    """v1 ``InMemoryMemory`` 的行为等价复刻（仅在 agentscope 2.x 下启用）。"""

    def __init__(self) -> None:
        self.content: list[tuple[Msg, list[str]]] = []
        self._compressed_summary: str = ""

    # ── 写入 ──────────────────────────────────────────────────────────
    async def add(
        self,
        memories: Msg | list[Msg] | None,
        marks: str | list[str] | None = None,
        allow_duplicates: bool = False,
        **kwargs: Any,  # noqa: ARG002 - 接口兼容
    ) -> None:
        if memories is None:
            return
        if is_msg(memories):
            memories = [memories]
        if marks is None:
            marks = []
        elif isinstance(marks, str):
            marks = [marks]
        marks = list(dict.fromkeys(marks))  # 保序去重, 对齐 v1

        for msg in memories:
            if not allow_duplicates and any(m.id == msg.id for m, _ in self.content):
                continue
            self.content.append((msg, list(marks)))

    async def clear(self) -> None:
        self.content.clear()
        self._compressed_summary = ""

    async def delete(
        self,
        msg_ids: list[str],
        **kwargs: Any,  # noqa: ARG002
    ) -> int:
        before = len(self.content)
        self.content = [(m, mk) for m, mk in self.content if m.id not in msg_ids]
        return before - len(self.content)

    async def delete_by_mark(
        self,
        mark: str | list[str],
        **kwargs: Any,  # noqa: ARG002
    ) -> int:
        marks = [mark] if isinstance(mark, str) else list(mark)
        before = len(self.content)
        self.content = [(m, mk) for m, mk in self.content if not set(mk) & set(marks)]
        return before - len(self.content)

    # ── 读取 ──────────────────────────────────────────────────────────
    async def get_memory(
        self,
        mark: str | None = None,
        exclude_mark: str | None = None,
        prepend_summary: bool = True,
        **kwargs: Any,  # noqa: ARG002
    ) -> list[Msg]:
        exclude = {exclude_mark} if exclude_mark else set()
        out: list[Msg] = []
        for msg, mk in self.content:
            if mark is not None and mark not in mk:
                continue
            if exclude & set(mk):
                continue
            out.append(msg)
        if prepend_summary and self._compressed_summary:
            out.insert(
                0,
                Msg(
                    name="memory_summary",
                    role="system",
                    content=self._compressed_summary,
                ),
            )
        return out

    async def size(self) -> int:
        return len(self.content)

    async def update_compressed_summary(self, summary: str) -> None:
        self._compressed_summary = summary

    async def update_messages_mark(
        self,
        new_mark: str | None,
        old_mark: str | None = None,
        msg_ids: list[str] | None = None,
    ) -> int:
        touched = 0
        for i, (msg, mk) in enumerate(self.content):
            if msg_ids is not None and msg.id not in msg_ids:
                continue
            if old_mark is not None and old_mark not in mk:
                continue
            marks = list(mk)
            if old_mark is not None:
                marks.remove(old_mark)
            if new_mark is not None and new_mark not in marks:
                marks.append(new_mark)
            self.content[i] = (msg, marks)
            touched += 1
        return touched

    # ── 序列化（v1 落盘格式契约，改动即数据事故）────────────────────
    def state_dict(self) -> dict:
        # 2026-12-15（P2-1 循环守卫提示不入库）：HINT 标记的消息是临时系统提示
        # （循环守卫提示、计划 hint 等），设计上用完即由 delete_by_mark(HINT) 清掉。
        # 正常时序下不会落盘；但若回合在"已 add、未 delete"之间被打断（中断/异常/
        # 提前保存），state_dict 会把它们序列化进会话文件，下次加载就污染历史。
        # 这里在序列化口直接过滤 HINT，兜底治本。格式不变（仍是 [msg_dict, marks]
        # 对），只是少落临时条目，不触碰 v1 落盘契约。
        return {
            "_compressed_summary": self._compressed_summary,
            "content": [
                [msg_to_dict(m), list(mk)]
                for m, mk in self.content
                if MemoryMark.HINT.value not in mk
            ],
        }

    def load_state_dict(
        self,
        state_dict: dict,
        strict: bool = True,
    ) -> None:
        loaded: list[tuple[Msg, list[str]]] = []
        for item in state_dict.get("content", []):
            # v1 存的是 [msg_dict, marks]; 容错处理纯 dict 的老数据
            if isinstance(item, (list, tuple)) and len(item) == 2:
                msg_dict, marks = item
            elif isinstance(item, dict):
                msg_dict, marks = item, []
            else:
                if strict:
                    raise ValueError(f"无法解析记忆条目: {type(item).__name__}")
                continue
            try:
                # 必须走宽松构造, 不能用 model_validate: 2.x 在 Msg 上挂了
                # validate_role_content, 要求 user 角色的 content 是带 type 的
                # 块列表; 而 state_dict() 落的是 v1 的裸字符串形态。用严格校验
                # 会把**我们自己写的**旧格式条目静默丢弃 —— 进程重启即丢历史会话。
                loaded.append((Msg(**msg_dict), list(marks or [])))
            except Exception:
                if strict:
                    raise
        self.content = loaded
        self._compressed_summary = state_dict.get("_compressed_summary", "") or ""

    # StateModule 在 v2 已删; 保留空实现, 避免调用点炸
    def register_state(
        self,
        attr_name: str,
        custom_to_json: Any = None,
        custom_from_json: Any = None,
    ) -> None:
        return


if V2:
    InMemoryMemory = _InMemoryMemoryCompat  # type: ignore[assignment]

    # B2: 内迁的 v1 回环需要**真** MemoryBase 作基类与类型注解，空占位会让
    # 子类化与 isinstance 语义静默失真。这里改用上游 1.0.21 的内迁实现。
    from ._v1_impl.v1_memory_base import MemoryBase  # type: ignore[no-redef]

    # 2.x 整删了 agentscope.memory，长期记忆基类同样内迁真实现。
    from ._v1_impl.v1_lt_memory_base import LongTermMemoryBase  # type: ignore

    _LongTermMemoryBase = LongTermMemoryBase

else:  # pragma: no cover - v1 分支: 全部透传真品, 零行为变更
    from agentscope.memory import (  # type: ignore
        InMemoryMemory,
        MemoryBase,
        LongTermMemoryBase,
    )

    _LongTermMemoryBase = LongTermMemoryBase
