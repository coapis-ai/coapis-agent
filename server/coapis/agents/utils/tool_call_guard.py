# -*- coding: utf-8 -*-
# Copyright 2026 蜜蜂 & CoApis Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Tool call guard — programmatic dedup and rate limiting.

Replaces the prompt-only "反循环铁律" in AGENTS.md with actual
programmatic enforcement. Three layers of protection:

1. Exact dedup: same tool + same params → return cached result
2. Empty-result block: consecutive empty/no-output results → hard block
3. Session stats: track per-tool call counts for diagnostics

Note: reasoning-level loops (same reasoning pattern, different params)
are handled by ReasoningLoopDetector, not here.
"""

from __future__ import annotations

import hashlib
import json
import os
import logging
import threading
from collections import defaultdict
from typing import Any

logger = logging.getLogger(__name__)

# ── Thresholds ──
_EXACT_DEDUP_THRESHOLD = 2    # Same call this many times → inject warning
_EMPTY_RESULT_BLOCK = 2       # Consecutive empty results → hard block
_SESSION_WARN = 10            # Same tool this many times per session → warn


class ToolCallGuard:
    """Per-session tool call guard for dedup and rate limiting.

    Thread-safe: uses a lock for all state mutations.
    Lifecycle: one instance per session (created in CoApisAgent.__init__).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # (tool_name, params_hash) → cached result string
        self._result_cache: dict[str, str] = {}
        # tool_name → list of params_hash (in call order)
        self._call_history: dict[str, list[str]] = defaultdict(list)
        # tool_name → total call count
        self._call_counts: dict[str, int] = defaultdict(int)
        # (tool_name, params_hash) → number of times check_and_dedup returned cached
        self._dedup_hits: dict[str, int] = defaultdict(int)
        # consecutive empty-result tracking
        self._consecutive_empty: int = 0

    @staticmethod
    def _params_hash(params: dict[str, Any] | None) -> str:
        """Stable hash of tool parameters."""
        try:
            raw = json.dumps(params or {}, sort_keys=True, default=str)[:2048]
        except Exception:
            raw = str(params)[:2048]
        return hashlib.md5(raw.encode()).hexdigest()[:16]

    def check_and_dedup(
        self,
        tool_name: str,
        params: dict[str, Any] | None,
    ) -> str | None:
        """Check if this call should be short-circuited.

        Returns:
            None → proceed with normal tool execution.
            str  → return this cached/hint result directly (skip execution).
        """
        ph = self._params_hash(params)
        call_key = f"{tool_name}:{ph}"

        th = _gate_thresholds()
        t_exact = getattr(th, "exact_dedup", _EXACT_DEDUP_THRESHOLD)
        t_empty = getattr(th, "empty_streak", _EMPTY_RESULT_BLOCK)
        t_session = getattr(th, "session_warn", _SESSION_WARN)

        with self._lock:
            # ── Layer 1: Exact dedup ──
            if call_key in self._result_cache:
                self._dedup_hits[call_key] += 1
                hit_count = self._dedup_hits[call_key]
                if hit_count >= t_exact:
                    cached = self._result_cache[call_key]
                    logger.info(
                        "ToolCallGuard: exact dedup hit for %s "
                        "(hit %d times with same params)",
                        tool_name, hit_count,
                    )
                    report_loop_verdict(
                        "toolcall_guard.exact_dedup",
                        action="block",
                        hits=hit_count,
                        detail=tool_name,
                    )
                    return (
                        f"[策略提示] 检测到您已用完全相同的参数调用过工具 '{tool_name}' {hit_count + 1} 次，"
                        f"结果不会发生变化。为避免无效循环，建议您：\n"
                        f"1. 调整输入参数或查询条件；\n"
                        f"2. 尝试使用其他相关工具或替代方法；\n"
                        f"3. 检查前置步骤的数据是否已更新或存在错误。\n\n"
                        f"上次结果（截断）:\n{cached[:800]}"
                    )
                # First re-hit: return cached but don't block
                return self._result_cache[call_key]

            # ── Layer 2: Empty-result hard block ──
            if self._consecutive_empty >= t_empty:
                logger.warning(
                    "ToolCallGuard: empty-result BLOCK for %s "
                    "(%d consecutive empty results)",
                    tool_name, self._consecutive_empty,
                )
                report_loop_verdict(
                    "toolcall_guard.empty_block",
                    action="block",
                    hits=self._consecutive_empty,
                    detail=tool_name,
                )
                return (
                    f"[策略阻断] 工具 '{tool_name}' 已连续 {self._consecutive_empty} 次返回空结果或无输出，"
                    f"已触发防循环保护。建议：\n"
                    f"1. 停止调用此工具；\n"
                    f"2. 基于已有信息给出结论，或尝试其他相关工具和思路；\n"
                    f"3. 检查前置步骤的数据是否正确获取。"
                )

            # ── Layer 4: Session-level count warning (non-blocking) ──
            total = self._call_counts[tool_name]
            if total == t_session:
                logger.info(
                    "ToolCallGuard: session-level warning for %s "
                    "(%d total calls)",
                    tool_name, total,
                )
                report_loop_verdict(
                    "toolcall_guard.session_warn",
                    action="observe",
                    hits=total,
                    detail=tool_name,
                )
                # Don't block, just log — the hint will be in the next
                # system prompt rebuild if needed

        return None  # proceed normally

    def record(
        self,
        tool_name: str,
        params: dict[str, Any] | None,
        result_text: str,
    ) -> None:
        """Record a completed tool call result for future dedup.

        Also tracks consecutive empty results for early loop detection.

        Args:
            tool_name: Name of the tool.
            params: Parameters passed to the tool.
            result_text: Text result (will be truncated for cache).
        """
        ph = self._params_hash(params)
        call_key = f"{tool_name}:{ph}"

        with self._lock:
            self._call_counts[tool_name] += 1
            self._call_history[tool_name].append(ph)
            # Cache truncated result (max 2KB)
            if result_text:
                self._result_cache[call_key] = result_text[:2048]

            # Track consecutive empty results
            is_empty = not result_text or not result_text.strip()
            is_no_output = (
                "no output" in result_text.lower()
                if result_text else False
            )
            if is_empty or is_no_output:
                self._consecutive_empty += 1
            else:
                self._consecutive_empty = 0

    def get_stats(self) -> dict[str, int]:
        """Return per-tool call counts for diagnostics."""
        with self._lock:
            return dict(self._call_counts)

    def reset(self) -> None:
        """Reset all state (for testing or new session)."""
        with self._lock:
            self._result_cache.clear()
            self._call_history.clear()
            self._call_counts.clear()
            self._dedup_hits.clear()
            self._consecutive_empty = 0


# ── Reasoning Loop Detector ──
# Progress-aware stuck-loop monitor.
#
# History: the original detector fingerprinted only the first 500 chars of
# *text* blocks plus sorted tool names. Since agentscope 2.x carries model
# reasoning in a separate ``ThinkingBlock`` type, the fingerprint was blind
# to thinking content (reasoning_text was effectively empty), degenerating
# into a tool-name sequence counter: legitimate alternating tool rhythms
# (grep -> read -> grep -> read) tripped the blind A-B-A-B oscillation
# force-exit after 4 iterations, and long same-tool runs tripped the
# "identical reasoning" exit regardless of what the calls actually did.
#
# The replacement requires BOTH repetition AND absence of progress before
# escalating; pure surface similarity is log-only.

_REASONING_STAGNANT_HINT = 6     # consecutive no-progress tool calls -> hint
_REASONING_STAGNANT_EXIT = 10    # consecutive no-progress tool calls -> force_exit
_REASONING_CYCLE_HINT_HITS = 2   # no-progress repeat cycles -> hint
_REASONING_CYCLE_EXIT_HITS = 4   # no-progress repeat cycles -> force_exit
_RESULT_WINDOW = 8               # rolling window for the "new info" judgement
_CYCLE_LOOKBACK = 6              # kept (tool, params) entries for cycle check
_SURFACE_LOG_AT = 5              # pure-similarity streak: log only, never act


class ReasoningLoopDetector:
    """Progress-aware stuck-loop monitor (one instance per session).

    Two feeds, interleaved by the ReAct loop:

    * ``observe_result(tool_name, params, result_text)`` after every tool
      execution — the progress signal. A result counts as *no progress*
      when it is empty, says "no output", or repeats a result hash already
      inside the rolling window (the call added no new information).
    * ``check_and_detect(reasoning_content, tool_names)`` at the top of
      every reasoning iteration — the surface fingerprint, kept for
      diagnostics and for the ``_consecutive_same`` attribute only.

    Escalation (verdict contract unchanged: ``None`` / ``"hint"`` /
    ``"force_exit"``):

    * stagnation — ``_REASONING_STAGNANT_HINT`` / ``_EXIT`` consecutive
      no-progress tool calls;
    * cycling — the same ``(tool, params)`` pair repeats with period 2 or 3
      while nothing inside the repeated span produced new information;
    * exact same-params repeats stay with :class:`ToolCallGuard` dedup, and
      pure reasoning-text similarity is demoted to a log line. The old
      blind A-B-A-B oscillation force-exit is gone.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._total_iterations: int = 0
        # surface fingerprint bookkeeping (diagnostics only)
        self._last_reasoning_hash: str = ""
        self._consecutive_same: int = 0
        self._recent_hashes: list[str] = []
        # progress signal
        self._result_hashes: list[str] = []
        self._hash_counts: dict[str, int] = {}
        self._consecutive_noinfo: int = 0
        self._recent_calls: list[tuple[str, str, bool]] = []
        self._cycle_hits: int = 0

    @staticmethod
    def _params_hash(params: Any) -> str:
        """Stable hash of tool parameters (same recipe as ToolCallGuard)."""
        try:
            raw = json.dumps(params or {}, sort_keys=True, default=str)[:2048]
        except Exception:
            raw = str(params)[:2048]
        return hashlib.md5(raw.encode()).hexdigest()[:16]

    @staticmethod
    def _compute_reasoning_hash(reasoning_content: str, tool_names: list[str]) -> str:
        """Surface fingerprint: reasoning head + sorted tool names."""
        text_part = reasoning_content[:500] if reasoning_content else ""
        tools_part = ",".join(sorted(tool_names)) if tool_names else ""
        combined = f"{text_part}|||{tools_part}"
        return hashlib.md5(combined.encode()).hexdigest()[:16]

    def observe_result(
        self,
        tool_name: str,
        params: Any,
        result_text: str,
    ) -> None:
        """Record one executed tool call — the progress signal.

        Never raises into the caller's control flow by contract; callers
        wrap it in their own try/except anyway.
        """
        rh = hashlib.md5((result_text or "")[:2048].encode()).hexdigest()[:16]
        text_lower = (result_text or "").lower()
        empty = not (result_text or "").strip() or "no output" in text_lower
        with self._lock:
            no_progress = empty or rh in self._hash_counts
            self._result_hashes.append(rh)
            self._hash_counts[rh] = self._hash_counts.get(rh, 0) + 1
            while len(self._result_hashes) > _RESULT_WINDOW:
                old = self._result_hashes.pop(0)
                self._hash_counts[old] -= 1
                if self._hash_counts[old] <= 0:
                    del self._hash_counts[old]
            self._consecutive_noinfo = (
                self._consecutive_noinfo + 1 if no_progress else 0
            )
            self._recent_calls.append(
                (tool_name, self._params_hash(params), no_progress),
            )
            if len(self._recent_calls) > _CYCLE_LOOKBACK:
                self._recent_calls = self._recent_calls[-_CYCLE_LOOKBACK:]
            # Cycle check: period 2 or 3, span entirely without new info.
            # Cumulative: +1 per confirming observation, reset on break.
            _cycle_confirmed = False
            n = len(self._recent_calls)
            for period in (2, 3):
                if n >= 2 * period:
                    span = self._recent_calls[-2 * period:]
                    tail = [c[:2] for c in span[period:]]
                    head = [c[:2] for c in span[:period]]
                    if tail == head and all(c[2] for c in span):
                        _cycle_confirmed = True
                        break
            self._cycle_hits = (
                self._cycle_hits + 1 if _cycle_confirmed else 0
            )

    def check_and_detect(
        self,
        reasoning_content: str,
        tool_names: list[str],
    ) -> str | None:
        """Check for a stuck loop; verdict contract unchanged.

        Returns:
            None → proceed normally; "hint" → nudge; "force_exit" →
            force text-only mode (tool_choice="none").
        """
        th = _gate_thresholds()
        t_stag_hint = getattr(th, "stagnation_similarity", _REASONING_STAGNANT_HINT)
        t_stag_exit = getattr(th, "stagnation_force_exit", _REASONING_STAGNANT_EXIT)
        t_cycle_hint = getattr(th, "cycle_hint", _REASONING_CYCLE_HINT_HITS)
        t_cycle_exit = getattr(th, "cycle_exit", _REASONING_CYCLE_EXIT_HITS)
        rhash = self._compute_reasoning_hash(reasoning_content, tool_names)
        with self._lock:
            self._total_iterations += 1
            self._recent_hashes.append(rhash)
            if len(self._recent_hashes) > 5:
                self._recent_hashes = self._recent_hashes[-5:]
            if rhash == self._last_reasoning_hash:
                self._consecutive_same += 1
            else:
                self._consecutive_same = 0
                self._last_reasoning_hash = rhash
            if (
                self._consecutive_same >= _SURFACE_LOG_AT
                and (self._consecutive_same - _SURFACE_LOG_AT) % 5 == 0
            ):
                logger.info(
                    "ReasoningLoopDetector: surface similarity streak %d "
                    "(log-only; no-progress gate not met)",
                    self._consecutive_same,
                )

            if self._consecutive_noinfo >= t_stag_exit:
                logger.warning(
                    "ReasoningLoopDetector: stagnation FORCE EXIT — %d "
                    "consecutive no-progress tool calls",
                    self._consecutive_noinfo,
                )
                report_loop_verdict(
                    "reasoning_loop.stagnant_exit",
                    action="block",
                    hits=self._consecutive_noinfo,
                )
                return "force_exit"
            if self._consecutive_noinfo >= t_stag_hint:
                logger.info(
                    "ReasoningLoopDetector: stagnation hint — %d "
                    "consecutive no-progress tool calls",
                    self._consecutive_noinfo,
                )
                report_loop_verdict(
                    "reasoning_loop.stagnant_hint",
                    action="hint",
                    hits=self._consecutive_noinfo,
                )
                return "hint"
            if self._cycle_hits >= t_cycle_exit:
                logger.warning(
                    "ReasoningLoopDetector: no-progress cycle FORCE EXIT "
                    "(%d cycle hits)",
                    self._cycle_hits,
                )
                report_loop_verdict(
                    "reasoning_loop.cycle_exit",
                    action="block",
                    hits=self._cycle_hits,
                )
                return "force_exit"
            if self._cycle_hits >= t_cycle_hint:
                logger.info(
                    "ReasoningLoopDetector: no-progress cycle hint "
                    "(%d cycle hits)",
                    self._cycle_hits,
                )
                report_loop_verdict(
                    "reasoning_loop.cycle_hint",
                    action="hint",
                    hits=self._cycle_hits,
                )
                return "hint"
        return None

    def reset(self) -> None:
        """Reset all state."""
        with self._lock:
            self._last_reasoning_hash = ""
            self._consecutive_same = 0
            self._recent_hashes.clear()
            self._total_iterations = 0
            self._result_hashes.clear()
            self._hash_counts.clear()
            self._consecutive_noinfo = 0
            self._recent_calls.clear()
            self._cycle_hits = 0


# Deprecated aliases (kept so existing imports / the D9 threshold-parity
# test keep working): the old similarity-streak knobs now map onto the
# stagnation (no-progress) thresholds, their semantic successor.
_REASONING_SIMILAR_THRESHOLD = _REASONING_STAGNANT_HINT
_REASONING_FORCE_EXIT = _REASONING_STAGNANT_EXIT


def _gate_thresholds():
    """L2 阈值归一：返回 GateThresholds 生效值（hub > env > 默认）。

    拿不到（导入失败/配置坏了）返回 None，调用方回退模块常量——
    配置层永远不许阻断判定主流程。"""
    try:
        from coapis.agents.loop_gates import GateThresholds
        from coapis.decision.config import get_hub_config
        return GateThresholds.effective(get_hub_config())
    except Exception:
        return None

def report_loop_verdict(
    gate: str,
    *,
    action: str = "observe",
    hits: int = 0,
    detail: str = "",
) -> None:
    """L1 统一台账归集：各计数机制的判定统一上报 loop_gate 台账。

    观察归一、行为零变化：全程 try/except，永不阻断判定流程；
    身份字段从 session ContextVar 取，取不到留空（由 ledger_contract
    的 resolve_ids 负责补齐）。与 LoopGateChain._write_ledger 同口径。
    """
    try:
        try:
            from decision import ledger_contract as _ledger
        except ImportError:
            from coapis.decision import ledger_contract as _ledger
        try:
            from config.session_context import (
                get_current_session_id as _sid,
                get_current_user_id as _uid,
                get_current_agent_id as _aid,
                get_current_chat_id as _cid,
            )
        except ImportError:
            from coapis.config.session_context import (
                get_current_session_id as _sid,
                get_current_user_id as _uid,
                get_current_agent_id as _aid,
                get_current_chat_id as _cid,
            )
        _ledger.write_ledger(
            source="loop_gate",
            purpose=gate,
            action=action,
            hit_layer="rule",
            reason=f"[{gate}] {detail}".strip(),
            user_id=_uid() or "",
            agent_id=_aid() or "",
            session_id=_sid() or "",
            chat_id=_cid() or "",
            zero_reason_hint="" if hits else "no_gate_hit",
        )
    except Exception:  # 台账永不阻断主流程（与 LoopGateChain 同口径）
        pass
