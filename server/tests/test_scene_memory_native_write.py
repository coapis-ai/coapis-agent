# -*- coding: utf-8 -*-
"""场景记忆 native 轨写入侧闭环（2026-12-25）.

背景：W-C 审计（12-24）曾结论"写入侧只接 v1，native 只消费不生产"——
该结论漏查了 builtin_hooks 链路（接线其实早已存在：runner →
_request_context(scene_id) → HookBusMiddleware → _SceneEvolutionHook →
_run_scene_evolution → DualLayerEvolutionEngine）。实测真断点在别处：
native 轨模型响应的 content 是**块对象**（TextBlock/ThinkingBlock），
而 ``_text_of`` 只认 dict 块（v1 轨 compat CompatBlock 是 dict 子类故
能通过）→ 抽取恒得 "" → 场景进化在 native 轨静默无产出。

本文件锁死五组环节，防止两轨再次失配：
1. ``_text_of`` 认 native 块对象（thinking 块不得泄漏进抽取文本）；
2. ``_text_of`` dict 块回归（v1 轨行为不变）；
3. ``_call_model`` 对象块 content（非流式 + 流式两形态）；
4. 全链：HookBusMiddleware → 真 HookManager → builtin 场景 hook →
   ``_run_scene_evolution`` 被调且场景身份完整；
5. 引擎级"生产"证明：evolve() 用对象块模型把场景 MEMORY.md 真写盘。
"""
import asyncio
from types import SimpleNamespace

import pytest

from coapis.agents.native_hook_bus import HookBusMiddleware
from coapis.agents.runtime.builtin_hooks import register_builtin_runtime_hooks
from coapis.agents.runtime.hooks import HookManager
from coapis.evolution.dual_layer_evolution import DualLayerEvolutionEngine


class _TextBlock:
    """native 2.x TextBlock 形态：对象块，.text 属性承载答案。"""

    type = "text"

    def __init__(self, text):
        self.text = text


class _ThinkingBlock:
    """native 2.x ThinkingBlock 形态：只有 .thinking，无 .text。"""

    type = "thinking"

    def __init__(self, thinking="内部思考"):
        self.thinking = thinking


# ── 1/2. _text_of 双形态 ────────────────────────────────────────────

def test_text_of_native_object_blocks():
    content = [
        _ThinkingBlock("不能泄漏的思考"),
        _TextBlock("第一段"),
        _TextBlock("第二段"),
    ]
    assert DualLayerEvolutionEngine._text_of(content) == "第一段第二段"


def test_text_of_dict_blocks_regression():
    """v1 轨（compat CompatBlock 为 dict 子类）行为必须不变。"""
    content = [
        {"type": "thinking", "thinking": "x"},
        {"type": "text", "text": "v1 文本"},
    ]
    assert DualLayerEvolutionEngine._text_of(content) == "v1 文本"


def test_text_of_scalar_and_empty():
    assert DualLayerEvolutionEngine._text_of("plain") == "plain"
    assert DualLayerEvolutionEngine._text_of([]) == ""
    assert DualLayerEvolutionEngine._text_of(None) == ""


# ── 3. _call_model 对象块（非流式 + 流式）───────────────────────────

@pytest.mark.asyncio
async def test_call_model_object_block_non_streaming(tmp_path):
    async def fake_model(messages, **kwargs):
        return SimpleNamespace(
            content=[_ThinkingBlock(), _TextBlock('{"ok": true}')],
        )

    engine = DualLayerEvolutionEngine(data_dir=tmp_path, model=fake_model)
    assert await engine._call_model("p") == '{"ok": true}'


@pytest.mark.asyncio
async def test_call_model_object_block_streaming(tmp_path):
    async def fake_model(messages, **kwargs):
        async def gen():
            yield SimpleNamespace(content=[_TextBlock("部分")])
            yield SimpleNamespace(content=[_TextBlock("最终答案")])

        return gen()

    engine = DualLayerEvolutionEngine(data_dir=tmp_path, model=fake_model)
    assert await engine._call_model("p") == "最终答案"


# ── 4. 全链：总线 → builtin hook → _run_scene_evolution ─────────────

class _FakeSceneAgent:
    def __init__(self):
        self.name = "scene-agent"
        self.model = object()
        self._hook_manager = None
        self._agent_config = None
        self._request_context = {
            "scene_id": "sc1",
            "scene_name": "场景",
            "username": "bee",
            "user_id": "u1",
        }
        self._reply_started_at = 0
        self.state = SimpleNamespace(context=[])
        self.toolkit = None


@pytest.mark.asyncio
async def test_native_bus_post_execute_triggers_scene_evolution(monkeypatch):
    """native 轨场景会话回答后，场景进化必须被派发且身份完整。

    这是 W-C 审计缺失的那一环：此前只有"注册"与"跳过路径"的测试，
    "总线触发 → builtin hook → _run_scene_evolution" 从未被锁死。
    """
    import coapis.evolution.scene_trigger as scene_mod
    import coapis.agents.tools.audit_log as audit_mod

    calls = []

    async def fake_evolution(agent, scene_id, scene_name, message,
                             response, user_id):
        calls.append((agent, scene_id, scene_name, message, response, user_id))

    # hook 内是 _run_scene_evolution 的调用期局部导入（B7 stage1 起从 evolution/scene_trigger 导入）
    # → 必须 patch hook 实际导入的模块属性才拦得住。
    monkeypatch.setattr(scene_mod, "_run_scene_evolution", fake_evolution)

    async def fake_audit(**kwargs):
        pass

    monkeypatch.setattr(audit_mod, "audit_log", fake_audit)

    agent = _FakeSceneAgent()
    manager = HookManager()
    register_builtin_runtime_hooks(manager, agent)
    agent._hook_manager = manager

    question = SimpleNamespace(get_text_content=lambda: "会议纪要怎么写？")

    async def reply_nh(**kwargs):
        agent.state.context.append(
            SimpleNamespace(
                role="assistant",
                get_text_content=lambda: "决定、责任人、期限三列",
            ),
        )
        yield "决定、责任人、期限三列"

    mw = HookBusMiddleware()
    async for _ in mw.on_reply(agent, {"inputs": question}, reply_nh):
        pass
    # 场景进化是 asyncio.create_task 派发的分离任务，转几圈事件循环。
    await asyncio.sleep(0.05)

    assert len(calls) == 1, "POST_EXECUTE 后必须派发且仅派发一次场景进化"
    a, scene_id, scene_name, message, response, user = calls[0]
    assert a is agent
    assert scene_id == "sc1"
    assert scene_name == "场景"
    assert message == "会议纪要怎么写？"
    assert response == "决定、责任人、期限三列"
    assert user == "bee"


# ── 5. 引擎级"生产"证明：evolve 真写盘 ──────────────────────────────

@pytest.mark.asyncio
async def test_evolve_produces_scene_memory_with_native_blocks(tmp_path):
    """对象块模型（native 轨真实形态）下 evolve 必须产出场景共享记忆。"""
    payload = '[{"type": "shared", "content": "会议纪要按决定事项、责任人、期限三列列出"}]'

    async def fake_model(messages, **kwargs):
        return SimpleNamespace(
            content=[_ThinkingBlock(), _TextBlock(payload)],
        )

    engine = DualLayerEvolutionEngine(data_dir=tmp_path, model=fake_model)
    (tmp_path / "agents" / "scene-demo").mkdir(parents=True)

    shared, personal = await engine.evolve(
        scene_id="demo",
        user_id="bee",
        conversation=[
            {"role": "user", "content": "会议纪要怎么写？"},
            {"role": "assistant", "content": "按决定事项、责任人、期限三列写"},
        ],
        metadata={"scene_name": "会议纪要"},
    )

    assert shared is not None, "shared 条目必须产出进化摘要"
    assert personal is None
    mem_file = tmp_path / "agents" / "scene-demo" / "MEMORY.md"
    assert mem_file.exists(), "场景共享 MEMORY.md 必须落盘"
    assert "三列" in mem_file.read_text(encoding="utf-8")