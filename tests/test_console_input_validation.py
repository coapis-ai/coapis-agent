# -*- coding: utf-8 -*-
"""聊天请求体 ``input`` / ``session`` 字段的归一与校验。

回归背景（2026-11-29）：``/api/console/chat`` 的请求体是无 schema 的自由字典。
客户端误传 ``{"input": "你好"}`` 时，端点会对 ``input[-1]``（单个字符）调
``.get("session")``，抛 ``AttributeError: 'str' object has no attribute 'get'``，
对外表现为 HTTP 500，日志里只留一行无从定位的堆栈。现在收敛为 HTTP 400，
且合法形状行为不变。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "server") not in sys.path:
    sys.path.insert(0, str(ROOT / "server"))

from coapis.app.utils import (  # noqa: E402
    INPUT_MSGS_ERROR,
    extract_input_msgs,
    session_from_last_msg,
)


def _msg(text: str = "hi", **extra) -> dict:
    return {"role": "user", "content": [{"type": "text", "text": text}], **extra}


class TestExtractInputMsgs:
    """合法形状原样通过；非法形状抛 ValueError（绝不能是 AttributeError）。"""

    def test_normal_list_passes_through(self):
        msgs = [_msg("a"), _msg("b")]
        assert extract_input_msgs({"input": msgs}) == msgs

    def test_missing_input_is_empty(self):
        assert extract_input_msgs({}) == []

    @pytest.mark.parametrize("blank", [None, "", []])
    def test_blank_input_is_empty(self, blank):
        # 「没传」与「传了空」都视为空，由调用方回退到 message / text 字段
        assert extract_input_msgs({"input": blank}) == []

    def test_single_object_is_wrapped(self):
        assert extract_input_msgs({"input": _msg()}) == [_msg()]

    def test_string_input_raises_value_error_not_attribute_error(self):
        # 本缺陷的核心：旧实现从这里取出单个字符再 .get() → AttributeError → 500
        with pytest.raises(ValueError) as exc:
            extract_input_msgs({"input": "你好"})
        assert INPUT_MSGS_ERROR in str(exc.value)

    def test_non_list_scalar_raises(self):
        with pytest.raises(ValueError):
            extract_input_msgs({"input": 42})

    def test_list_with_non_dict_element_raises(self):
        with pytest.raises(ValueError) as exc:
            extract_input_msgs({"input": [_msg(), "坏元素"]})
        assert "#1" in str(exc.value)

    def test_error_message_is_actionable(self):
        with pytest.raises(ValueError) as exc:
            extract_input_msgs({"input": "x" * 200})
        assert "must be a list of message objects" in str(exc.value)
        assert "x" * 200 not in str(exc.value)  # 不得把整段原文回显进报错


class TestSessionFromLastMsg:
    """``input[-1]['session']`` 同样是客户端给的，形状不可信。"""

    def test_normal_session(self):
        msgs = [_msg(session={"agent_id": "user:admin"})]
        assert session_from_last_msg(msgs).get("agent_id") == "user:admin"

    def test_empty_list(self):
        assert session_from_last_msg([]) == {}

    def test_session_none(self):
        assert session_from_last_msg([_msg(session=None)]) == {}

    def test_session_missing(self):
        assert session_from_last_msg([_msg()]) == {}

    @pytest.mark.parametrize("junk", ["随便", 123, ["a"], True])
    def test_session_non_dict_never_crashes(self, junk):
        # 守卫必须挡住非 dict，否则调用方 .get() 又是指针解引用
        assert session_from_last_msg([_msg(session=junk)]) == {}
