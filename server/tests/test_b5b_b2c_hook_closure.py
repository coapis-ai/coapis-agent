# -*- coding: utf-8 -*-
"""B2c：8 相位 Hook 闭环验证（红测试）.

计划 B2 工作项 4 收口验证：
1. native 轨 ``_register_runtime_hooks`` hasattr 探测命中
   （``NativeRunnerCompatMixin`` W2.7 已带真实现 → 构造告警分支是死路）；
2. ``register_builtin_runtime_hooks`` 注册审计（POST_POST_PROCESS）与
   场景进化（POST_EXECUTE）两个 builtin hook；
3. HookBusMiddleware 8 相位全量转发（W1.7 挂载件，补计划要求的
   8 相位转发测试——此前缺失）；
4. 审计 hook 真跑通 audit_log；场景 hook 无场景身份时静默跳过。
"""
import asyncio
from types import SimpleNamespace

import pytest

from coapis.agents.native_runner_compat import NativeRunnerCompatMixin
from coapis.agents.native_hook_bus import HookBusMiddleware
from coapis.agents.runtime.builtin_hooks import register_builtin_runtime_hooks
from coapis.agents.runtime.hooks import HookPhase, HookManager, HookState


# ── 1. hasattr 探测闭环 ────────────────────────────────────────────

def test_native_mixin_has_register_runtime_hooks():
    """native_agent 构造探测 hasattr(self, "_register_runtime_hooks")
    必须命中 mixin 实现——否则落到告警分支（内置 hook 空转）。"""
    assert hasattr(NativeRunnerCompatMixin, "_register_runtime_hooks")
    impl = NativeRunnerCompatMixin._register_runtime_hooks
    src = impl.__doc__ or ""
    assert "builtin_hooks" in src or "register_builtin" in src


# ── 2. 共享注册函数：两个 builtin hook ─────────────────────────────

def test_register_builtin_hooks_registers_audit_and_scene():
    manager = HookManager()
    register_builtin_runtime_hooks(manager, agent=SimpleNamespace())
    audit_hooks = [
        h for h in manager.get_hooks(HookPhase.POST_POST_PROCESS)
        if getattr(h, "builtin", False)
    ]
    scene_hooks = [
        h for h in manager.get_hooks(HookPhase.POST_EXECUTE)
        if getattr(h, "builtin", False)
    ]
    assert len(audit_hooks) == 1
    assert len(scene_hooks) == 1


@pytest.mark.asyncio
async def test_audit_hook_fires_audit_log(monkeypatch):
    recorded = []

    async def fake_audit_log(**kwargs):
        recorded.append(kwargs)

    import coapis.agents.tools.audit_log as audit_mod
    monkeypatch.setattr(audit_mod, "audit_log", fake_audit_log)

    manager = HookManager()
    register_builtin_runtime_hooks(manager, agent=SimpleNamespace())
    ctx = await manager.run(HookPhase.POST_POST_PROCESS,
                            {"latency_ms": 12, "response": "hi",
                             "user_id": "bee"})
    assert ctx.state == HookState.CONTINUE
    assert len(recorded) == 1
    assert recorded[0]["actor"] == "bee"


@pytest.mark.asyncio
async def test_scene_hook_skips_without_identity(monkeypatch):
    spawned = []

    import coapis.agents.runtime.builtin_hooks as bh

    async def fake_evolution(*args, **kwargs):
        spawned.append(args)

    # _run_scene_evolution 是模块内符号；hook 内经全局名查找
    monkeypatch.setattr(bh, "_run_scene_evolution", fake_evolution,
                        raising=False)
    manager = HookManager()
    register_builtin_runtime_hooks(manager, agent=SimpleNamespace())
    # 无 scene_id → 静默跳过、不派任务
    ctx = await manager.run(HookPhase.POST_EXECUTE,
                            {"message": "m", "response": "r"})
    assert ctx.state == HookState.CONTINUE
    await asyncio.sleep(0)  # 事件循环转一圈，确没有派生任务炸出来
    assert spawned == []


# ── 3. HookBusMiddleware 8 相位全量转发 ────────────────────────────

class RecordingManager:
    def __init__(self):
        self.fired = []

    async def run(self, phase, data):
        self.fired.append((phase, data))
        return SimpleNamespace(state=HookState.CONTINUE, errors=[])


class FakeReplyAgent:
    name = "test-agent"

    def __init__(self, manager):
        self._hook_manager = manager
        self._request_context = {"scene_id": "sc1", "scene_name": "场景",
                                 "username": "bee"}
        self._reply_started_at = 0
        self.state = SimpleNamespace(context=[])
        self.toolkit = None


@pytest.mark.asyncio
async def test_hook_bus_fires_all_eight_phases():
    manager = RecordingManager()
    agent = FakeReplyAgent(manager)
    mw = HookBusMiddleware()

    async def reply_nh(**kwargs):
        yield "final-reply"

    out = []
    async for item in mw.on_reply(agent, {"msg": "你好"}, reply_nh):
        out.append(item)

    fired_phases = [p for p, _ in manager.fired]
    expected = [
        HookPhase.PRE_DISPATCH, HookPhase.POST_DISPATCH,
        HookPhase.PRE_BUILD, HookPhase.POST_BUILD,
        HookPhase.PRE_EXECUTE, HookPhase.POST_EXECUTE,
        HookPhase.PRE_POST_PROCESS, HookPhase.POST_POST_PROCESS,
    ]
    assert fired_phases == expected
    assert out == ["final-reply"]


@pytest.mark.asyncio
async def test_hook_bus_scene_data_carries_identity():
    manager = RecordingManager()
    agent = FakeReplyAgent(manager)
    mw = HookBusMiddleware()

    async def reply_nh(**kwargs):
        yield "r"

    async for _ in mw.on_reply(agent, {"msg": "q"}, reply_nh):
        pass
    post_exec = [d for p, d in manager.fired
                 if p == HookPhase.POST_EXECUTE][0]
    assert post_exec.get("scene_id") == "sc1"
    assert post_exec.get("username") == "bee"


@pytest.mark.asyncio
async def test_hook_bus_no_manager_safe_noop():
    """无总线的 agent 上安全空转（W1.7 契约）。"""
    agent = SimpleNamespace(name="x", _request_context={},
                            state=SimpleNamespace(context=[]), toolkit=None)
    mw = HookBusMiddleware()

    async def reply_nh(**kwargs):
        yield "ok"

    out = [i async for i in mw.on_reply(agent, {"msg": "q"}, reply_nh)]
    assert out == ["ok"]


# ── 4. InjectionConfig 显式注入（重复失败检测原生承接）────────────

def test_explicit_injection_config():
    """native 构造必须显式给 InjectionConfig（中文 tool_retries_hint），
    重复工具失败检测由原生 tool_retries 机制承接、不自建。"""
    import inspect

    from coapis.agents import native_assembly

    src = inspect.getsource(native_assembly)
    assert "tool_retries_hint" in src, \
        "native_assembly 应提供 InjectionConfig 构建（中文 hint）"