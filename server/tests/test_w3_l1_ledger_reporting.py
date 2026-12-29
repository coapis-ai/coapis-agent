"""W3 L1 统一台账归集测试：8 个判定点上报 loop_gate 台账，零行为变化。

锁死三件事：
1. 各机制触发时确实调用 write_ledger（purpose=机制闸码，action 语义正确）；
2. 台账写入失败绝不阻断判定流程（helper 全程容错）；
3. 判定返回值与打补丁前一致（行为零变化）。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

SERVER = Path(__file__).resolve().parents[1]
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

from coapis.agents.utils import tool_call_guard as tcg  # noqa: E402
from coapis.agents.utils.tool_call_guard import (  # noqa: E402
    ReasoningLoopDetector,
    ToolCallGuard,
    report_loop_verdict,
)


@pytest.fixture()
def ledger_rows(monkeypatch):
    """拦截 write_ledger，收集调用参数。"""
    rows = []

    def _fake_write(**kwargs):
        rows.append(kwargs)
        return True

    from coapis.decision import ledger_contract

    monkeypatch.setattr(ledger_contract, "write_ledger", _fake_write)
    return rows


# ── helper 自身 ──

def test_helper_never_raises(monkeypatch):
    from coapis.decision import ledger_contract

    def _boom(**kwargs):
        raise RuntimeError("ledger down")

    monkeypatch.setattr(ledger_contract, "write_ledger", _boom)
    assert report_loop_verdict("x.y", action="observe") is None


def test_helper_writes_loop_gate_source(ledger_rows):
    report_loop_verdict("toolcall_guard.test", action="hint", hits=3,
                        detail="t")
    assert len(ledger_rows) == 1
    row = ledger_rows[0]
    assert row["source"] == "loop_gate"
    assert row["purpose"] == "toolcall_guard.test"
    assert row["action"] == "hint"
    assert row["hit_layer"] == "rule"


# ── ToolCallGuard 三个上报点 ──

def test_exact_dedup_reports_block(ledger_rows):
    g = ToolCallGuard()
    g.record("search", {"q": "x"}, "result-A")
    g.check_and_dedup("search", {"q": "x"})  # 首次 re-hit，返回缓存
    out = g.check_and_dedup("search", {"q": "x"})  # 达阈值 → 策略提示
    assert out is not None and "策略提示" in out  # 行为不变
    purposes = [(r["purpose"], r["action"]) for r in ledger_rows]
    assert ("toolcall_guard.exact_dedup", "block") in purposes


def test_session_warn_reports_observe(ledger_rows):
    g = ToolCallGuard()
    for i in range(10):
        g.record("browser", {"i": i}, f"r{i}")
    g.check_and_dedup("browser", {"i": 99})  # total==10 → 观察上报
    purposes = [(r["purpose"], r["action"]) for r in ledger_rows]
    assert ("toolcall_guard.session_warn", "observe") in purposes


def test_no_report_when_not_triggered(ledger_rows):
    g = ToolCallGuard()
    g.record("search", {"q": "x"}, "result-A")
    g.check_and_dedup("search", {"q": "x"})  # 未达阈值
    assert ledger_rows == []  # 未触发不入账，防台账膨胀


# ── ReasoningLoopDetector 四个上报点 ──

def test_stagnant_exit_reports_block(ledger_rows):
    d = ReasoningLoopDetector()
    d._consecutive_noinfo = tcg._REASONING_STAGNANT_EXIT
    out = d.check_and_detect("reasoning text", ["tool_a"])
    assert out == "force_exit"  # 行为不变
    purposes = [(r["purpose"], r["action"]) for r in ledger_rows]
    assert ("reasoning_loop.stagnant_exit", "block") in purposes


def test_stagnant_hint_reports_hint(ledger_rows):
    d = ReasoningLoopDetector()
    d._consecutive_noinfo = tcg._REASONING_STAGNANT_HINT
    out = d.check_and_detect("reasoning text", ["tool_a"])
    assert out == "hint"
    purposes = [(r["purpose"], r["action"]) for r in ledger_rows]
    assert ("reasoning_loop.stagnant_hint", "hint") in purposes


def test_cycle_exit_reports_block(ledger_rows):
    d = ReasoningLoopDetector()
    d._cycle_hits = tcg._REASONING_CYCLE_EXIT_HITS
    out = d.check_and_detect("reasoning text", ["tool_a"])
    assert out == "force_exit"
    purposes = [(r["purpose"], r["action"]) for r in ledger_rows]
    assert ("reasoning_loop.cycle_exit", "block") in purposes


# ── ActingMiddleware._loop_guard 上报点 ──

def test_loop_guard_reports_block(ledger_rows):
    from coapis.agents.acting_middleware import CoApisActingMiddleware

    mw = CoApisActingMiddleware.__new__(CoApisActingMiddleware)  # 绕过重构造
    mw._last_acting_tool = None
    mw._consecutive_same_tool = 0
    agent = None  # _loop_threshold: 无 config → fallback max(5, 15*0.6)=9
    threshold = mw._loop_threshold(agent)
    out = None
    for i in range(threshold):
        out = mw._loop_guard(agent, "search")
    assert out is not None and "循环保护" in out  # 行为不变
    purposes = [(r["purpose"], r["action"]) for r in ledger_rows]
    assert ("acting.loop_guard", "block") in purposes