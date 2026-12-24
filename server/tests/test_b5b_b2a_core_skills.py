# -*- coding: utf-8 -*-
"""B5b B2a 测试：核心技能全文注入（always_load ∪ 场景优先）承接 v1 双层加载.

背景（2026-12-23 实测定案）：native Toolkit 的技能机制是渐进披露——
``get_skill_instructions`` 每轮只注入 name/description/dir 摘要 + 内置
``skill_viewer`` 工具按需读全文（实测 ``_toolkit.py:51 DEFAULT_SKILL_INSTRUCTION``、
``_agent.py:3330 _get_system_prompt``）。v1 的双层加载语义中，always_load=True
与场景优先 core 技能的「全文常驻 prompt、零工具调用」特性在 native 上无对应。

本批承接方式：新增 ``CoreSkillsMiddleware``（on_system_prompt transformer 链，
实测 ``_agent.py:3348-3352`` 顺序应用、``_base.py:55 is_implemented`` 按覆写认领），
把「核心技能集 = always_load ∪ 场景优先（MAX_SCENE_CORE_SKILLS 截断）」的
SKILL.md 全文注入系统提示；其余技能维持 native 摘要+viewer 渐进披露。

所有原生符号均经 .venv-lock（agentscope 2.0.12）实测，非凭记忆。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from coapis.agents.native_agent import CoApisAgentNative, CoreSkillsMiddleware


# ── 工具：最小 agent 实例 + 临时 workspace 技能 ──────────────────────

def _write_skill(root, name: str, always_load: bool | None = None) -> None:
    d = root / "skills" / name
    d.mkdir(parents=True, exist_ok=True)
    fm = "---\n"
    if always_load is not None:
        fm += f"always_load: {'true' if always_load else 'false'}\n"
        if not always_load:
            # v1 真语义：priority 缺省即 "core"（agent_business
            # _get_skill_priority 缺字段返回 "core"）——要做非核心技能，
            # 必须显式声明非 core priority。
            fm += "metadata:\n  coapis:\n    priority: on-demand\n"
    fm += f"name: {name}\ndescription: skill {name} for test\n---\n"
    (d / "SKILL.md").write_text(
        fm + f"\n# {name}\nFULLTEXT-MARKER-{name}\n", encoding="utf-8",
    )


def _make_agent(tmp_path, *, scene_skills=None, channel="console"):
    agent = CoApisAgentNative()  # 无参最小路径（test_b5b_w2_0 先例）
    # 真型对齐：native_agent.py 构造期 ``_workspace_dir = _Path(workspace_dir)``
    agent._workspace_dir = tmp_path
    agent._request_context = {
        "channel": channel,
        "scene_skills": scene_skills or [],
        "scene_name": "test-scene" if scene_skills else "",
    }
    return agent


# ── 1. 中间件契约与纯函数行为 ────────────────────────────────────────

@pytest.mark.asyncio
async def test_middleware_claims_on_system_prompt():
    mw = CoreSkillsMiddleware(blocks_provider=lambda: [])
    assert mw.is_implemented("on_system_prompt") is True
    # 不认领其它链（与既有中间件分链原则一致）
    assert mw.is_implemented("on_model_call") is False


@pytest.mark.asyncio
async def test_appends_core_blocks_wrapped():
    mw = CoreSkillsMiddleware(
        blocks_provider=lambda: ["<skill><name>alpha</name>FULL</skill>"],
    )
    out = await mw.on_system_prompt(None, "BASE-PROMPT")
    assert out.startswith("BASE-PROMPT")
    assert "<agent-core-skills>" in out
    assert "FULL" in out
    assert out.index("<agent-core-skills>") > out.index("BASE-PROMPT")


@pytest.mark.asyncio
async def test_empty_provider_passthrough():
    mw = CoreSkillsMiddleware(blocks_provider=lambda: [])
    assert await mw.on_system_prompt(None, "BASE") == "BASE"


@pytest.mark.asyncio
async def test_provider_failure_passthrough():
    def boom():
        raise RuntimeError("disk on fire")

    mw = CoreSkillsMiddleware(blocks_provider=boom)
    # 铁律：任何异常不得中断 reply / 系统提示渲染
    assert await mw.on_system_prompt(None, "BASE") == "BASE"


# ── 2. 核心技能集计算（真实解析链，monkeypatch 边界仅 resolve）────────

@pytest.mark.asyncio
async def test_compute_includes_always_load_only(
    tmp_path, monkeypatch,
):
    _write_skill(tmp_path, "alpha", always_load=True)
    _write_skill(tmp_path, "beta", always_load=False)
    monkeypatch.setattr(
        "coapis.agents.skills_manager.resolve_effective_skills",
        lambda workspace_dir, channel_name: ["alpha", "beta"],
    )
    agent = _make_agent(tmp_path)
    blocks = agent._compute_native_core_skill_blocks()
    joined = "\n".join(blocks)
    assert "FULLTEXT-MARKER-alpha" in joined
    assert "FULLTEXT-MARKER-beta" not in joined


@pytest.mark.asyncio
async def test_compute_scene_priority_joins_core(
    tmp_path, monkeypatch,
):
    _write_skill(tmp_path, "alpha", always_load=True)
    _write_skill(tmp_path, "beta", always_load=False)
    monkeypatch.setattr(
        "coapis.agents.skills_manager.resolve_effective_skills",
        lambda workspace_dir, channel_name: ["alpha", "beta"],
    )
    agent = _make_agent(tmp_path, scene_skills=["beta"])
    blocks = agent._compute_native_core_skill_blocks()
    joined = "\n".join(blocks)
    # 场景优先技能进核心全文集（v1 S1 语义承接）
    assert "FULLTEXT-MARKER-beta" in joined


@pytest.mark.asyncio
async def test_compute_scene_cap_and_ghost(
    tmp_path, monkeypatch,
):
    from coapis.agents.agent_business import MAX_SCENE_CORE_SKILLS

    names = [f"s{i}" for i in range(MAX_SCENE_CORE_SKILLS + 2)]
    for n in names:
        _write_skill(tmp_path, n, always_load=False)
    monkeypatch.setattr(
        "coapis.agents.skills_manager.resolve_effective_skills",
        lambda workspace_dir, channel_name: list(names),
    )
    # ghost：场景声明但未安装的技能
    agent = _make_agent(tmp_path, scene_skills=names + ["ghost-skill"])
    blocks = agent._compute_native_core_skill_blocks()
    joined = "\n".join(blocks)
    # cap 截断：只有前 MAX_SCENE_CORE_SKILLS 个场景技能全文常驻
    assert "FULLTEXT-MARKER-s0" in joined
    assert "FULLTEXT-MARKER-s4" in joined
    assert "FULLTEXT-MARKER-s5" not in joined
    # ghost 不炸、不进全文集
    assert "ghost-skill" not in joined


@pytest.mark.asyncio
async def test_compute_no_workspace_returns_empty():
    agent = CoApisAgentNative()
    agent._workspace_dir = None
    agent._request_context = {}
    assert agent._compute_native_core_skill_blocks() == []


# ── 3. 2026-12-24 v1 等义修正回归锁 ──────────────────────────────

@pytest.mark.asyncio
async def test_compute_unmarked_skill_excluded_from_fulltext(
    tmp_path, monkeypatch,
):
    # 回归锁：无 always_load、无 priority 标记的技能（legacy
    # _get_skill_priority 缺省 "core"）不得进全文集——v1 对该分类只做
    # 摘要索引行，native 全文膨胀（19 技能 151KB/轮）即由此而来。
    _write_skill(tmp_path, "alpha", always_load=True)
    _write_skill(tmp_path, "gamma")  # 无标记：无 always_load、无 metadata
    monkeypatch.setattr(
        "coapis.agents.skills_manager.resolve_effective_skills",
        lambda workspace_dir, channel_name: ["alpha", "gamma"],
    )
    agent = _make_agent(tmp_path)
    joined = "\n".join(agent._compute_native_core_skill_blocks())
    assert "FULLTEXT-MARKER-alpha" in joined
    assert "FULLTEXT-MARKER-gamma" not in joined


@pytest.mark.asyncio
async def test_compute_fulltext_budget_demotes_overflow(
    tmp_path, monkeypatch,
):
    # 预算安全网：超总预算时后注册技能降级渐进披露；
    # 首技能必注入（核心集不得全空）。
    import coapis.agents.native_agent as na

    _write_skill(tmp_path, "alpha", always_load=True)
    _write_skill(tmp_path, "beta", always_load=True)
    monkeypatch.setattr(
        "coapis.agents.skills_manager.resolve_effective_skills",
        lambda workspace_dir, channel_name: ["alpha", "beta"],
    )
    monkeypatch.setattr(na, "MAX_CORE_FULLTEXT_BYTES", 50)
    agent = _make_agent(tmp_path)
    joined = "\n".join(agent._compute_native_core_skill_blocks())
    assert "FULLTEXT-MARKER-alpha" in joined
    assert "FULLTEXT-MARKER-beta" not in joined
