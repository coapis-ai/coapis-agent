"""Contract: loop-guard nudge messages never surface in chat history.

2026-12-18 user report: the [系统提示] stagnation / force-exit nudges are
never streamed into the live conversation, yet they persist into session
memory, so a page refresh rendered them inside the chat.  The user's rule:
if it is not shown live, it must not show after refresh either.

``agentscope_msg_to_message`` is the single frontend-facing choke point
for hot history (``GET /chats/{id}``); the cold-archive read path applies
the same predicate on stored row payloads.
"""
import json

from coapis.app.runner.utils import (
    agentscope_msg_to_message,
    is_guard_hint_content,
)
from coapis.compat import Msg

HINT = (
    "[系统提示] 检测到重复推理模式，必须停止探索，"
    "基于当前已知信息直接给出最终回答。"
)
NORMAL = "你好，帮我看下采购需求这个文件"


def _serialized(msgs):
    return json.dumps(
        agentscope_msg_to_message(msgs, include_tool_results=True),
        ensure_ascii=False,
        default=str,
    )


def test_hot_history_drops_guard_hint_str_content():
    msgs = [
        Msg(name="user", role="user", content=NORMAL),
        Msg(name="assistant", role="assistant", content="好的"),
        Msg(name="user", role="user", content=HINT),
    ]
    blob = _serialized(msgs)
    assert "检测到重复推理模式" not in blob
    assert NORMAL in blob


def test_hot_history_drops_guard_hint_block_list():
    msgs = [
        Msg(name="user", role="user", content=NORMAL),
        Msg(
            name="user",
            role="user",
            content=[{"type": "text", "text": HINT}],
        ),
    ]
    blob = _serialized(msgs)
    assert "检测到重复推理模式" not in blob
    assert NORMAL in blob


def test_predicate_covers_str_and_blocks_and_negatives():
    assert is_guard_hint_content(HINT)
    assert is_guard_hint_content([{"type": "text", "text": HINT + "续"}])
    assert not is_guard_hint_content(NORMAL)
    assert not is_guard_hint_content([{"type": "text", "text": NORMAL}])
    assert not is_guard_hint_content(None)
    assert not is_guard_hint_content([])