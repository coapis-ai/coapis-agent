# -*- coding: utf-8 -*-
"""B5b W2.0 原生 toolkit builder 测试：_create_native_toolkit.

验证范围（W2.0 = native-first 迁移核心，builder  standalone）：
  1. 返回**真·原生** Toolkit（绕过 CompatToolkit 全局补丁），非 compat 版
  2. 原生 Task 工具（Create/Get/List/Update）注册进 basic 组
  3. **state 注入真跑通**：TaskCreate 经 call_tool(tool_call, state) 写入
     state.tasks_context.tasks（计划系统地基）
  4. registry 工具被 FunctionTool 正确包装注册；disabled 工具被跳过

W2.0 接线后覆盖：builder 本身 + _assemble_business 切换原生 toolkit +
技能目录收集/原生 loader 渲染/旧 plan 工具跳过/compat 技能索引恒空。
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from agentscope.message import ToolCallBlock
from agentscope.state import AgentState

from coapis.agents.native_agent import CoApisAgentNative


def _make_agent(groups_enabled: bool = True) -> CoApisAgentNative:
    """构造最小 native agent 实例并设置 builder 所需业务属性。"""
    agent = CoApisAgentNative()
    agent._language = "zh"
    agent._agent_config = SimpleNamespace(
        id="test-agent",
        language="zh",
        running=SimpleNamespace(tool_groups_enabled=groups_enabled),
    )
    return agent


def _registered_names(toolkit) -> list[str]:
    """同步取出 toolkit 已注册工具名（get_tool_schemas 是 async）。"""
    async def _run():
        schemas = await toolkit.get_tool_schemas()
        return sorted(s["function"]["name"] for s in schemas)
    return asyncio.run(_run())


# ── 1. 返回真·原生 Toolkit（非 CompatToolkit）──────────────────────────

def test_builder_返回原生toolkit而非compat():
    import coapis  # 触发 install_toolkit_compat 全局补丁
    import agentscope.tool as tool_module

    toolkit = _make_agent()._create_native_toolkit()

    # 补丁后模块级 Toolkit 是 CompatToolkit，但 builder 必须绕过它
    from coapis.compat.toolkit import CompatToolkit

    assert type(toolkit).__name__ == "Toolkit"
    assert not isinstance(toolkit, CompatToolkit)
    # 原生 Toolkit 没有 compat 的 register_tool_function API
    assert not hasattr(toolkit, "register_tool_function")
    # call_tool 是原生带 state 注入的版本
    assert "call_tool" in dir(toolkit)


def test_builder_补丁开启时仍拿到原生类():
    import coapis  # noqa: F401
    import agentscope.tool as tool_module
    from agentscope.tool._toolkit import Toolkit as NativeToolkit
    from coapis.compat.toolkit import CompatToolkit

    # 前提确认：补丁生效（模块级被换成 CompatToolkit）
    assert tool_module.Toolkit is CompatToolkit
    # builder 返回的实例类型是真原生类
    tk = _make_agent()._create_native_toolkit()
    assert type(tk) is NativeToolkit


# ── 2. 原生 Task 工具注册 ──────────────────────────────────────────────

def test_builder_注册四个原生task工具():
    toolkit = _make_agent()._create_native_toolkit()
    names = _registered_names(toolkit)
    for t in ("TaskCreate", "TaskGet", "TaskList", "TaskUpdate"):
        assert t in names, f"缺少原生 Task 工具 {t}"


# ── 3. state 注入真跑通（计划系统地基）────────────────────────────────

def test_builder_taskcreate_经state注入真实写入任务():
    toolkit = _make_agent()._create_native_toolkit()
    state = AgentState(session_id="w20-test")

    tool_call = ToolCallBlock(
        type="tool_call",
        id="call_w20_1",
        name="TaskCreate",
        input=json.dumps({"subject": "单测任务", "description": "验证 state 注入"}),
    )

    async def _run():
        chunks = []
        async for ch in toolkit.call_tool(tool_call, state):
            chunks.append(ch)
        return chunks

    chunks = asyncio.run(_run())
    assert len(chunks) >= 1
    # 任务真实写入 state（state 注入生效的铁证）
    tasks = state.tasks_context.tasks
    assert len(tasks) == 1
    assert getattr(tasks[0], "subject", None) == "单测任务"


# ── 4. registry 工具包装 + disabled 跳过 ───────────────────────────────

def test_builder_包装registry工具_跳过disabled(monkeypatch):
    def _hello(query: str) -> dict:
        """Say hello.

        Args:
            query: input
        """
        return {"hello": query}

    def _bye() -> dict:
        """Say bye."""
        return {"bye": True}

    fake_registry = {
        "w20_hello": SimpleNamespace(func=_hello),
        "w20_bye": SimpleNamespace(func=_bye),
    }
    # patch registry：builder 内 `from .tools.registry import get_registered_tools`
    # 每次调用重新导入，patch 模块属性即可生效
    monkeypatch.setattr(
        "coapis.agents.tools.registry.get_registered_tools",
        lambda: fake_registry,
    )
    # patch 全局配置：w20_bye 被禁用
    fake_cfg = SimpleNamespace(
        tools=SimpleNamespace(
            builtin_tools={
                "w20_hello": SimpleNamespace(enabled=True, async_execution=False),
                "w20_bye": SimpleNamespace(enabled=False, async_execution=False),
            },
        ),
    )
    monkeypatch.setattr("coapis.config.load_config", lambda: fake_cfg)

    toolkit = _make_agent()._create_native_toolkit()
    names = _registered_names(toolkit)

    assert "w20_hello" in names      # enabled → 注册
    assert "w20_bye" not in names    # disabled → 跳过
    assert "TaskCreate" in names     # Task 工具仍在


def test_builder_groups关闭时全部进basic(monkeypatch):
    def _tool_a(x: str) -> dict:
        """Tool A.

        Args:
            x: input
        """
        return {"a": x}

    monkeypatch.setattr(
        "coapis.agents.tools.registry.get_registered_tools",
        lambda: {"w20_a": SimpleNamespace(func=_tool_a)},
    )
    monkeypatch.setattr(
        "coapis.config.load_config",
        lambda: SimpleNamespace(tools=SimpleNamespace(builtin_tools={})),
    )

    toolkit = _make_agent(groups_enabled=False)._create_native_toolkit()
    # groups 关闭 → 无附加组，只有内置 basic
    assert [g.name for g in toolkit.tool_groups] == ["basic"]
    assert "w20_a" in _registered_names(toolkit)


# ── 5. W2.0 接线：技能目录收集 + builder 技能注册 + 装配切换 ───────────

def _fake_skill(tmp_path, name="demo-skill", description="A demo skill"):
    """在 tmp_path/skills/<name>/ 下造一个合法 SKILL.md，返回其目录。"""
    d = tmp_path / "skills" / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n# body\n",
        encoding="utf-8",
    )
    return d


def _patch_skill_managers(monkeypatch, tmp_path, effective=("demo-skill",)):
    """把 skills_manager 四个解析函数隔离到 tmp_path（闭包、不碰真实工作区）。"""
    skills_dir = tmp_path / "skills"
    pool_dir = tmp_path / "pool"
    pool_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(
        "coapis.agents.skills_manager.ensure_skills_initialized",
        lambda ws: None,
    )
    monkeypatch.setattr(
        "coapis.agents.skills_manager.resolve_effective_skills",
        lambda ws, ch: list(effective),
    )
    monkeypatch.setattr(
        "coapis.agents.skills_manager.get_workspace_skills_dir",
        lambda ws: skills_dir,
    )
    monkeypatch.setattr(
        "coapis.agents.skills_manager.get_skill_pool_dir",
        lambda: pool_dir,
    )
    return skills_dir, pool_dir


def test_collect_skill_dirs_无workspace返回空():
    # 最小路径 agent 无 _workspace_dir → 空表（保证 builder 单测闭包）
    agent = CoApisAgentNative()
    assert agent._collect_native_skill_dirs() == []


def test_collect_skill_dirs_工作区收集与pool兜底(monkeypatch, tmp_path):
    _fake_skill(tmp_path)  # workspace 技能：demo-skill
    skills_dir, pool_dir = _patch_skill_managers(
        monkeypatch, tmp_path, effective=("demo-skill", "pool-only"),
    )
    # pool 兜底技能：只在 pool 目录存在
    pool_skill = pool_dir / "pool-only"
    pool_skill.mkdir()
    (pool_skill / "SKILL.md").write_text(
        "---\nname: pool-only\ndescription: from pool\n---\n",
        encoding="utf-8",
    )
    agent = CoApisAgentNative()
    agent._workspace_dir = str(tmp_path)
    dirs = agent._collect_native_skill_dirs()
    assert len(dirs) == 2
    assert any(d.endswith("demo-skill") for d in dirs)
    assert any("pool-only" in d for d in dirs)


def test_builder_技能进原生loader并渲染instructions(monkeypatch, tmp_path):
    _fake_skill(tmp_path, name="w20-demo", description="W2.0 demo skill")
    _patch_skill_managers(monkeypatch, tmp_path, effective=("w20-demo",))
    agent = CoApisAgentNative()
    agent._workspace_dir = str(tmp_path)

    toolkit = agent._create_native_toolkit()
    instructions = asyncio.run(toolkit.get_skill_instructions())

    # 原生技能指令真实渲染出技能名（LocalSkillLoader 解析 SKILL.md 成功）
    assert instructions and "w20-demo" in instructions


def test_build_skill_index_native侧恒空():
    # 原生基类 _get_system_prompt() 自动注入技能指令，mixin 索引恒空避免双注入
    agent = CoApisAgentNative()
    assert agent._build_skill_index() == ""


def test_assemble_business_接线原生toolkit并跳过旧plan工具(monkeypatch, tmp_path):
    # 隔离重依赖：系统提示构建 / 模型构建 / 技能收集
    monkeypatch.setattr(
        CoApisAgentNative, "_build_sys_prompt", lambda self: "sys-prompt",
    )
    monkeypatch.setattr(
        CoApisAgentNative, "_create_business_model",
        lambda self, cfg: (None, None),
    )
    monkeypatch.setattr(
        CoApisAgentNative, "_collect_native_skill_dirs", lambda self: [],
    )
    plan_calls: list = []

    class FakePlanNotebook:
        def list_tools(self):
            plan_calls.append(1)
            return []

    agent = CoApisAgentNative()
    cfg = SimpleNamespace(
        id="w20-asm",
        language="zh",
        running=SimpleNamespace(max_iters=7, tool_groups_enabled=True),
    )
    model, formatter, toolkit, sys_prompt, max_iters = agent._assemble_business(
        agent_config=cfg,
        request_context=None,
        workspace_dir=str(tmp_path),
        plan_notebook=FakePlanNotebook(),
        memory_manager=None,
        context_manager=None,
        namesake_strategy="skip",
        env_context=None,
        mcp_clients=None,
        task_tracker=None,
    )

    from coapis.compat.toolkit import CompatToolkit

    # 装配产物是真·原生 toolkit
    assert type(toolkit).__name__ == "Toolkit"
    assert not isinstance(toolkit, CompatToolkit)
    assert sys_prompt == "sys-prompt"
    assert max_iters == 7
    # 旧 plan 工具未注册（list_tools 未被触碰）
    assert plan_calls == []
    # compat 双层技能状态防御性初始化为空
    assert agent._core_skills == {}
    assert agent._on_demand_skills == {}