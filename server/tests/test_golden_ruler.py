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
    assert any("tool calls differ" in h for h in result["hard_failures"])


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