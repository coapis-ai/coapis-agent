"""``compat.tool_use_input`` 的读侧契约测试（v1 dict / v2 JSON str 两把尺子）。

为什么单独一个文件：v1 的 ``ToolUseBlock["input"]`` 是 **dict**，
2.0.12 的 ``ToolCallBlock.input`` 是 **JSON 字符串**（实测
``input='{"command": "ls -la"}'``）。业务侧一旦自己 ``tool_call.get("input")``
就必须在每个点猜类型；权限守卫 ``agents/tool_guard_mixin.py`` 拿不到参数
更会直接 ``str.get`` 崩掉。这里锁的是"所有形态都解出同一个 dict"。

注意实现是既有的 ``coapis.compat.agentscope_v2.tool_use_input``（**不是**新造的）：
解析失败按既有契约返回 ``{}``，这里一并锁住，防止将来悄悄改语义。
"""
from __future__ import annotations

import pytest

from coapis.compat import tool_use_input


def test_from_existing_compat_module():
    """回归锁：用的是既有实现，别再另起一个同名函数覆盖它。"""
    import coapis.compat as c

    assert tool_use_input is c.tool_use_input
    assert tool_use_input.__module__ == "coapis.compat.agentscope_v2"


def test_v1_dict_input():
    assert tool_use_input({"type": "tool_use", "name": "sh",
                           "input": {"command": "ls"}}) == {"command": "ls"}


def test_v2_json_string_input():
    """2.0.12 实测形状：input 是 JSON 字符串。"""
    block = {"type": "tool_call", "id": "call_7",
             "name": "execute_shell_command", "input": '{"command": "ls -la"}'}
    assert tool_use_input(block) == {"command": "ls -la"}


def test_pydantic_like_object_with_str_input():
    class Blk:
        input = '{"pattern": "x"}'

    assert tool_use_input(Blk()) == {"pattern": "x"}


def test_object_with_dict_input():
    class Obj:
        input = {"c": 3}

    assert tool_use_input(Obj()) == {"c": 3}


def test_arguments_key_is_not_read():
    """既有契约：只认 ``input``，不读 ``arguments``。

    记下来而不是"顺手扩"，是因为 v2 的字段名就是 ``input``，
    真出现只有 ``arguments`` 的来源时应该显式改契约并让这条测试变红，
    而不是让它静默兼容。
    """
    assert tool_use_input({"arguments": '{"a": 1}'}) == {}


def test_missing_input_is_empty():
    assert tool_use_input({"type": "tool_use", "name": "noop"}) == {}
    assert tool_use_input(object()) == {}


def test_blank_and_non_json_return_empty():
    """既有契约：空串与非 JSON 文本都返回 {}（不抛异常）。"""
    assert tool_use_input({"input": "   "}) == {}
    assert tool_use_input({"input": "not json at all"}) == {}


def test_json_that_is_not_an_object_returns_empty():
    assert tool_use_input({"input": '"just a string"'}) == {}
    assert tool_use_input({"input": "[1,2]"}) == {}


@pytest.mark.parametrize("shape", [
    {"input": {"command": "ls"}},                   # v1 dict
    {"input": '{"command": "ls"}'},                 # v2 JSON str
])
def test_all_shapes_agree(shape):
    """同一个工具调用，两种形态必须解出同一个 dict。"""
    assert tool_use_input(shape) == {"command": "ls"}
