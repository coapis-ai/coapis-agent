# -*- coding: utf-8 -*-
"""B5b W1.2 业务装配测试：CoApisAgentNative 接 CoApisBusinessMixin.

验证 `_assemble_business` 的编排顺序与产物（2.x 契约：先建 toolkit/prompt/model
再传 super，区别于 v1 的占位后覆写）：
  1. 业务路径（传 agent_config）：W2.0 接线（原生 toolkit builder；compat 的
     _create_toolkit/_register_skills/_register_plan_tools 均不再被调）、
     业务属性被设、toolkit/prompt/model/max_iters 正确传给 super（2.x 构造期捕获）。
  2. 最小路径（不传 agent_config）：不触发 _assemble_business（骨架测试覆盖其行为）。
  3. 场景绑定：request_context 带 binding_key 时走 create_model_and_formatter_from_ref。

注：重活（真实 toolkit/技能/prompt/模型构建）的端到端验证属容器实测层
（W1.2 验收闸 = 一轮真工具调用）；本测试用 mock 锁住**编排顺序与接线正确性**，
是 W1.2 的单元层回归，防止后续改动把装配顺序/分支改坏。
"""
from __future__ import annotations

from unittest import mock

import pytest
from agentscope.tool import Toolkit

from coapis.agents import native_agent as na_module
from coapis.agents.agent_business import CoApisBusinessMixin
from coapis.agents.native_agent import CoApisAgentNative


class _FakeRunning:
    max_iters = 9


class _FakeAgentConfig:
    id = "agent-test"
    language = "zh"
    running = _FakeRunning()


class _FakeModel:
    def __init__(self):
        self.model = "fake/model"


class _FakeFormatter:
    async def format(self, messages, **kwargs):  # pragma: no cover
        return messages


@pytest.fixture
def assembly_mocks(monkeypatch):
    """mock 全部重活装配方法 + 模型工厂，返回可辨识产物与调用记录."""
    fake_toolkit = Toolkit()
    calls = []

    monkeypatch.setattr(
        CoApisBusinessMixin, "_create_toolkit",
        lambda self, namesake_strategy="skip": (
            calls.append(("create_toolkit", namesake_strategy)) or fake_toolkit
        ),
    )
    # W2.0：native 侧改用原生 toolkit builder（mock 之；旧 _create_toolkit mock
    # 保留用于断言 compat 路径不再被触碰）
    monkeypatch.setattr(
        CoApisAgentNative, "_create_native_toolkit",
        lambda self, namesake_strategy="skip": (
            calls.append(("create_native_toolkit", namesake_strategy))
            or fake_toolkit
        ),
    )
    monkeypatch.setattr(
        CoApisBusinessMixin, "_register_skills",
        lambda self, tk: calls.append(("register_skills", tk is fake_toolkit)),
    )
    monkeypatch.setattr(
        CoApisBusinessMixin, "_build_sys_prompt",
        lambda self: "MOCK-SYS-PROMPT",
    )
    monkeypatch.setattr(
        CoApisBusinessMixin, "_register_plan_tools",
        lambda self, tools: calls.append(("register_plan_tools", list(tools))),
    )

    fake_from_ref = mock.Mock(
        return_value=(_FakeModel(), _FakeFormatter()),
        name="create_model_and_formatter_from_ref",
    )
    fake_default = mock.Mock(
        return_value=(_FakeModel(), _FakeFormatter()),
        name="create_model_and_formatter",
    )
    monkeypatch.setattr(
        na_module, "create_model_and_formatter_from_ref", fake_from_ref)
    monkeypatch.setattr(
        na_module, "create_model_and_formatter", fake_default)

    return {
        "toolkit": fake_toolkit,
        "calls": calls,
        "from_ref": fake_from_ref,
        "default": fake_default,
    }


# ── 1. 业务路径：装配顺序与产物 ───────────────────────────────────────

def test_业务路径_业务属性在super前被设(assembly_mocks):
    cfg = _FakeAgentConfig()
    agent = CoApisAgentNative(
        agent_config=cfg,
        workspace_dir="/tmp/fake-ws",
        request_context={"binding_key": ""},
    )
    # 业务属性已设（_assemble_business 在 super 前设置，供 mixin 方法使用）
    assert agent._agent_config is cfg
    # W2.3 全面检查修复：_workspace_dir 统一 coerce 成 Path（调用方传 str 时
    # ``_build_sys_prompt`` 的 ``working_dir / filename`` 会 TypeError）。
    assert str(agent._workspace_dir) == "/tmp/fake-ws"
    assert agent._language == "zh"
    assert agent._request_context == {"binding_key": ""}


def test_业务路径_W20接线_原生toolkit且compat注册全跳过(assembly_mocks):
    cfg = _FakeAgentConfig()
    notebook = mock.MagicMock()
    notebook.list_tools.return_value = ["plan_tool"]
    CoApisAgentNative(
        agent_config=cfg,
        plan_notebook=notebook,
        request_context={"binding_key": ""},
    )
    method_names = [c[0] for c in assembly_mocks["calls"]]
    # W2.0：切原生 toolkit builder；compat 三注册方法均不再被调
    assert ("create_native_toolkit", "skip") in assembly_mocks["calls"]
    assert "create_toolkit" not in method_names
    assert "register_skills" not in method_names
    assert "register_plan_tools" not in method_names
    # v1 计划工具未被触碰：list_tools 从未被调（W2.0 跳过分支）
    notebook.list_tools.assert_not_called()
    # 原生 builder 恰被调一次（W2.0 接线唯一入口）
    assert method_names.count("create_native_toolkit") == 1


def test_业务路径_产物正确传给super_2x构造期捕获(assembly_mocks):
    cfg = _FakeAgentConfig()
    agent = CoApisAgentNative(
        agent_config=cfg,
        request_context={"binding_key": ""},
    )
    # 2.x 契约：toolkit/prompt/model/max_iters 经 super 捕获为实例属性
    assert agent.toolkit is assembly_mocks["toolkit"]
    assert agent._system_prompt == "MOCK-SYS-PROMPT"
    assert agent.react_config.max_iters == 9  # 来自 running_config.max_iters
    assert isinstance(agent.model, _FakeModel)


def test_业务路径_无plan_notebook不注册plan工具(assembly_mocks):
    cfg = _FakeAgentConfig()
    CoApisAgentNative(agent_config=cfg, request_context={"binding_key": ""})
    method_names = [c[0] for c in assembly_mocks["calls"]]
    assert "register_plan_tools" not in method_names


# ── 2. 最小路径：不触发业务装配 ───────────────────────────────────────

def test_最小路径_无agent_config不触发装配(monkeypatch):
    called = []
    monkeypatch.setattr(
        CoApisAgentNative, "_assemble_business",
        lambda self, **kw: called.append(1),
    )
    agent = CoApisAgentNative(name="x", system_prompt="hi")
    assert not called  # _assemble_business 未被调用
    assert agent.name == "x"
    assert agent._system_prompt == "hi"


# ── 3. 场景绑定分支 ───────────────────────────────────────────────────

def test_场景绑定_有binding_key走from_ref(assembly_mocks):
    cfg = _FakeAgentConfig()
    CoApisAgentNative(
        agent_config=cfg,
        request_context={"binding_key": "scene-key-1"},
    )
    # 2026-12-27 6ed445a 起 from_ref 只收 "provider:model" 一个参数
    # （旧断言多传 agent_id 与新签名不符，本测试对齐已提交的产品行为）
    assembly_mocks["from_ref"].assert_called_once_with("scene-key-1")
    assembly_mocks["default"].assert_not_called()


def test_场景绑定_无binding_key走默认工厂(assembly_mocks):
    cfg = _FakeAgentConfig()
    CoApisAgentNative(agent_config=cfg, request_context={})
    assembly_mocks["default"].assert_called_once_with(agent_id="agent-test")
    assembly_mocks["from_ref"].assert_not_called()


def test_场景绑定_from_ref失败回退默认(assembly_mocks, monkeypatch):
    # from_ref 抛 ValueError（绑定不存在）→ 回退默认工厂，不炸构造
    assembly_mocks["from_ref"].side_effect = ValueError("binding not found")
    cfg = _FakeAgentConfig()
    agent = CoApisAgentNative(
        agent_config=cfg,
        request_context={"binding_key": "bad-key"},
    )
    assembly_mocks["default"].assert_called_once_with(agent_id="agent-test")
    assert isinstance(agent.model, _FakeModel)


# ── 4. W1.2 模型适配层：块归一 middleware ─────────────────────────────

def _mk_tool_use():
    return type("ToolUseBlock", (), {
        "type": "tool_use", "id": "c1", "name": "calc", "input": {"a": 1},
    })()


def test_块归一middleware_同步响应归一():
    import asyncio
    import json as _json
    from agentscope.message import TextBlock, ToolCallBlock
    from coapis.agents.native_agent import _BlockNormalizeMiddleware

    mw = _BlockNormalizeMiddleware()
    text = TextBlock(type="text", text="hi")
    resp = type("Resp", (), {"content": [_mk_tool_use(), text]})()

    async def next_handler():
        return resp

    out = asyncio.run(mw.on_model_call(None, {}, next_handler))
    assert isinstance(out.content[0], ToolCallBlock)
    assert out.content[0].type == "tool_call"
    assert _json.loads(out.content[0].input) == {"a": 1}
    assert out.content[1] is text  # 非 tool_use 块透传


def test_块归一middleware_流式响应逐chunk归一():
    import asyncio
    import json as _json
    from agentscope.message import TextBlock, ToolCallBlock
    from coapis.agents.native_agent import _BlockNormalizeMiddleware

    mw = _BlockNormalizeMiddleware()
    chunk1 = type("Chunk", (), {"content": [_mk_tool_use()]})()
    chunk2 = type("Chunk", (), {"content": [TextBlock(type="text", text="hi")]})()

    async def gen():
        yield chunk1
        yield chunk2

    async def next_handler():
        return gen()

    async def consume():
        out = []
        stream = await mw.on_model_call(None, {}, next_handler)
        async for c in stream:
            out.append(c)
        return out

    result = asyncio.run(consume())
    assert isinstance(result[0].content[0], ToolCallBlock)
    assert _json.loads(result[0].content[0].input) == {"a": 1}
    assert isinstance(result[1].content[0], TextBlock)


def test_块归一middleware_is_implemented只认领on_model_call():
    from coapis.agents.native_agent import _BlockNormalizeMiddleware

    mw = _BlockNormalizeMiddleware()
    assert mw.is_implemented("on_model_call") is True
    # 其余钩子未覆写 → False（只进模型调用链，不干扰 on_reply/on_acting）
    for hook in ("on_reply", "on_reasoning", "on_acting",
                 "on_check_permission", "on_system_prompt"):
        assert mw.is_implemented(hook) is False


def test_业务路径_挂块归一middleware于最内层(assembly_mocks):
    from coapis.agents.native_agent import _BlockNormalizeMiddleware

    agent = CoApisAgentNative(
        agent_config=_FakeAgentConfig(),
        request_context={"binding_key": ""},
        middlewares=[],
    )
    # 2.x 按 is_implemented 分拣；块归一只实现 on_model_call → 进模型调用链
    # A1（2026-12-25）：模型调用链新增 ThinkingLanguageMiddleware（同为
    # on_model_call 钩子）→ 契约从「链长==1」演进为「块归一在链且居首
    # （最内层=先拿到模型原始输出）」。
    mc = agent._model_call_middlewares
    assert len(mc) >= 1
    assert isinstance(mc[0], _BlockNormalizeMiddleware)
    # 块归一 middleware 不在 reply/acting 链（不干扰 on_reply/on_acting）
    from coapis.agents.native_agent import ExperienceInjectionMiddleware
    assert not any(isinstance(m, _BlockNormalizeMiddleware)
                   for m in agent._reply_middlewares)
    assert not any(isinstance(m, _BlockNormalizeMiddleware)
                   for m in agent._acting_middlewares)
    # W1.4：reply 链新增 ExperienceInjectionMiddleware（只实现 on_reply）。
    # W1.5：acting 链新增 CoApisActingMiddleware（只实现 on_acting，v1 _acting 闸层
    #       迁移）；块归一只在模型调用链，与 reply/acting 链的分链件互不干扰。
    assert any(isinstance(m, ExperienceInjectionMiddleware)
               for m in agent._reply_middlewares)
    from coapis.agents.acting_middleware import CoApisActingMiddleware
    assert any(isinstance(m, CoApisActingMiddleware)
               for m in agent._acting_middlewares)


def test_最小路径_不挂块归一middleware(monkeypatch):
    from coapis.agents.native_agent import _BlockNormalizeMiddleware

    monkeypatch.setattr(
        CoApisAgentNative, "_assemble_business", lambda self, **kw: None)
    agent = CoApisAgentNative(name="x", system_prompt="hi")
    assert not any(isinstance(m, _BlockNormalizeMiddleware)
                   for m in agent._model_call_middlewares)


# ── 5. W1.2 块尺子门控 helper ─────────────────────────────────────────

def test_尺子门控helper_存在且可调用():
    # ensure_native_block_contract 是 loader(W1.8)/验收 harness 调用的幂等入口；
    # 真卸载效果由容器实测验证（见 analysis 验证脚本），此处只锁契约存在 + 不抛。
    from coapis.agents import native_agent as na
    assert hasattr(na, "ensure_native_block_contract")
    assert callable(na.ensure_native_block_contract)