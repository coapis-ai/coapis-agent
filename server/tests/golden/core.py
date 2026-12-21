#!/usr/bin/env python3
"""Normalization + diff core for the CoApis golden-sample ruler.

The agentscope kernel migration (vendored v1 ReActAgent -> 2.x native) is the
highest-risk change in the codebase. This module is the *dynamic* safety net:
it turns a raw SSE event stream into a stable fingerprint, and diffs a replay
fingerprint against a recorded baseline.

Design principle -- split HARD signals from SOFT signals:

  HARD (a mismatch = real regression = fail):
    * the response must reach status=completed
    * every BUSINESS tool the baseline invoked must still be invoked in the
      replay (a *dropped* real tool call is exactly the silent regression a
      static import-ratchet misses). Set-based, so a different count of the
      same tool is non-determinism, not a failure.
    * an error present in the replay but not the baseline

  SOFT (a mismatch = report, but do NOT fail):
    * plan bookkeeping calls (finish_subtask/finish_plan/...) -- count varies
      run to run by design, never a gate
    * extra business tools, and business-tool count/order drift
    * aggregated answer text similarity (LLM wording varies run to run)
    * message-type skeleton differences (reasoning text is non-deterministic)

Volatile fields (ids, sequence numbers, timestamps, chat/session ids, usage)
are stripped before comparison so two runs of the SAME kernel look identical.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any

# Plan-lifecycle / bookkeeping tools. These are CoApis plan-subsystem tools,
# NOT the user's business tools. Their *count* per run is non-deterministic
# (the model may call finish_subtask once or several times, finish_plan may or
# may not fire), so they must NEVER be a HARD gate -- otherwise a kernel switch
# that is behaviourally identical gets failed just because it registered a
# step a different number of times (the exact false-failure seen on 2026-12-21:
# tool_mcp baseline had finish_subtask x4, a clean replay had x1, and the
# whole-sample tool-list equality flagged a HARD "regression" that was not one).
#
# Source of truth for the names: react_agent.py `_PLAN_TOUCH_TOOLS` (the
# authoritative "is this turn doing plan work" set) plus the bookkeeping verbs
# in plan/naming.py. Keep this in sync -- test_golden_ruler.py asserts it.
_BOOKKEEPING_TOOLS = frozenset(
    {
        "create_plan",
        "revise_current_plan",
        "finish_plan",
        "finish_subtask",
        "update_subtask_state",
        "view_subtasks",
        "get_subtask_ids",
    }
)


def split_tools(tool_calls):
    """Partition an ordered tool-call list into (business, bookkeeping)."""
    business = [t for t in tool_calls if t not in _BOOKKEEPING_TOOLS]
    bookkeeping = [t for t in tool_calls if t in _BOOKKEEPING_TOOLS]
    return business, bookkeeping


# Fields that change run-to-run and must never be compared.
_VOLATILE_KEYS = {
    "sequence_number",
    "id",
    "msg_id",
    "call_id",
    "invocation_id",
    "created_at",
    "completed_at",
    "timestamp",
    "usage",
    "chat_id",
    "session_id",
}


def _is_volatile(key: str) -> bool:
    return key in _VOLATILE_KEYS


def strip_volatile(obj: Any) -> Any:
    """Deep-copy *obj* with all volatile fields removed."""
    if isinstance(obj, dict):
        return {k: strip_volatile(v) for k, v in obj.items() if not _is_volatile(k)}
    if isinstance(obj, list):
        return [strip_volatile(v) for v in obj]
    return obj


def _blocks_of(msg: dict) -> list:
    c = msg.get("content")
    return c if isinstance(c, list) else []


def fingerprint(events: list) -> dict:
    """Reduce a raw SSE event list to a stable, comparable fingerprint."""
    fp = {
        "tool_calls": [],       # ordered tool names actually invoked
        "tool_outputs": [],     # ordered tool names that returned
        "message_types": [],    # ordered completed message types (skeleton)
        "all_text": "",         # normalized concatenation of all text deltas
        "completed": False,
        "error": None,
        "event_count": len(events),
    }
    text_parts: list[str] = []

    for ev in events:
        if not isinstance(ev, dict):
            continue
        obj = str(ev.get("object") or ev.get("type") or "unknown")
        etype = str(ev.get("type") or "")
        status = str(ev.get("status") or "")

        # --- text deltas: accumulate normalized text ---
        if obj == "content" and etype == "text":
            t = ev.get("text")
            if isinstance(t, str) and t:
                text_parts.append(t)

        # --- tool calls / outputs (completed message events carry the data) ---
        if obj == "message" and etype == "plugin_call" and status == "completed":
            for blk in _blocks_of(ev):
                if isinstance(blk, dict) and blk.get("type") == "data":
                    name = (blk.get("data") or {}).get("name")
                    if name:
                        fp["tool_calls"].append(str(name))
        if obj == "message" and etype == "plugin_call_output" and status == "completed":
            for blk in _blocks_of(ev):
                if isinstance(blk, dict) and blk.get("type") == "data":
                    name = (blk.get("data") or {}).get("name")
                    if name:
                        fp["tool_outputs"].append(str(name))

        # --- message skeleton (completed messages only) ---
        if obj == "message" and status == "completed" and etype:
            fp["message_types"].append(etype)

        # --- completion + error ---
        if obj == "response" and status == "completed":
            fp["completed"] = True
        if ev.get("error"):
            fp["error"] = str(ev["error"])

    fp["all_text"] = _norm_text("".join(text_parts))
    return fp


_WS = re.compile(r"\s+")


def _norm_text(s: str) -> str:
    """Collapse whitespace and trim, for run-stable text comparison."""
    return _WS.sub(" ", s).strip()


def text_similarity(a: str, b: str) -> float:
    """0..1 similarity between two answer strings (soft signal)."""
    if not a and not b:
        return 1.0
    return SequenceMatcher(None, a or "", b or "").ratio()


def diff(base_fp: dict, replay_fp: dict, *, min_text_similarity: float = 0.0) -> dict:
    """Compare a replay fingerprint against the baseline.

    Returns ``{"passed": bool, "hard_failures": [...], "soft_notes": [...],
    "text_similarity": float}``.

    ``min_text_similarity`` defaults to 0.0 (soft signal never fails the diff);
    raise it only if you want text drift to be a hard gate for a specific sample.
    """
    hard: list[str] = []
    soft: list[str] = []

    # HARD: completion
    if not replay_fp.get("completed"):
        hard.append("replay did not reach response status=completed")

    # HARD: error appeared
    if replay_fp.get("error") and not base_fp.get("error"):
        hard.append(f"replay raised an error: {replay_fp['error']}")

    # HARD: every BUSINESS tool the baseline invoked must still be invoked in
    # the replay ("no dropped tool call"). This is the silent-regression the
    # static import-ratchet cannot see: a kernel switch that stops calling a
    # real tool (web_search, read_file, ...). Comparison is set-based on the
    # business subset, so a different *count* of the same tool (web_search x2
    # vs x3) is non-determinism, not a regression -- it goes to SOFT below.
    base_tools = list(base_fp.get("tool_calls") or [])
    replay_tools = list(replay_fp.get("tool_calls") or [])
    base_business, base_bookkeeping = split_tools(base_tools)
    replay_business, replay_bookkeeping = split_tools(replay_tools)

    if base_business:
        replay_biz_set = set(replay_business)
        missing = [t for t in dict.fromkeys(base_business) if t not in replay_biz_set]
        if missing:
            hard.append(
                f"business tool call(s) dropped in replay: {missing} "
                f"(baseline_business={base_business} replay_business={replay_business})"
            )

    # SOFT: extra business tools the baseline never called (could be a real
    # behaviour change, but also plain non-determinism -- report, do not fail).
    extra_biz = sorted(set(replay_business) - set(base_business))
    if extra_biz:
        soft.append(f"replay invoked business tool(s) absent from baseline: {extra_biz}")

    # SOFT: count/order drift among the business tools that ARE present.
    if base_business != replay_business and not (
        base_business and set(base_business) - set(replay_business)
    ):
        soft.append(
            f"business tool count/order differs: baseline={base_business} "
            f"replay={replay_business}"
        )

    # SOFT: plan bookkeeping calls (count is non-deterministic by design).
    if base_bookkeeping != replay_bookkeeping:
        soft.append(
            f"plan bookkeeping calls differ (non-deterministic): "
            f"baseline={base_bookkeeping} replay={replay_bookkeeping}"
        )

    # SOFT: tool-output set
    if list(base_fp.get("tool_outputs") or []) != list(replay_fp.get("tool_outputs") or []):
        soft.append(
            f"tool outputs differ: baseline={base_fp.get('tool_outputs')} "
            f"replay={replay_fp.get('tool_outputs')}"
        )

    # SOFT: message skeleton
    if base_fp.get("message_types") != replay_fp.get("message_types"):
        soft.append(
            f"message skeleton differs: baseline={base_fp.get('message_types')} "
            f"replay={replay_fp.get('message_types')}"
        )

    # SOFT: text similarity
    sim = text_similarity(base_fp.get("all_text", ""), replay_fp.get("all_text", ""))
    if sim < 1.0:
        soft.append(f"answer text similarity={sim:.3f}")
    if min_text_similarity and sim < min_text_similarity:
        hard.append(
            f"answer text similarity {sim:.3f} < required {min_text_similarity}"
        )

    return {
        "passed": not hard,
        "hard_failures": hard,
        "soft_notes": soft,
        "text_similarity": round(sim, 4),
    }