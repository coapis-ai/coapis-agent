# -*- coding: utf-8 -*-
"""工具组未激活自愈（2026-12-24 小蜜蜂拍板方案 B）+ 原生轨预激活修复测试.

验证范围：
  1. ``_install_group_autoactivation``：未激活组工具经
     ``check_tool_available`` 抛 ``ToolGroupInactiveError`` → 自动就地
     append 激活所属组 → 重试一次成功；已激活组直通不重复追加；不存在
     工具的 ``ToolNotFoundError`` 原样上抛、不污染激活状态。
  2. builder 产物必须带自愈包装（实例属性遮蔽类方法）。
  3. 原生轨 ``apply_query_preactivation``：native Toolkit 无
     ``update_tool_groups`` 时改写 ``state.tool_context.activated_groups``
     （旧实现必吃 AttributeError 被吞，预激活形同虚设——2026-12-24 实测）；
     compat 轨（有 ``update_tool_groups``）仍走旧路径。
  4. web 组新关键词（热点/资讯/热搜/舆情/头条）覆盖用户原话查询。

装置与 test_b5b_w2_0_native_toolkit.py 同款：最小 native agent + 真 builder。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from agentscope.exception import ToolNotFoundError

from coapis.agents.native_agent import CoApisAgentNative
from coapis.agents.native_runner_compat import NativeRunnerCompatMixin
from coapis.agents.tools.groups import active_groups_for_query


def _make_agent(groups_enabled: bool = True) -> CoApisAgentNative:
    """最小 native agent 实例（同 W2.0 测试装置）。"""
    agent = CoApisAgentNative()
    agent._language = "zh"
    agent._agent_config = SimpleNamespace(
        id="test-agent",
        language="zh",
        running=SimpleNamespace(tool_groups_enabled=groups_enabled),
    )
    return agent


def _build_toolkit():
    return _make_agent()._create_native_toolkit()


# ── 1. check_tool_available 自愈 ───────────────────────────────────────

def test_未激活组工具_自动激活并重试成功():
    tk = _build_toolkit()
    activated: list = []
    tool = asyncio.run(tk.check_tool_available("web_search", activated))
    assert tool is not None
    # 就地 append：调用方传入的同一列表被永久激活（state 载体同机制）
    assert "web" in activated


def test_已激活组_直通且不重复追加():
    tk = _build_toolkit()
    activated = ["web"]
    tool = asyncio.run(tk.check_tool_available("web_search", activated))
    assert tool is not None
    assert activated == ["web"]


def test_不存在工具_ToolNotFound原样上抛():
    tk = _build_toolkit()
    activated: list = []
    with pytest.raises(ToolNotFoundError):
        asyncio.run(tk.check_tool_available("no_such_tool_xyz", activated))
    # 失败路径不得污染激活状态
    assert activated == []


def test_builder产物带自愈包装():
    tk = _build_toolkit()
    # 实例属性遮蔽类方法：包装函数的名字暴露这一点
    assert getattr(tk.check_tool_available, "__name__", "") == (
        "_check_with_autoactivate"
    )


# ── 2. 预激活：native 轨状态载体修复 ───────────────────────────────────

def test_预激活_native轨_写入state激活载体():
    tk = _build_toolkit()  # 原生 Toolkit：无 update_tool_groups
    assert not hasattr(tk, "update_tool_groups")
    fake = SimpleNamespace(
        toolkit=tk,
        state=SimpleNamespace(tool_context=SimpleNamespace(activated_groups=[])),
        _mcp_group_keywords={},
    )
    groups = NativeRunnerCompatMixin.apply_query_preactivation(
        fake, "今天有哪些热点",
    )
    assert "web" in groups
    assert "web" in fake.state.tool_context.activated_groups


def test_预激活_compat轨_仍走update_tool_groups():
    calls: list = []
    tk = SimpleNamespace(
        update_tool_groups=lambda g, active: calls.append((list(g), active)),
    )
    fake = SimpleNamespace(toolkit=tk, state=None, _mcp_group_keywords={})
    groups = NativeRunnerCompatMixin.apply_query_preactivation(
        fake, "帮我搜索一些资料",
    )
    assert "web" in groups
    assert calls and "web" in calls[0][0] and calls[0][1] is True


def test_预激活_无命中返回空且不动状态():
    tk = _build_toolkit()
    agg: list = []
    fake = SimpleNamespace(
        toolkit=tk,
        state=SimpleNamespace(tool_context=SimpleNamespace(activated_groups=agg)),
        _mcp_group_keywords={},
    )
    assert NativeRunnerCompatMixin.apply_query_preactivation(
        fake, "今天天气怎么样",
    ) == []
    assert agg == []


# ── 3. web 组关键词覆盖 ────────────────────────────────────────────────

def test_热点类查询命中web组():
    for q in ("今天有哪些热点", "最新科技资讯", "微博热搜榜", "今日舆情简报"):
        assert "web" in active_groups_for_query(q), q
