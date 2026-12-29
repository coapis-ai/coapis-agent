# -*- coding: utf-8 -*-
"""Progress-aware loop monitor — false-positive & true-loop regression tests.

The old ReasoningLoopDetector fingerprinted only text blocks (blind to
agentscope 2.x ThinkingBlock) plus sorted tool names, so:
  * any long same-tool run tripped "identical reasoning" force-exit;
  * any alternating tool rhythm (A-B-A-B) tripped a blind oscillation
    force-exit after 4 iterations.
The replacement escalates only when repetition co-occurs with absence of
progress. These tests pin both directions.
"""

from coapis.agents.utils.tool_call_guard import ReasoningLoopDetector


def _run(det, iterations, tools, results, reasoning=""):
    """Feed observe_result + check_and_detect interleaved like the loop."""
    verdicts = []
    for i in range(iterations):
        det.observe_result(tools[i % len(tools)], {"i": i}, results[i])
        verdicts.append(
            det.check_and_detect(reasoning, [tools[i % len(tools)]]),
        )
    return verdicts


def test_alternating_tools_with_new_results_stay_silent():
    """grep->read->grep->read with fresh results = normal work: no verdict."""
    det = ReasoningLoopDetector()
    verdicts = _run(
        det, 12, ["grep", "read_file"],
        [f"fresh-{i}" for i in range(12)],
    )
    assert verdicts == [None] * 12


def test_long_single_tool_run_with_new_results_stay_silent():
    """15 consecutive same-tool calls with distinct results: no force-exit.

    Old behaviour: fingerprint = sorted tool names only (thinking invisible)
    -> 'identical reasoning' x15 -> force_exit. Regression pinned here.
    """
    det = ReasoningLoopDetector()
    verdicts = _run(
        det, 15, ["execute_shell_command"],
        [f"out-{i}" for i in range(15)],
        reasoning="Let me continue investigating the logs.",
    )
    assert verdicts == [None] * 15
    # surface streak built (14 increments after the first differing check),
    # demoted to log-only
    assert det._consecutive_same == 14


def test_identical_boilerplate_reasoning_with_progress_stay_silent():
    """Same reasoning head every iteration but real progress: no verdict."""
    det = ReasoningLoopDetector()
    verdicts = _run(
        det, 20, ["grep", "read_file"],
        [f"fresh-{i}" for i in range(20)],
        reasoning="Continuing the investigation step by step.",
    )
    assert verdicts == [None] * 20


def test_stagnation_empty_results_hint_then_force_exit():
    """Consecutive empty results (varying params) = no progress:
    hint at 6, exit at 10. Pure stagnation, no cycle (params differ)."""
    det = ReasoningLoopDetector()
    verdicts = []
    for i in range(10):
        det.observe_result("grep_file", {"q": f"q{i}"}, "")
        verdicts.append(det.check_and_detect("", ["grep_file"]))
    assert verdicts[:5] == [None] * 5
    assert verdicts[5:9] == ["hint"] * 4
    assert verdicts[9] == "force_exit"


def test_identical_call_repetition_escalates_via_cycle():
    """Same tool+params+empty result repeated = period-1-style cycle:
    cycle hint arrives before the stagnation threshold."""
    det = ReasoningLoopDetector()
    verdicts = []
    noinfo_at_first = None
    for _ in range(8):
        det.observe_result("grep_file", {"q": "x"}, "")
        v = det.check_and_detect("", ["grep_file"])
        verdicts.append(v)
        if v and noinfo_at_first is None:
            noinfo_at_first = det._consecutive_noinfo
    assert verdicts[:4] == [None] * 4
    assert verdicts[4] == "hint"
    assert noinfo_at_first < 6


def test_stagnation_repeated_identical_results_escalates():
    """Same result repeated: first occurrence is new, repeats are not."""
    det = ReasoningLoopDetector()
    verdicts = []
    for _ in range(11):
        det.observe_result("status_check", {}, "still pending")
        verdicts.append(det.check_and_detect("", ["status_check"]))
    # call 1 new -> noinfo=0; calls 2..7 noinfo=1..6 -> hint at call 7
    assert verdicts[6] == "hint"
    # noinfo reaches 10 at call 11 -> force_exit
    assert verdicts[10] == "force_exit"


def test_no_progress_cycle_escalates_via_cycle_hits():
    """A-B repeating pair with identical failing results: cycle hint
    arrives before the stagnation threshold (cycle-driven, not coincidence).
    """
    det = ReasoningLoopDetector()
    verdicts = []
    noinfo_at_first_verdict = None
    for i in range(12):
        tool = ["shell_a", "shell_b"][i % 2]
        det.observe_result(tool, {"cmd": tool}, f"err-{tool}")
        v = det.check_and_detect("", [tool])
        verdicts.append(v)
        if v and noinfo_at_first_verdict is None:
            noinfo_at_first_verdict = det._consecutive_noinfo
    first = next(v for v in verdicts if v)
    assert first == "hint"
    assert noinfo_at_first_verdict < 6, "first verdict must be cycle-driven"
    assert "force_exit" in verdicts


def test_surface_streak_never_forces_exit():
    """Pure similarity (same reasoning+tool) with fresh results: log-only."""
    det = ReasoningLoopDetector()
    verdicts = _run(
        det, 25, ["read_file"], [f"r-{i}" for i in range(25)],
        reasoning="Same opening sentence every single iteration.",
    )
    assert verdicts == [None] * 25
    assert det._consecutive_same == 24


def test_reset_clears_progress_and_surface_state():
    det = ReasoningLoopDetector()
    for _ in range(10):
        det.observe_result("grep_file", {}, "")
    det.check_and_detect("same", ["grep_file"])
    det.reset()
    assert det._consecutive_noinfo == 0
    assert det._consecutive_same == 0
    assert det._cycle_hits == 0
    assert det._hash_counts == {}
    assert det._recent_calls == []


def test_react_extraction_includes_thinking_blocks():
    """The reasoning fingerprint must see ThinkingBlock, not just text."""
    import inspect
    from coapis.agents import react_agent as ra
    src = inspect.getsource(ra)
    assert 'get_content_blocks(["text", "thinking"])' in src