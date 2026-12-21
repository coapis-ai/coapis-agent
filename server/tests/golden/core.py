#!/usr/bin/env python3
"""Normalization + diff core for the CoApis golden-sample ruler.

The agentscope kernel migration (vendored v1 ReActAgent -> 2.x native) is the
highest-risk change in the codebase. This module is the *dynamic* safety net:
it turns a raw SSE event stream into a stable fingerprint, and diffs a replay
fingerprint against a recorded baseline.

Design principle -- split HARD signals from SOFT signals:

  HARD (a mismatch = real regression = fail):
    * the response must reach status=completed
    * the ordered set of tool calls must match (a dropped/extra tool call is
      exactly the kind of silent regression a static import-ratchet misses)
    * an error present in the replay but not the baseline

  SOFT (a mismatch = report, but do NOT fail):
    * aggregated answer text similarity (LLM wording varies run to run)
    * message-type skeleton differences (reasoning text is non-deterministic)

Volatile fields (ids, sequence numbers, timestamps, chat/session ids, usage)
are stripped before comparison so two runs of the SAME kernel look identical.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any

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

    # HARD: tool-call set must match when the baseline used tools
    base_tools = list(base_fp.get("tool_calls") or [])
    replay_tools = list(replay_fp.get("tool_calls") or [])
    if base_tools:
        if base_tools != replay_tools:
            hard.append(
                f"tool calls differ: baseline={base_tools} replay={replay_tools}"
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