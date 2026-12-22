# -*- coding: utf-8 -*-
"""B5b W1.8 双轨开关测试：COAPIS_AGENT_NATIVE 决定 CoApisAgent 走哪条轨道.

背景：原生轨道（``CoApisAgentNative``）的 W1.7 reply 级接线在 agentscope 2.0.12
下命中蓝图停手判据、尚未补齐，B5c 上下文组装也未随迁。因此双轨并行期内
**默认必须留在已验证的 v1 形状轨道**，只有显式打开开关才切原生。

本测试锁三件事：
  1. 默认关闭（安全默认，防止误把生产切到未验收轨道）。
  2. 开关能真正切换 ``coapis.agents.CoApisAgent`` 的解析目标。
  3. 开关**不牵动** compat 的其它符号（``ReActAgent`` / ``CompressionConfig``
     仍按各自的版本判据加载）——容器实测 IS_V1_AGENT=False，与本开关无关。
"""
from __future__ import annotations

import importlib

import pytest


def _reload_compat():
    import coapis.compat.agent as compat_agent

    return importlib.reload(compat_agent)


def test_native_track_disabled_by_default(monkeypatch):
    """默认关：不设 COAPIS_AGENT_NATIVE 时 IS_NATIVE_AGENT 必须为 False."""
    monkeypatch.delenv("COAPIS_AGENT_NATIVE", raising=False)

    compat_agent = _reload_compat()

    assert compat_agent.IS_NATIVE_AGENT is False


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", " 1 "])
def test_native_track_enabled_by_explicit_switch(monkeypatch, value):
    """显式打开的多种写法都能启用原生轨道."""
    monkeypatch.setenv("COAPIS_AGENT_NATIVE", value)

    compat_agent = _reload_compat()

    assert compat_agent.IS_NATIVE_AGENT is True


@pytest.mark.parametrize("value", ["0", "false", "no", "off", "", "maybe"])
def test_native_track_stays_off_for_falsy_values(monkeypatch, value):
    """非真值写法一律保持关闭（含空串与无法识别的取值）."""
    monkeypatch.setenv("COAPIS_AGENT_NATIVE", value)

    compat_agent = _reload_compat()

    assert compat_agent.IS_NATIVE_AGENT is False


def test_is_native_agent_exported(monkeypatch):
    """IS_NATIVE_AGENT 必须在 __all__ 里（供 loader 与外部显式引用）."""
    monkeypatch.delenv("COAPIS_AGENT_NATIVE", raising=False)

    compat_agent = _reload_compat()

    assert "IS_NATIVE_AGENT" in compat_agent.__all__
    assert hasattr(compat_agent, "IS_NATIVE_AGENT")


def test_switch_does_not_disturb_version_based_symbols(monkeypatch):
    """开关只管原生轨道，不得改动 v1/v2 符号的判据结果.

    这是防串扰闸：compat 里 ReActAgent / CompressionConfig 的选择依据是
    agentscope 版本（实测容器 IS_V1_AGENT=False），与本开关正交。
    """
    monkeypatch.delenv("COAPIS_AGENT_NATIVE", raising=False)
    off = _reload_compat()
    off_symbols = (off.IS_V1_AGENT, off.IS_V1_REACT_AGENT, off.ReActAgent)

    monkeypatch.setenv("COAPIS_AGENT_NATIVE", "1")
    on = _reload_compat()

    assert on.IS_NATIVE_AGENT is True
    assert (
        on.IS_V1_AGENT,
        on.IS_V1_REACT_AGENT,
        on.ReActAgent,
    ) == off_symbols

    monkeypatch.delenv("COAPIS_AGENT_NATIVE", raising=False)
    _reload_compat()


def test_loader_resolves_coapis_agent_per_switch(monkeypatch):
    """loader 真切换：开→CoApisAgentNative，关→react_agent.CoApisAgent."""
    import coapis.agents as agents_pkg

    monkeypatch.delenv("COAPIS_AGENT_NATIVE", raising=False)
    importlib.reload(agents_pkg)
    assert agents_pkg.CoApisAgent.__name__ == "CoApisAgent"

    from coapis.agents.native_agent import CoApisAgentNative
    from coapis.agents.react_agent import CoApisAgent as V1ShapeAgent

    monkeypatch.setattr(agents_pkg, "IS_NATIVE_AGENT", True, raising=False)

    # loader 内部读的是 compat 的模块属性，故直接改 compat 更贴近真实路径
    import coapis.compat.agent as compat_agent

    monkeypatch.setattr(compat_agent, "IS_NATIVE_AGENT", True)
    importlib.reload(agents_pkg)
    assert agents_pkg.CoApisAgent is CoApisAgentNative
    assert agents_pkg.CoApisAgent is not V1ShapeAgent

    monkeypatch.setattr(compat_agent, "IS_NATIVE_AGENT", False)
    importlib.reload(agents_pkg)
    assert agents_pkg.CoApisAgent is V1ShapeAgent