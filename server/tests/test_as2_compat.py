"""compat 层反证测试 —— 锁住 agentscope 1.x/2.x 双跑时的行为与数据兼容.

这些测试在**两个版本**下都必须绿:
  - 本地 .venv-test (agentscope 1.0.21)
  - as2-lab 容器    (agentscope 2.0.12)
"""
from __future__ import annotations

import asyncio
import json

import pytest
from coapis.compat import Msg

from coapis.compat import (
    TOOL_RESULT_TYPE,
    TOOL_USE_TYPE,
    V2,
    InMemoryMemory,
    MemoryMark,
    block_field,
    block_type,
    iter_blocks,
    msg_to_dict,
    tool_result_payload,
    tool_use_input,
)

# 本项目 v1 存量会话里真实的一条记忆(格式取自实测), compat 必须能原样读回
V1_LEGACY_STATE = {
    "_compressed_summary": "",
    "content": [
        [
            {
                "id": "ZbY5s98VdkKmZWGUdi9GF2",
                "name": "user",
                "role": "user",
                "content": [{"text": "你好"}],
                "metadata": {},
                "timestamp": "2026-12-01 14:30:55.663",
            },
            [],
        ],
        [
            {
                "id": "kJ3mNp7qRs5tUv8wXy1zAb",
                "name": "Friday",
                "role": "assistant",
                "content": [{"text": "你好！有什么可以帮你？"}],
                "metadata": {},
                "timestamp": "2026-12-01 14:30:56.102",
            },
            [],
        ],
    ],
}


def _run(coro):
    return asyncio.run(coro)


# ── 记忆: 存量数据兼容(数据红线) ────────────────────────────────────


def test_legacy_state_dict_loads_without_loss():
    """存量会话 JSON 必须能读回, 且 id/role/name/content 不丢。"""
    mem = InMemoryMemory()
    mem.load_state_dict(V1_LEGACY_STATE, strict=False)
    msgs = _run(mem.get_memory(prepend_summary=False))
    assert len(msgs) == 2
    assert msgs[0].id == "ZbY5s98VdkKmZWGUdi9GF2"
    assert msgs[0].role == "user"
    assert msgs[1].name == "Friday"
    assert "你好" in _text_of(msgs[0])


def _text_of(msg: Msg) -> str:
    blocks = iter_blocks(msg)
    parts = []
    for b in blocks:
        t = block_type(b)
        if t == "text":
            parts.append(str(block_field(b, "text", "")))
    return "".join(parts)



def test_state_dict_roundtrip_is_stable():
    """写出→读回 必须幂等, 否则重启会话会漂移。"""
    mem = InMemoryMemory()
    mem.load_state_dict(V1_LEGACY_STATE, strict=False)
    dumped = mem.state_dict()
    mem2 = InMemoryMemory()
    mem2.load_state_dict(dumped, strict=False)
    assert mem2.state_dict() == dumped
    assert dumped["_compressed_summary"] == ""
    assert len(dumped["content"]) == 2


def test_state_dict_content_is_pair_of_dict_and_marks():
    """v1 落盘契约: content 是 [msg_dict, marks] 二元组列表。"""
    mem = InMemoryMemory()
    _run(mem.add(Msg(name="u", role="user", content="x")))
    item = mem.state_dict()["content"][0]
    assert isinstance(item, list) and len(item) == 2
    assert isinstance(item[0], dict)
    assert isinstance(item[1], list)


def test_add_marks_and_delete_by_mark():
    mem = InMemoryMemory()
    msg = Msg(name="u", role="user", content="带标记")
    _run(mem.add(msg, marks=MemoryMark.HINT.value))
    assert _run(mem.size()) == 1
    got = _run(mem.get_memory(mark=MemoryMark.HINT.value, prepend_summary=False))
    assert len(got) == 1
    assert _run(mem.delete_by_mark(MemoryMark.HINT.value)) == 1
    assert _run(mem.size()) == 0


def test_add_dedupes_by_id_by_default():
    """v1 语义: 同 id 默认不重复入库(防历史回放重复)。"""
    mem = InMemoryMemory()
    msg = Msg(name="u", role="user", content="同一条")
    _run(mem.add(msg))
    _run(mem.add(msg))
    assert _run(mem.size()) == 1
    _run(mem.add(msg, allow_duplicates=True))
    assert _run(mem.size()) == 2


def test_prepend_summary_inserts_at_head():
    mem = InMemoryMemory()
    _run(mem.add(Msg(name="u", role="user", content="正文")))
    _run(mem.update_compressed_summary("更早的对话摘要"))
    got = _run(mem.get_memory(prepend_summary=True))
    assert len(got) == 2
    assert "摘要" in _text_of(got[0])


def test_malformed_entry_tolerated_when_not_strict():
    mem = InMemoryMemory()
    mem.load_state_dict(
        {"content": [{"role": "user", "name": "u", "content": "旧格式"}]},
        strict=False,
    )
    assert _run(mem.size()) == 1


# ── 块类型常量: 必须与运行版本一致 ──────────────────────────────────


def test_tool_block_type_matches_running_version():
    if V2:
        assert TOOL_USE_TYPE == "tool_call"
    else:
        assert TOOL_USE_TYPE == "tool_use"
    assert TOOL_RESULT_TYPE == "tool_result"


def test_tool_use_input_handles_both_dict_and_json_str():
    """v2 的 ToolCallBlock.input 是 JSON 字符串, v1 是 dict —— 两种都要能读。"""
    assert tool_use_input({"input": {"path": "/a"}}) == {"path": "/a"}
    assert tool_use_input({"input": '{"path": "/b"}'}) == {"path": "/b"}
    assert tool_use_input({"input": ""}) == {}
    assert tool_use_input({"input": "not json"}) == {}
    assert tool_use_input({}) == {}


def test_tool_result_payload_reads_both_field_names():
    v1_block = {"type": "tool_result", "content": "结果A"}
    v2_block = {"type": "tool_result", "output": "结果B"}
    p1 = tool_result_payload(v1_block)
    p2 = tool_result_payload(v2_block)
    assert {p1, p2} & {"结果A", "结果B"}


def test_msg_to_dict_never_raises():
    d = msg_to_dict(Msg(name="u", role="user", content="hi"))
    assert isinstance(d, dict)
    assert json.dumps(d, ensure_ascii=False)


def test_block_type_infers_when_type_key_missing():
    """v1 存量块 dict 不带 type 键, 必须按字段推断, 否则历史内容读不出。"""
    assert block_type({"text": "你好"}) == "text"
    assert block_type({"thinking": "想一想"}) == "thinking"
    assert block_type({"id": "1", "name": "read", "input": {}}) == TOOL_USE_TYPE
    assert block_type({"id": "1", "name": "read", "output": "x"}) == TOOL_RESULT_TYPE
    assert block_type({"type": "text", "text": "已标注"}) == "text"


def test_legacy_content_readable_via_iter_and_type():
    """端到端: 存量 [msg_dict, marks] 里的正文必须能取到。"""
    mem = InMemoryMemory()
    mem.load_state_dict(V1_LEGACY_STATE, strict=False)
    msgs = _run(mem.get_memory(prepend_summary=False))
    assert _text_of(msgs[0]) == "你好"
    assert "你好" in _text_of(msgs[1])


def test_iter_blocks_normalizes_str_content_to_text_block():
    """两版本一致: 裸字符串 content 都会被包成 1 个 text block。"""
    for msg in (
        Msg(name="u", role="user", content="纯文本"),
        Msg(name="u", role="user", content=[{"type": "text", "text": "纯文本"}]),
    ):
        blocks = iter_blocks(msg)
        assert len(blocks) == 1
        assert block_type(blocks[0]) == "text"
        assert block_field(blocks[0], "text") == "纯文本"


def test_state_dict_filters_hint_marked_messages():
    """HINT 临时消息不落盘（e77261a 兜底，2026-12-18 补测）。

    循环守卫提示等 HINT 消息设计上用完即删；若回合在"已 add、未 delete"
    之间被打断，state_dict 不得把它们序列化进会话文件（否则下次加载污染
    历史）。过滤只发生在序列化口：内存里 HINT 条目仍在。
    """
    mem = InMemoryMemory()
    _run(mem.add(Msg(name="u", role="user", content="真实用户消息")))
    _run(
        mem.add(
            Msg(name="sys", role="assistant", content="循环守卫临时提示"),
            marks=MemoryMark.HINT.value,
        ),
    )
    assert _run(mem.size()) == 2  # 内存里两条都在

    dumped = mem.state_dict()
    assert len(dumped["content"]) == 1, "HINT 条目不得落盘"
    blob = repr(dumped["content"])
    assert "真实用户消息" in blob
    assert "循环守卫临时提示" not in blob

    # 落盘→读回后依然只有真实消息（roundtrip 不复活 HINT）
    mem2 = InMemoryMemory()
    mem2.load_state_dict(dumped, strict=False)
    assert _run(mem2.size()) == 1
    assert "循环守卫临时提示" not in repr(mem2.state_dict()["content"])
