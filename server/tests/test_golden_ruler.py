#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Golden-ruler safety net for the agentscope kernel migration.

TWO jobs, both OFFLINE (no backend needed, always runnable in CI):

  1. Validate that every recorded baseline sample is well-formed (completed,
     non-empty, has a prompt) -- a corrupted baseline would silently weaken the
     ruler.

  2. Prove the diff logic actually CATCHES the regressions it exists to catch
     (dropped tool call, stream that never completes, new error) and does NOT
     false-positive on LLM non-determinism (text drift is a soft note).

The LIVE replay (re-running prompts against a backend) is replay.py; this file
only guards the ruler itself, so it can never be skipped for lack of a server.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"
SAMPLES_DIR = GOLDEN_DIR / "samples"
sys.path.insert(0, str(GOLDEN_DIR))

import pytest  # noqa: E402

from core import diff, fingerprint  # noqa: E402


# ── helpers to build synthetic event streams ──────────────────────────────

def _text_delta(text, msg_id="m1", seq=0):
    return {"object": "content", "status": "in_progress", "type": "text",
            "text": text, "delta": True, "msg_id": msg_id, "sequence_number": seq}


def _plugin_call(name, status="completed", call_id="c1", seq=0):
    return {"object": "message", "status": status, "type": "plugin_call",
            "role": "assistant", "id": f"msg_{call_id}", "sequence_number": seq,
            "content": [{"object": "content", "type": "data",
                         "data": {"call_id": call_id, "name": name,
                                  "arguments": "{}"}}]}


def _plugin_call_output(name, status="completed", call_id="c1", seq=0):
    return {"object": "message", "status": status, "type": "plugin_call_output",
            "role": "tool", "id": f"msg_{call_id}", "sequence_number": seq,
            "content": [{"object": "content", "type": "data",
                         "data": {"call_id": call_id, "name": name,
                                  "output": "ok"}}]}


def _response_completed(seq=0, **extra):
    ev = {"object": "response", "status": "completed", "sequence_number": seq,
          "id": "resp1", "created_at": 1, "completed_at": 2}
    ev.update(extra)
    return ev


def _tool_stream():
    return [
        _response_completed(seq=0, status="created"),
        _text_delta("thinking...", seq=1),
        _plugin_call("web_search", seq=2),
        _plugin_call_output("web_search", seq=3),
        _text_delta("final answer", seq=4),
        _response_completed(seq=5),
    ]


def _bookkeeping_stream(n_finish=1, n_search=1):
    """A stream calling web_search n_search times + finish_subtask n_finish times.

    Models a real plan-driven run: the business tool (web_search) is stable,
    the bookkeeping count (finish_subtask) varies run to run.
    """
    events = [_response_completed(seq=0, status="created")]
    seq = 1
    for _ in range(n_search):
        events.append(_plugin_call("web_search", seq=seq)); seq += 1
        events.append(_plugin_call_output("web_search", seq=seq)); seq += 1
    for _ in range(n_finish):
        events.append(_plugin_call("finish_subtask", seq=seq)); seq += 1
        events.append(_plugin_call_output("finish_subtask", seq=seq)); seq += 1
    events.append(_response_completed(seq=seq))
    return events


# ── 1. baseline samples must be well-formed ───────────────────────────────

def _sample_paths():
    if not SAMPLES_DIR.exists():
        return []
    return sorted(SAMPLES_DIR.glob("*.json"))


def test_samples_dir_exists():
    assert SAMPLES_DIR.exists(), (
        f"golden samples dir missing: {SAMPLES_DIR}. Record baselines with "
        "server/tests/golden/record.py before relying on the ruler.")


def test_every_sample_is_valid():
    paths = _sample_paths()
    if not paths:
        pytest.skip("no golden samples recorded yet")
    for p in paths:
        data = json.loads(p.read_text(encoding="utf-8"))
        assert data.get("prompt"), f"{p.name}: missing prompt"
        assert data.get("events"), f"{p.name}: no events recorded"
        fp = fingerprint(data["events"])
        assert fp["completed"], (
            f"{p.name}: baseline response never completed -- cannot serve as a "
            "golden reference; re-record it.")
        assert fp["error"] is None, f"{p.name}: baseline has error {fp['error']}"


# ── 2. the ruler must CATCH real regressions ──────────────────────────────

def test_identical_stream_passes():
    base = fingerprint(_tool_stream())
    result = diff(base, fingerprint(_tool_stream()))
    assert result["passed"], result["hard_failures"]


def test_dropped_tool_call_is_caught():
    """The exact silent regression a static import-ratchet cannot see."""
    base = fingerprint(_tool_stream())
    replay = [e for e in _tool_stream()
              if not (e.get("type") == "plugin_call" and e.get("status") == "completed")]
    result = diff(base, fingerprint(replay))
    assert not result["passed"]
    assert any("dropped" in h for h in result["hard_failures"])


def test_never_completing_stream_is_caught():
    base = fingerprint(_tool_stream())
    replay = _tool_stream()[:-1]  # drop the final response completed
    result = diff(base, fingerprint(replay))
    assert not result["passed"]
    assert any("completed" in h for h in result["hard_failures"])


def test_new_error_is_caught():
    base = fingerprint(_tool_stream())
    replay = _tool_stream()[:-1] + [_response_completed(seq=5, status="failed",
                                                         error="boom")]
    result = diff(base, fingerprint(replay))
    assert not result["passed"]
    assert any("error" in h for h in result["hard_failures"])


# ── 3. the ruler must NOT false-positive on non-determinism ───────────────

def test_text_drift_is_soft_not_fatal():
    """LLM wording varies run to run; that alone must not fail the diff."""
    base = fingerprint(_tool_stream())
    replay = [e if e.get("text") != "final answer" else _text_delta("a totally "
              "different phrasing of the answer") for e in _tool_stream()]
    result = diff(base, fingerprint(replay))
    assert result["passed"], result["hard_failures"]  # soft note only
    assert any("text similarity" in s for s in result["soft_notes"])


def test_volatile_fields_do_not_affect_fingerprint():
    """Two runs of the same kernel differ only in ids/timestamps -> identical."""
    a = _tool_stream()
    b = json.loads(json.dumps(a))  # deep copy
    for ev in b:
        ev["sequence_number"] = (ev.get("sequence_number", 0) + 100)
        ev["id"] = "different_id"
        if "msg_id" in ev:
            ev["msg_id"] = "different_msg"
        if isinstance(ev.get("content"), list):
            for blk in ev["content"]:
                if isinstance(blk, dict) and isinstance(blk.get("data"), dict):
                    blk["data"]["call_id"] = "different_call"
    assert fingerprint(a) == fingerprint(b)


# ── 4. bookkeeping tools must NOT be a HARD gate (the 2026-12-21 false-fail) ──

def test_bookkeeping_count_drift_is_soft_not_fatal():
    """finish_subtask x1 vs x4 is non-determinism, NOT a regression.

    This is the exact false-failure seen on 2026-12-21: the tool_mcp baseline
    had finish_subtask x4, a clean replay had x1, and whole-sample tool-list
    equality flagged a HARD 'regression' that was not one.
    """
    base = fingerprint(_bookkeeping_stream(n_finish=1))
    replay = fingerprint(_bookkeeping_stream(n_finish=4))
    result = diff(base, replay)
    assert result["passed"], result["hard_failures"]
    assert any("bookkeeping" in s for s in result["soft_notes"])


def test_business_tool_count_drift_is_soft_not_fatal():
    """web_search x1 vs x3 is non-determinism, not a dropped/added tool."""
    replay = [
        _response_completed(seq=0, status="created"),
        _plugin_call("web_search", seq=1), _plugin_call_output("web_search", seq=2),
        _plugin_call("web_search", seq=3), _plugin_call_output("web_search", seq=4),
        _plugin_call("web_search", seq=5), _plugin_call_output("web_search", seq=6),
        _response_completed(seq=7),
    ]
    result = diff(fingerprint(_tool_stream()), fingerprint(replay))
    assert result["passed"], result["hard_failures"]


def test_extra_business_tool_is_soft_not_fatal():
    """An extra business tool the baseline never called is reported, not failed."""
    replay = _tool_stream() + [
        _plugin_call("read_file", seq=6), _plugin_call_output("read_file", seq=7),
        _response_completed(seq=8),
    ]
    result = diff(fingerprint(_tool_stream()), fingerprint(replay))
    assert result["passed"], result["hard_failures"]
    assert any("absent from baseline" in s for s in result["soft_notes"])


def test_bookkeeping_does_not_mask_dropped_business_tool():
    """Bookkeeping noise must not hide a genuinely dropped business tool."""
    base = fingerprint(_bookkeeping_stream(n_finish=2, n_search=1))  # web_search + 2x
    replay = [_response_completed(seq=0, status="created")]  # finish_subtask x3, NO web_search
    seq = 1
    for _ in range(3):
        replay.append(_plugin_call("finish_subtask", seq=seq)); seq += 1
        replay.append(_plugin_call_output("finish_subtask", seq=seq)); seq += 1
    replay.append(_response_completed(seq=seq))
    result = diff(base, fingerprint(replay))
    assert not result["passed"]
    assert any("dropped" in h for h in result["hard_failures"])


def test_bookkeeping_tools_cover_plan_touch_tools():
    """core._BOOKKEEPING_TOOLS must cover react_agent._PLAN_TOUCH_TOOLS.

    Drift guard: if someone adds a new plan tool to the authoritative
    _PLAN_TOUCH_TOOLS set but forgets core._BOOKKEEPING_TOOLS, the new tool
    would silently become a HARD gate and re-introduce the false-failure.
    Parses the source (no heavy import of react_agent).
    """
    import re as _re
    from core import _BOOKKEEPING_TOOLS
    src_path = (Path(__file__).resolve().parent.parent
                / "coapis" / "agents" / "react_agent.py")
    src = src_path.read_text(encoding="utf-8")
    m = _re.search(r"_PLAN_TOUCH_TOOLS[^=]*=\s*frozenset\(\s*\{(.*?)\}\s*,?\s*\)",
                   src, _re.S)
    assert m, "could not locate _PLAN_TOUCH_TOOLS in react_agent.py"
    plan_tools = set(_re.findall(r'"([a-z_]+)"', m.group(1)))
    assert plan_tools, "parsed an empty _PLAN_TOUCH_TOOLS set"
    missing = plan_tools - set(_BOOKKEEPING_TOOLS)
    assert not missing, (
        f"core._BOOKKEEPING_TOOLS is missing plan tool(s) {sorted(missing)}; "
        "keep it in sync with react_agent._PLAN_TOUCH_TOOLS so new plan tools "
        "do not silently become HARD gates.")