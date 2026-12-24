# -*- coding: utf-8 -*-
"""hint 块历史序列化过滤回归（2026-12-23 system-reminder 泄漏修复·历史侧）。

原生 HintBlockEvent 会以 ``{"type": "hint", "hint": ...}`` 形态随 assistant
消息落盘进会话文件（模型需要它）。旧版 ``agentscope_msg_to_message`` 的未知
块兜底分支把整个 dict ``str(block)`` 渲染进对话接口，页面刷新后
``<system-reminder>`` 再次出现。修复：序列化时显式跳过 hint 块。

实时流侧同源修复见 ``test_b5b_w2_3_native_stream_pump.py`` 的
``test_hint事件不入队_仅模型可见``。
"""
import json

from coapis.app.runner.utils import agentscope_msg_to_message
from coapis.compat import Msg

HINT_BLOCK = {
    "type": "hint",
    "hint": "<system-reminder>当前时间：2026-12-23，context 54483 tokens</system-reminder>",
}
NORMAL = "好的，我来帮你看这份采购需求"


def _serialized(msgs):
    return json.dumps(
        agentscope_msg_to_message(msgs, include_tool_results=True),
        ensure_ascii=False,
        default=str,
    )


def test_hint_block_only_message_renders_nothing():
    """assistant 消息只含 hint 块时，不得渲染出任何可见内容。"""
    msgs = [
        Msg(name="user", role="user", content=NORMAL),
        Msg(name="assistant", role="assistant", content=[dict(HINT_BLOCK)]),
    ]
    blob = _serialized(msgs)
    assert "system-reminder" not in blob
    assert "当前时间" not in blob
    assert NORMAL in blob


def test_hint_block_mixed_with_text_only_text_survives():
    """text + hint 混排：text 保留，hint 丢弃，dict 形态不得整体漏出。"""
    msgs = [
        Msg(
            name="assistant",
            role="assistant",
            content=[dict(HINT_BLOCK), {"type": "text", "text": NORMAL}],
        ),
    ]
    blob = _serialized(msgs)
    assert NORMAL in blob
    assert "system-reminder" not in blob
    assert "'type': 'hint'" not in blob
    assert '"type": "hint"' not in blob


def test_stringified_hint_text_block_dropped():
    """历史遗留泄漏：旧泵缺陷把 hint dict 字符串化后当普通 text 块落盘。"""
    stringified = json.dumps(
        {"type": "hint", "hint": HINT_BLOCK["hint"]}, ensure_ascii=False
    )
    msgs = [
        Msg(
            name="assistant",
            role="assistant",
            content=[
                {"type": "text", "text": stringified},
                {"type": "text", "text": NORMAL},
            ],
        ),
    ]
    blob = _serialized(msgs)
    assert "system-reminder" not in blob
    assert NORMAL in blob


def test_raw_reminder_text_block_dropped():
    """直存 <system-reminder> 原文的 text 块同样不得渲染。"""
    msgs = [
        Msg(
            name="assistant",
            role="assistant",
            content=[
                {"type": "text", "text": HINT_BLOCK["hint"]},
                {"type": "text", "text": NORMAL},
            ],
        ),
    ]
    blob = _serialized(msgs)
    assert "system-reminder" not in blob
    assert NORMAL in blob


def test_normal_text_containing_words_unaffected():
    """普通文本不误伤：不含 reminder 标记的内容照常渲染。"""
    msgs = [
        Msg(
            name="assistant",
            role="assistant",
            content=[{"type": "text", "text": "系统提示词与普通回复"}],
        ),
    ]
    blob = _serialized(msgs)
    assert "系统提示词与普通回复" in blob


def test_hint_list_form_payload_also_dropped():
    """hint 键为块列表形态（原生 list hint）同样不得渲染。"""
    msgs = [
        Msg(
            name="assistant",
            role="assistant",
            content=[
                {
                    "type": "hint",
                    "hint": [{"type": "text", "text": "内部提示内容"}],
                },
                {"type": "text", "text": NORMAL},
            ],
        ),
    ]
    blob = _serialized(msgs)
    assert "内部提示内容" not in blob
    assert NORMAL in blob