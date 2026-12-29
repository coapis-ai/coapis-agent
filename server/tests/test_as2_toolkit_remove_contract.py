"""契约：compat 自实现 Toolkit 的移除语义必须与 v1 原版一致。

背景（2026-12-02 dev 真会话实测，agentscope 2.0.12）：
v1 (1.0.21) 原版签名是 ``remove_tool_function(tool_name, allow_not_exist=True)``，
名字不存在时**静默** pop。v1 的 ReActAgent 在无结构化输出分支里会无条件调用它
收尾（compat/_v1_impl/v1_react_agent.py:440）。compat 自实现当初写成
"不存在就 raise ValueError"，2.x 上没有原生 Toolkit 兜底，于是每轮聊天在
reply 收尾处崩溃，前端只剩一个空气泡。

注意 1.x 下 ``CompatToolkit(_NativeToolkit, _BaseCompatToolkit)`` 的 MRO 让原生
方法胜出，所以这类语义错误只在 2.x 暴露 —— 测试必须直接锁自实现本体。
"""
import inspect
import pathlib

import pytest

from coapis.compat.toolkit import _BaseCompatToolkit

# v1 原版真值（实测 1.0.21）：默认容忍不存在
_V1_DEFAULT_TOLERANT = True


def _seed(tk, name, group="basic"):
    reg = type("R", (), {"group": group})()
    tk.tools[name] = reg
    tk.groups.setdefault(group, type("G", (), {"tools": {name}})())


def test_signature_tolerates_missing_by_default_like_v1():
    sig = inspect.signature(_BaseCompatToolkit.remove_tool_function)
    assert "allow_not_exist" in sig.parameters
    assert sig.parameters["allow_not_exist"].default is _V1_DEFAULT_TOLERANT


def test_remove_missing_name_is_silent_by_default():
    """ReActAgent 收尾的无条件调用，绝不能因为名字没注册就崩。"""
    tk = _BaseCompatToolkit()
    tk.remove_tool_function("generate_response")
    tk.remove_tool("generate_response")


def test_remove_missing_raises_only_when_explicitly_disallowed():
    tk = _BaseCompatToolkit()
    with pytest.raises(ValueError):
        tk.remove_tool_function("generate_response", allow_not_exist=False)
    with pytest.raises(ValueError):
        tk.remove_tool("generate_response", allow_not_exist=False)


def test_existing_name_still_removed_with_group_cleanup():
    tk = _BaseCompatToolkit()
    _seed(tk, "execute_shell_command")
    assert "execute_shell_command" in tk.tools
    tk.remove_tool_function("execute_shell_command")
    assert "execute_shell_command" not in tk.tools
    assert "execute_shell_command" not in tk.groups["basic"].tools


def test_v1_impl_never_demands_strict_removal():
    """v1_react_agent 的收尾是无条件调用；出现严格移除会重现空气泡。"""
    src = (
        pathlib.Path(__file__).resolve().parents[1]
        / "coapis" / "compat" / "_v1_impl" / "v1_react_agent.py"
    )
    assert src.read_text(encoding="utf-8").count("allow_not_exist=False") == 0
