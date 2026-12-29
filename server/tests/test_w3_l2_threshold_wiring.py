"""W3 L2 阈值归一测试：硬编码常量收编进 GateThresholds 三层链。

锁死四件事：
1. 默认零行为变化：无 hub、无 env 时生效值 == 原硬编码常量；
2. hub 覆盖：管理页保存值（≠DEFAULTS）压过默认；
3. env 覆盖：COAPIS_LOOP_GATE_* 环境变量生效；
4. 消费点真读取：tool_call_guard / acting_middleware 用生效值判定，
   且配置层坏了（_gate_thresholds 返回 None）回退常量不炸。
"""
from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

import pytest

SERVER = Path(__file__).resolve().parents[1]
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

from coapis.agents.loop_gates import (  # noqa: E402
    GATE_CODES,
    GATE_LABELS,
    GateThresholds,
)
from coapis.agents.utils import tool_call_guard as tcg  # noqa: E402


# ── 1. 默认零行为变化 ──

def test_defaults_match_legacy_constants():
    th = GateThresholds.from_env()
    assert th.exact_dedup == tcg._EXACT_DEDUP_THRESHOLD
    assert th.empty_streak == tcg._EMPTY_RESULT_BLOCK
    assert th.session_warn == tcg._SESSION_WARN
    assert th.stagnation_similarity == tcg._REASONING_STAGNANT_HINT
    assert th.stagnation_force_exit == tcg._REASONING_STAGNANT_EXIT
    assert th.cycle_hint == tcg._REASONING_CYCLE_HINT_HITS
    assert th.cycle_exit == tcg._REASONING_CYCLE_EXIT_HITS
    assert th.loop_protection == 0  # 0 = 沿用 running 字段/回退


# ── 2. hub 覆盖 ──

def test_hub_overrides_defaults(monkeypatch):
    from coapis.decision import config as hub_config

    class _FakeHub:
        loop_gate_cycle_exit = 9  # ≠ DEFAULTS(4) → 应覆盖
        loop_gate_loop_protection = 7
        loop_gate_stop_phrase_mode = "off"

    # 其余 loop_gate_* 属性给 DEFAULTS 值（不触发覆盖）
    from coapis.decision.config import DEFAULTS
    for key in ("loop_gate_exact_dedup", "loop_gate_empty_streak",
                "loop_gate_session_warn", "loop_gate_stagnant",
                "loop_gate_force_exit", "loop_gate_round_budget",
                "loop_gate_fail_streak", "loop_gate_fail_cooldown_s",
                "loop_gate_dup_global", "loop_gate_cycle_hint"):
        setattr(_FakeHub, key, DEFAULTS[key])

    th = GateThresholds.effective(_FakeHub())
    assert th.cycle_exit == 9
    assert th.loop_protection == 7
    assert th.exact_dedup == 2  # 未动的键保持默认


# ── 3. env 覆盖 ──

def test_env_overrides(monkeypatch):
    monkeypatch.setenv("COAPIS_LOOP_GATE_CYCLE_EXIT", "6")
    monkeypatch.setenv("COAPIS_LOOP_GATE_LOOP_PROTECTION", "5")
    th = GateThresholds.from_env()
    assert th.cycle_exit == 6
    assert th.loop_protection == 5


# ── 4. 闸码登记 ──

def test_new_gate_codes_registered():
    expected = {
        "toolcall_guard.exact_dedup", "toolcall_guard.empty_block",
        "toolcall_guard.session_warn", "reasoning_loop.stagnant_exit",
        "reasoning_loop.stagnant_hint", "reasoning_loop.cycle_exit",
        "reasoning_loop.cycle_hint", "acting.loop_guard",
    }
    assert expected <= set(GATE_CODES)
    missing_labels = expected - set(GATE_LABELS)
    assert not missing_labels


# ── 5. 消费点真读取（tool_call_guard）──

def test_tool_call_guard_uses_hub_threshold(monkeypatch, ledger_rows=None):
    """hub 把 exact_dedup 抬到 99 → 原 2 次触发的拦截不再触发。"""
    fake = replace(GateThresholds.from_env(), exact_dedup=99,
                   empty_streak=99, session_warn=999)
    monkeypatch.setattr(tcg, "_gate_thresholds", lambda: fake)

    g = tcg.ToolCallGuard()
    for i in range(5):
        g.record("search", {"q": "x"}, "result-A")
        out = g.check_and_dedup("search", {"q": "x"})
    # 阈值 99：5 次重复都不触发策略提示（原阈值 2 时第 3 次就触发）
    assert all(o is None or "策略提示" not in str(o) for o in [out])


def test_tool_call_guard_falls_back_when_config_broken(monkeypatch):
    """配置层坏了 → 回退模块常量，判定照常。"""
    monkeypatch.setattr(tcg, "_gate_thresholds", lambda: None)
    g = tcg.ToolCallGuard()
    g.record("search", {"q": "x"}, "result-A")
    g.check_and_dedup("search", {"q": "x"})
    out = g.check_and_dedup("search", {"q": "x"})  # 第 3 次 → 原阈值 2 触发
    assert out is not None and "策略提示" in out


# ── 6. acting_middleware._loop_threshold 优先级 ──

def test_loop_threshold_hub_priority(monkeypatch):
    from coapis.agents.acting_middleware import CoApisActingMiddleware

    mw = CoApisActingMiddleware.__new__(CoApisActingMiddleware)

    fake = replace(GateThresholds.from_env(), loop_protection=4)
    monkeypatch.setattr(tcg, "_gate_thresholds", lambda: fake)

    class _Agent:
        _agent_config = None

    assert mw._loop_threshold(_Agent()) == 4  # hub 优先


def test_loop_threshold_running_compat(monkeypatch):
    """hub 未设（0）→ 沿用 running.loop_protection_threshold（兼容旧配置）。"""
    from coapis.agents.acting_middleware import CoApisActingMiddleware

    mw = CoApisActingMiddleware.__new__(CoApisActingMiddleware)
    fake = replace(GateThresholds.from_env(), loop_protection=0)
    monkeypatch.setattr(tcg, "_gate_thresholds", lambda: fake)

    class _Running:
        loop_protection_threshold = 8

    class _Cfg:
        running = _Running()

    class _Agent:
        _agent_config = _Cfg()

    assert mw._loop_threshold(_Agent()) == 8