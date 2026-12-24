"""B6 TaskCreate 死循环断根锁（2026-12-23）。

死循环根因链：
1. 2.x 原生 append_context 把一轮的 text/thinking/tool_use/tool_result
   聚拢进同一条 assistant 消息；
2. 某轮出现 1 个孤儿 tool_use（并行调用中单条 result 丢失）；
3. _sanitize_tool_messages 检测 pending 非空 → 升级
   _remove_unpaired_tool_messages；
4. 该函数按 v1 分消息假设，在同一条消息内找不到"后续消息的 result"
   → 整条聚拢消息被判未配对删光 → 全部工具历史蒸发；
5. 模型看不到自己的调用 → 无限重试（实测烧 277+ 次调用）。

修复：_strip_unpaired_tool_blocks 块级清理——只删孤儿块，
消息本体与成对历史全部保留。本文件锁死该行为。
"""
from __future__ import annotations

import pytest

from coapis.agents.utils.tool_message_utils import (
    _sanitize_tool_messages,
    extract_tool_ids,
)
from coapis.compat import Msg


def _assistant_round(
    *,
    call_ids: list[str],
    result_ids: list[str] | None = None,
    text: str = "好的，我来创建任务",
) -> Msg:
    """复刻 2.x 聚拢布局：一轮的 text/thinking/tool_use/tool_result 同条消息。"""
    blocks: list[dict] = [{"type": "text", "text": text}]
    for cid in call_ids:
        blocks.append({
            "type": "tool_use", "id": cid, "name": "TaskCreate",
            "input": {"subject": f"任务{cid}"},
        })
    for rid in (result_ids if result_ids is not None else call_ids):
        blocks.append({
            "type": "tool_result", "id": rid, "name": "TaskCreate",
            "output": [{"type": "text", "text": "ok"}],
        })
    return Msg(name="assistant", role="assistant", content=blocks)


def _count_blocks(msgs, btype: str) -> int:
    return sum(
        1
        for m in msgs
        for b in (m.content if isinstance(m.content, list) else [])
        if isinstance(b, dict) and b.get("type") == btype
    )


def _msg_ids(msgs, btype: str) -> set[str]:
    out: set[str] = set()
    for m in msgs:
        content = m.content if isinstance(m.content, list) else []
        for b in content:
            if isinstance(b, dict) and b.get("type") == btype and b.get("id"):
                out.add(b["id"])
    return out


class TestAggregatedLayoutOrphan:
    """聚拢布局孤儿场景 —— 死循环断根主锁。"""

    def test_orphan_use_keeps_all_paired_history(self):
        """1 个孤儿 use 只删孤儿块本身，成对历史一个不少。

        修复前：整条消息被删光（use=0/res=0），触发无限重试。
        """
        msgs = [
            Msg(name="user", role="user", content="帮我创建任务"),
            _assistant_round(call_ids=["c1", "c2"]),
            _assistant_round(call_ids=["c3", "c4", "c5"],
                             result_ids=["c3", "c4"]),  # c5 孤儿
        ]
        out = _sanitize_tool_messages(msgs)

        # 消息数不减（绝不整条删）
        assert len(out) == 3
        # 成对历史全保留
        assert _msg_ids(out, "tool_use") == {"c1", "c2", "c3", "c4"}
        assert _msg_ids(out, "tool_result") == {"c1", "c2", "c3", "c4"}
        # 孤儿块被精确清除
        assert "c5" not in _msg_ids(out, "tool_use")
        # 文本保留（模型仍能看到自己说过什么）
        assert any(
            "创建任务" in str(b.get("text", ""))
            for m in out
            for b in (m.content if isinstance(m.content, list) else [])
            if isinstance(b, dict)
        )

    def test_fully_paired_aggregated_history_untouched(self):
        """全配对聚拢历史必须原样通过——正常路径零打扰。"""
        msgs = [
            Msg(name="user", role="user", content="q"),
            _assistant_round(call_ids=["a1", "a2", "a3"]),
        ]
        before = [(m.id, list(m.content)) for m in msgs]
        out = _sanitize_tool_messages(msgs)
        assert len(out) == 2
        assert _msg_ids(out, "tool_use") == {"a1", "a2", "a3"}
        assert _msg_ids(out, "tool_result") == {"a1", "a2", "a3"}

    def test_many_rounds_with_single_orphan_survives(self):
        """复刻 live 现场：10+ 轮聚拢历史混 1 个孤儿，历史必须存活。"""
        msgs = [Msg(name="user", role="user", content="继续")]
        for i in range(10):
            ids = [f"r{i}c{j}" for j in range(3)]
            results = ids[:-1] if i == 5 else ids  # 第 6 轮丢 1 个 result
            msgs.append(_assistant_round(call_ids=ids, result_ids=results))
        out = _sanitize_tool_messages(msgs)

        # 11 条消息一条不减
        assert len(out) == 11
        uses = _msg_ids(out, "tool_use")
        results_ids = _msg_ids(out, "tool_result")
        # 30 use / 29 res，孤儿恰 1 个被清 → 29/29 全配对存活
        assert len(uses) == 29
        assert uses == results_ids

    def test_orphan_result_stripped_block_level(self):
        """孤儿 result（无对应 use）同样块级清除，不整条删。"""
        msgs = [
            Msg(name="user", role="user", content="q"),
            _assistant_round(call_ids=["x1"]),
            _assistant_round(call_ids=[], result_ids=["ghost"]),
        ]
        out = _sanitize_tool_messages(msgs)
        assert len(out) == 3
        assert "ghost" not in _msg_ids(out, "tool_result")
        assert _msg_ids(out, "tool_use") == {"x1"}


class TestV1SplitLayout:
    """v1 分消息布局回归——行为改进（块级取代整条删），不回归死锁。"""

    def test_v1_orphan_use_block_stripped_message_kept(self):
        """v1 布局孤儿 use：块级清除，同条消息的其他内容保留。"""
        use_msg = Msg(name="assistant", role="assistant", content=[
            {"type": "text", "text": "我来调用"},
            {"type": "tool_use", "id": "v1", "name": "read_file",
             "input": {}},
            {"type": "tool_use", "id": "v2", "name": "read_file",
             "input": {}},
        ])
        res_msg = Msg(name="system", role="user", content=[
            {"type": "tool_result", "id": "v2", "name": "read_file",
             "output": [{"type": "text", "text": "ok"}]},
        ])
        msgs = [Msg(name="user", role="user", content="q"), use_msg, res_msg]
        out = _sanitize_tool_messages(msgs)
        # 修复前：use_msg 整条被删（含文本"我来调用"）；现在只删 v1 块
        assert len(out) == 3
        assert _msg_ids(out, "tool_use") == {"v2"}
        assert _msg_ids(out, "tool_result") == {"v2"}
        assert any(
            "我来调用" in str(b.get("text", ""))
            for m in out
            for b in (m.content if isinstance(m.content, list) else [])
            if isinstance(b, dict)
        )

    def test_v1_paired_chain_untouched(self):
        """v1 分消息配对链原样通过。"""
        msgs = [
            Msg(name="user", role="user", content="q"),
            Msg(name="assistant", role="assistant", content=[
                {"type": "tool_use", "id": "p1", "name": "read_file",
                 "input": {}},
            ]),
            Msg(name="system", role="user", content=[
                {"type": "tool_result", "id": "p1", "name": "read_file",
                 "output": [{"type": "text", "text": "ok"}]},
            ]),
        ]
        out = _sanitize_tool_messages(msgs)
        assert len(out) == 3
        u, r = set(), set()
        for m in out:
            mu, mr = extract_tool_ids(m)
            u |= mu
            r |= mr
        assert u == r == {"p1"}