# -*- coding: utf-8 -*-
"""W2.7 runner 契约桥接测试：native 轨双轨开关接线的前置安全网。

覆盖 ``coapis/agents/native_runner_compat.py``：
- ``_NativeMemoryBridge``：v1 ``agent.memory`` 契约（content 元组形态、
  add、get_memory、state_dict/load_state_dict、压缩摘要）；
- 视图与 ``state.context`` 的双向同步（新增补入 / 截断截尾 / pop 传播 /
  clear 双清）；
- ``NativeRunnerCompatMixin``：runner 触点 no-op 与状态分发；
- ``ensure_toolkit_runner_attrs``：原生 Toolkit 补属性、不覆盖已有实现；
- 内置 hook 注册（审计 + 场景进化）；
- 双轨开关的类解析（runner 入口经 loader）。

会话文件形态基准来自 dev 实测存量文件（2026-12-22）：
``{"agent": {"memory": {"content": [[msg_dict, [marks]], ...], ...}}}``，
msg_dict 键 = name/content/role/id/metadata/created_at。
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys

import pytest

from coapis.compat import Msg as CompatMsg
from coapis.agents.native_runner_compat import (
    NativeRunnerCompatMixin,
    _NativeMemoryBridge,
    ensure_toolkit_runner_attrs,
)


# ── 测试替身 ────────────────────────────────────────────────────
class _FakeState:
    def __init__(self):
        self.context = []


class _FakeAgent:
    """只带 state.context 的最小 agent（桥不依赖 Agent 基类）。"""

    def __init__(self):
        self.state = _FakeState()
        self.plan_notebook = None


def _run(coro):
    return asyncio.run(coro)


def _v1_msg(role="user", content="你好", name=None):
    return CompatMsg(name=name or role, role=role, content=content)


def _native_msg(role="user", blocks=None):
    from agentscope.message import Msg as NativeMsg, TextBlock
    return NativeMsg(
        name=role,
        role=role,
        content=blocks if blocks is not None else [TextBlock(text="hi")],
    )


# ── 桥：content 契约与同步 ──────────────────────────────────────
class TestBridgeContent:
    def test_content_empty_initially(self):
        agent = _FakeAgent()
        bridge = _NativeMemoryBridge(agent)
        assert len(bridge.content) == 0
        assert not bridge.content

    def test_content_syncs_context_appends(self):
        agent = _FakeAgent()
        bridge = _NativeMemoryBridge(agent)
        agent.state.context.append(_native_msg())
        content = bridge.content
        assert len(content) == 1
        msg, marks = content[0]
        assert marks == []
        assert getattr(msg, "role", None) == "user"

    def test_add_appends_to_both_context_and_view(self):
        agent = _FakeAgent()
        bridge = _NativeMemoryBridge(agent)
        m = _v1_msg()
        _run(bridge.add(m))
        assert len(agent.state.context) == 1
        assert len(bridge.content) == 1
        # 视图元素与 context 元素同对象（pop 传播靠 identity 命中）
        assert bridge.content[0][0] is agent.state.context[0]

    def test_add_accepts_list(self):
        agent = _FakeAgent()
        bridge = _NativeMemoryBridge(agent)
        _run(bridge.add([_v1_msg(), _v1_msg(role="assistant", content="收到")]))
        assert len(agent.state.context) == 2
        assert len(bridge.content) == 2

    def test_pop_propagates_to_context(self):
        """占位摘除语义：content.pop() 必须同步从 context 摘掉。"""
        agent = _FakeAgent()
        bridge = _NativeMemoryBridge(agent)
        _run(bridge.add(_v1_msg(content="占位")))
        _run(bridge.add(_v1_msg(content="正式")))
        last = bridge.content.pop()
        assert len(agent.state.context) == 1
        assert len(bridge.content) == 1
        assert last[0].content == "正式"
        assert agent.state.context[0].content == "占位"

    def test_context_truncation_syncs_view_tail(self):
        agent = _FakeAgent()
        bridge = _NativeMemoryBridge(agent)
        _run(bridge.add([_v1_msg(), _v1_msg(), _v1_msg()]))
        agent.state.context[:] = agent.state.context[:1]  # 压缩截断
        assert len(bridge.content) == 1

    def test_clear_empties_both(self):
        agent = _FakeAgent()
        bridge = _NativeMemoryBridge(agent)
        _run(bridge.add([_v1_msg(), _v1_msg()]))
        bridge.content.clear()
        assert len(bridge.content) == 0
        assert len(agent.state.context) == 0


# ── 桥：get_memory / 压缩摘要 ───────────────────────────────────
class TestBridgeGetMemory:
    def test_get_memory_returns_msgs(self):
        agent = _FakeAgent()
        bridge = _NativeMemoryBridge(agent)
        _run(bridge.add([_v1_msg(), _v1_msg(role="assistant", content="收到")]))
        msgs = _run(bridge.get_memory(prepend_summary=False))
        assert len(msgs) == 2

    def test_get_memory_prepend_summary(self):
        agent = _FakeAgent()
        bridge = _NativeMemoryBridge(agent)
        _run(bridge.add(_v1_msg()))
        bridge._compressed_summary = "历史摘要"
        msgs = _run(bridge.get_memory(prepend_summary=True))
        assert len(msgs) == 2
        assert msgs[0].content == "历史摘要"

    def test_compressed_summary_roundtrip(self):
        agent = _FakeAgent()
        bridge = _NativeMemoryBridge(agent)
        assert bridge.get_compressed_summary() == ""
        _run(bridge.update_compressed_summary("摘要A"))
        assert bridge.get_compressed_summary() == "摘要A"


# ── 桥：v1 会话文件形态 round-trip ──────────────────────────────
# 形态基准：dev 实测存量会话文件（admin_09d894bb...json）。
_V1_FILE_MEMORY = {
    "_compressed_summary": "",
    "content": [
        [
            {
                "name": "user",
                "content": "只回复两个字：收到",
                "role": "user",
                "id": "d3ef26ad788746afabfaa83be5a11510",
                "metadata": {},
                "created_at": "2026-12-18T21:36:57.527169",
            },
            [],
        ],
        [
            {
                "name": "assistant",
                "content": [
                    {"type": "text", "text": "收到"},
                ],
                "role": "assistant",
                "id": "a1b2c3",
                "metadata": {},
                "created_at": "2026-12-18T21:36:59.000000",
            },
            [],
        ],
    ],
}


class TestBridgeStateDict:
    def test_load_v1_file_format(self):
        agent = _FakeAgent()
        bridge = _NativeMemoryBridge(agent)
        bridge.load_state_dict(json.loads(json.dumps(_V1_FILE_MEMORY)))
        assert len(bridge.content) == 2
        assert len(agent.state.context) == 2
        first = bridge.content[0][0]
        assert first.role == "user"
        assert first.content == "只回复两个字：收到"
        assert first.id == "d3ef26ad788746afabfaa83be5a11510"

    def test_state_dict_is_json_serializable_v1_shape(self):
        agent = _FakeAgent()
        bridge = _NativeMemoryBridge(agent)
        bridge.load_state_dict(_V1_FILE_MEMORY)
        out = bridge.state_dict()
        assert "_compressed_summary" in out
        content = out["content"]
        assert isinstance(content, list)
        item = content[0]
        assert isinstance(item, list) and len(item) == 2
        msg_dict, marks = item
        assert isinstance(msg_dict, dict)
        for key in ("name", "content", "role"):
            assert key in msg_dict
        assert isinstance(marks, list)
        # 不依赖序列化钩子：直接可 dumps
        json.dumps(out, ensure_ascii=False)

    def test_roundtrip_preserves_content(self):
        bridge = _NativeMemoryBridge(_FakeAgent())
        bridge.load_state_dict(_V1_FILE_MEMORY)
        out = bridge.state_dict()
        assert len(out["content"]) == len(_V1_FILE_MEMORY["content"])
        # 第二条 assistant 的块列表保留
        assert out["content"][1][0]["content"][0]["type"] == "text"

    def test_load_skips_bad_entries(self):
        agent = _FakeAgent()
        bridge = _NativeMemoryBridge(agent)
        bridge.load_state_dict(
            {
                "content": [
                    "not-a-dict",
                    [None, []],
                    [{"name": "user", "role": "user", "content": "好"}],
                ],
            },
        )
        assert len(bridge.content) == 1

    def test_load_clears_previous_context(self):
        agent = _FakeAgent()
        bridge = _NativeMemoryBridge(agent)
        _run(bridge.add(_v1_msg()))
        bridge.load_state_dict(_V1_FILE_MEMORY)
        assert len(agent.state.context) == 2  # 替换而非追加


# ── Mixin：runner 触点 ─────────────────────────────────────────
class _MixinHost(NativeRunnerCompatMixin):
    def __init__(self):
        self.state = _FakeState()
        self.plan_notebook = None


class _FakeNotebook:
    def __init__(self):
        self.loaded = None

    def load_state_dict(self, d, strict=True):
        self.loaded = (d, strict)


class TestMixin:
    def test_memory_property_lazy_and_stable(self):
        host = _MixinHost()
        assert host.memory is host.memory
        assert isinstance(host.memory, _NativeMemoryBridge)

    def test_noop_contract_methods(self):
        host = _MixinHost()
        assert _run(host.register_mcp_clients()) is None
        host.set_console_output_enabled(False)
        assert host._console_output_enabled is False
        assert host.apply_query_preactivation("随便") == []
        assert host.rebuild_sys_prompt() is None
        assert _run(host.interrupt()) is None

    def test_state_dict_shape(self):
        host = _MixinHost()
        out = host.state_dict()
        assert set(out.keys()) == {"memory"}
        assert "content" in out["memory"]

    def test_load_state_dict_dispatches_memory_and_notebook(self):
        host = _MixinHost()
        host.plan_notebook = _FakeNotebook()
        host.load_state_dict(
            {
                "memory": _V1_FILE_MEMORY,
                "plan_notebook": {"current_plan": {"name": "p"}},
                "unknown_module": {"whatever": 1},
            },
            strict=False,
        )
        assert len(host.memory.content) == 2
        assert host.plan_notebook.loaded is not None
        assert host.plan_notebook.loaded[1] is False  # strict=False 转发

    def test_load_state_dict_tolerates_bad_notebook(self):
        host = _MixinHost()

        class _Boom:
            def load_state_dict(self, d, strict=True):
                raise RuntimeError("boom")

        host.plan_notebook = _Boom()
        host.load_state_dict({"plan_notebook": {"current_plan": {}}})  # 不炸

    def test_load_state_dict_ignores_non_dict(self):
        host = _MixinHost()
        host.load_state_dict(None)
        host.load_state_dict("garbage")


# ── Toolkit 补属性 ─────────────────────────────────────────────
class TestToolkitRunnerAttrs:
    def test_native_toolkit_gets_attrs(self):
        # 直引原生类：compat install_toolkit_compat() 会把
        # agentscope.tool.Toolkit 替换成 CompatToolkit（W2.0 同款绕法）。
        from agentscope.tool._toolkit import Toolkit

        class _Host:
            toolkit = Toolkit(tools=[])

        host = _Host()
        ensure_toolkit_runner_attrs(host)
        assert host.toolkit.skills == {}
        assert isinstance(host.toolkit.tools, dict)
        assert callable(host.toolkit.get_json_schemas)

    def test_idempotent_and_no_clobber(self):
        class _Existing:
            skills = {"my_skill": 1}
            tools = {"a": "kept"}

            def get_json_schemas(self):
                return ["kept"]

        tk = _Existing()

        class _Host:
            pass

        host = _Host()
        host.toolkit = tk
        ensure_toolkit_runner_attrs(host)
        assert tk.skills == {"my_skill": 1}
        assert tk.tools == {"a": "kept"}

    def test_missing_toolkit_noop(self):
        class _Host:
            pass

        ensure_toolkit_runner_attrs(_Host())  # 不炸


# ── 真实 agent 集成 ────────────────────────────────────────────
class TestRealAgentIntegration:
    def test_native_agent_has_full_runner_surface(self):
        from coapis.agents.native_agent import CoApisAgentNative

        agent = CoApisAgentNative(name="t-bridge", system_prompt="x")
        # memory 桥
        assert isinstance(agent.memory, _NativeMemoryBridge)
        assert len(agent.memory.content) == 0
        # toolkit 补属性
        assert hasattr(agent.toolkit, "skills")
        assert hasattr(agent.toolkit, "tools")
        assert callable(agent.toolkit.get_json_schemas)
        # 内置 hook（审计 + 场景进化）
        hooks = [
            h
            for lst in agent._hook_manager._hooks.values()
            for h in lst
            if getattr(h, "builtin", False)
        ]
        names = {type(h).__name__ for h in hooks}
        assert "_AuditLogHook" in names
        assert "_SceneEvolutionHook" in names
        # runner 触点方法齐
        for attr in (
            "register_mcp_clients",
            "set_console_output_enabled",
            "apply_query_preactivation",
            "rebuild_sys_prompt",
            "interrupt",
            "state_dict",
            "load_state_dict",
        ):
            assert callable(getattr(agent, attr)), attr

    def test_native_agent_state_roundtrip(self):
        from coapis.agents.native_agent import CoApisAgentNative

        agent = CoApisAgentNative(name="t-bridge2", system_prompt="x")
        agent.load_state_dict({"agent": {"memory": _V1_FILE_MEMORY}}["agent"])
        assert len(agent.memory.content) == 2
        out = agent.state_dict()
        assert len(out["memory"]["content"]) == 2
        json.dumps(out, ensure_ascii=False)


# ── 双轨开关解析（subprocess 对照，锁 runner/CLI 入口）──────────
_REPO_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", ".."),
)


def _resolve_via_runner(env_extra):
    code = (
        "import sys; sys.path.insert(0, 'server');"
        "from coapis.app.runner.runner import CoApisAgent;"
        "print(CoApisAgent.__name__)"
    )
    env = dict(os.environ)
    env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=_REPO_ROOT,
        env=env,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    return proc.stdout.strip().splitlines()[-1]


@pytest.mark.slow
class TestSwitchResolution:
    def test_runner_resolves_native_by_default(self):
        """B7 单轨：不设旧开关，runner 也必须解析到原生内核."""
        env = {k: v for k, v in os.environ.items() if k != "COAPIS_AGENT_NATIVE"}
        assert _resolve_via_runner(env) == "CoApisAgentNative"

    def test_legacy_switch_no_longer_switches(self):
        """旧开关 COAPIS_AGENT_NATIVE 已退役：设与不设都解析原生（防回潮）."""
        assert (
            _resolve_via_runner({"COAPIS_AGENT_NATIVE": "1"})
            == "CoApisAgentNative"
        )
