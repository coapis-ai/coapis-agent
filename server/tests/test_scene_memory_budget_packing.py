# -*- coding: utf-8 -*-
"""场景共享经验层「按预算装箱」回归 —— 防止"场景层永远进不了系统提示"复发。

根因（2027-01-01 dev 实测坐实）：注入侧对场景层是**全有或全无** —— 用户级记忆
加上整个场景体一旦超过 core 配额（``MemoryQuota.get_injection_limit("core")``
= 2000 token），整层直接丢弃。而进化侧的存储上限是 ``SCENE_MEMORY_MAX_TOKENS``
= 4000 token，恰好是配额的 2 倍；修剪器又只在超过 4000 时才动手、且按整轮丢。
于是场景体一旦长到 2000~4000 之间，就永远塞不进 2000 的配额，修剪器也永远不会
把它削到塞得进的水平 —— 共享层进入死区：进化引擎照常轮转，注入侧一条不进。

实测样本：场景 zhishikui 3 天触发 10 次容量修剪、注入侧日志 0 次命中；4 个场景
注入 token 落在 2119~3166，全部越过 2000 阈值。

修法：``pack_scene_within_budget`` 按预算装箱 —— 从最新一轮往回取，整轮塞得下就
整轮取（保留 ``### 时间戳`` 轮头），塞不下就拆成条目从最新往下填。用户级记忆仍
然优先：场景层只能拿到 core 配额减去用户记忆后的余额。
"""
from __future__ import annotations

import inspect

from coapis.evolution.dual_layer_evolution import SCENE_MEMORY_MAX_TOKENS
from coapis.foundation.memory_injector import (
    SCENE_MEMORY_HEADER,
    MemoryInjector,
    pack_scene_within_budget,
    split_scene_rounds,
)
from coapis.foundation.memory_quota import MemoryQuota

_INJECTOR = MemoryInjector()
_COUNT = _INJECTOR._count_tokens
_CORE_LIMIT = MemoryQuota().get_injection_limit("core")


def _round(ts: str, entries: list[str]) -> str:
    """造一轮进化记录，形状与 ``_build_evolution_content`` 产出一致。"""
    lines = ["### " + ts, ""]
    for entry in entries:
        lines.append("- " + entry)
        lines.append("  - 来源: llm_extraction")
        lines.append("  - 置信度: 0.70")
    return "\n".join(lines)


def _body(*rounds: str) -> str:
    return "\n\n".join(rounds) + "\n"


def _pack(body: str, budget: int):
    return pack_scene_within_budget(body, budget, _COUNT)


def _big_body(rounds: int = 8, per_round: int = 4, pad: int = 120) -> str:
    """造一个远超 core 配额、但远低于存储上限的场景体（即死区样本）。"""
    return _body(*[
        _round(
            "2026-01-%02d 00:00" % day,
            ["MARK%02d-%02d-%s" % (day, item, "z" * pad) for item in range(per_round)],
        )
        for day in range(1, rounds + 1)
    ])


# ── 死区前提 ──


def test_dead_zone_precondition_holds():
    """存储上限是 core 配额的 2 倍，所以"存得下"不等于"塞得进"。"""
    assert _CORE_LIMIT == 2000
    assert SCENE_MEMORY_MAX_TOKENS == 4000
    assert SCENE_MEMORY_MAX_TOKENS > _CORE_LIMIT


# ── 核心回归 ──


def test_small_scene_injects_whole_unchanged():
    """场景体塞得下时行为不变：整层注入、轮头保留、不超配额。"""
    body = _body(_round("2026-01-01 00:00", ["alpha", "beta"]))
    text, selected, total, full = _pack(body, _CORE_LIMIT)
    assert selected == total == 2
    assert text.startswith(SCENE_MEMORY_HEADER + "\n")
    assert "### 2026-01-01 00:00" in text
    assert "- alpha" in text
    assert "- beta" in text
    assert _COUNT(text) <= _CORE_LIMIT


def test_oversized_scene_still_injects_newest():
    """核心回归：场景体超过配额时，旧行为整层丢弃，新行为必须仍注入最新条目。"""
    body = _big_body()
    assert _COUNT(body) > _CORE_LIMIT, "样本必须真的超配额，否则测不到死区"

    # 模拟用户级记忆已占用 1200 token：场景层只剩 800 可用
    remaining = _CORE_LIMIT - 1200
    text, selected, total, full = _pack(body, remaining)

    assert selected > 0, "超配额的场景层不应再被整层丢弃"
    assert selected < total
    assert _COUNT(text) <= remaining
    assert "MARK08-" in text, "必须优先保留最新一轮"
    assert "MARK01-" not in text


def test_user_memory_keeps_priority():
    """FP-3 守卫：场景层只能吃 core 配额减去用户记忆后的余额。"""
    base = "user profile " * 200
    assert _COUNT(base) > _CORE_LIMIT // 2, "样本要真的吃掉大半配额"
    body = _big_body()
    remaining = max(0, _CORE_LIMIT - _COUNT(base))
    text, selected, total, full = _pack(body, remaining)
    assert _COUNT(base) + _COUNT(text) <= _CORE_LIMIT


def test_growing_user_memory_shrinks_selection():
    """用户记忆越长，场景层可选条目单调不增；吃满配额才归零，而非提前整层消失。"""
    body = _big_body()
    counts = []
    for base_chars in (0, 300, 900, 1800, 2800, 3000):
        remaining = max(0, _CORE_LIMIT - _COUNT("u" * base_chars))
        _, selected, _, _ = _pack(body, remaining)
        counts.append(selected)
    assert counts == sorted(counts, reverse=True), counts
    assert counts[0] > 0, "配额全给场景层时必须能注入"
    assert counts[-1] == 0, "用户记忆吃满配额时才允许归零"


# ── 装箱语义 ──


def test_selection_never_exceeds_budget():
    body = _big_body(rounds=7, per_round=3, pad=80)
    for budget in (0, 1, 50, 200, 800, 1500, 2000, 5000):
        text, selected, total, full = _pack(body, budget)
        if text:
            assert _COUNT(text) <= budget, "budget=%d 实测 %d" % (budget, _COUNT(text))
        assert 0 <= selected <= total


def test_newest_entries_preferred_and_chronological_order_kept():
    body = _big_body(rounds=6, per_round=2, pad=200)
    text, selected, total, full = _pack(body, 400)
    assert 0 < selected < total
    assert "MARK06-" in text, "最新一轮必须入选"
    hits = [day for day in range(1, 7) if ("MARK%02d-" % day) in text]
    positions = [text.index("MARK%02d-" % day) for day in hits]
    assert positions == sorted(positions), "入选条目必须保持原始时间顺序"


def test_partial_round_keeps_its_timestamp_header():
    """一轮塞不下时拆条目，但被取用的条目必须仍带着它那一轮的 ### 时间戳。"""
    one_round = _round(
        "2026-06-01 09:00",
        ["MARKA-%s" % ("z" * 200), "MARKB-%s" % ("z" * 200), "MARKC-%s" % ("z" * 200)],
    )
    text, selected, total, full = _pack(one_round, 200)
    assert total == 3
    assert 0 < selected < 3, "应当只取最新的一部分条目"
    assert "MARKC" in text
    assert "MARKA" not in text
    assert "### 2026-06-01 09:00" in text, "部分取用也要保留轮头"


def test_trimmed_body_without_round_headers_still_packs():
    """修剪器削掉轮头后留下扁平条目列表，装箱必须照样工作。"""
    flat = "\n".join(
        line
        for index in range(6)
        for line in (
            "- MARK%d-%s" % (index, "z" * 100),
            "  - 来源: llm_extraction",
            "  - 置信度: 0.70",
        )
    )
    assert "### " not in flat, "样本要模拟修剪后的无轮头形态"
    text, selected, total, full = _pack(flat, 300)
    assert total == 6
    assert 0 < selected < 6
    assert "MARK5" in text


# ── 边界与退化输入 ──


def test_empty_body_returns_empty():
    assert _pack("", 2000) == ("", 0, 0, "")
    assert _pack("   \n\n  ", 2000) == ("", 0, 0, "")


def test_non_positive_budget_returns_empty():
    body = _body(_round("2026-01-01 00:00", ["alpha"]))
    assert _pack(body, 0) == ("", 0, 0, "")
    assert _pack(body, -5) == ("", 0, 0, "")


def test_budget_below_one_entry_reports_full_size():
    body = _body(_round("2026-01-01 00:00", ["MARK-%s" % ("z" * 200)]))
    text, selected, total, full = _pack(body, 5)
    assert text == ""
    assert selected == 0
    assert total == 1, "连最新一条都塞不下时也要报出总条目数"
    assert full.startswith(SCENE_MEMORY_HEADER + "\n")
    assert "MARK-" in full


def test_full_block_text_wraps_the_whole_body():
    body = _body(_round("2026-01-01 00:00", ["alpha", "beta"]))
    text, selected, total, full = _pack(body, 10)
    assert text == ""
    assert full.startswith(SCENE_MEMORY_HEADER + "\n")
    assert "### 2026-01-01 00:00" in full
    assert "- alpha" in full
    assert "- beta" in full


def test_split_scene_rounds_drops_preamble_and_entryless_rounds():
    body = (
        "preamble that should not be injected\n\n"
        "### 2026-01-01 00:00\n\n- alpha\n  - 来源: x\n\n"
        "### 2026-02-01 00:00\n\n(no entries here)\n"
    )
    rounds = split_scene_rounds(body)
    assert len(rounds) == 1, "无条目的轮次应被丢弃"
    assert not any("preamble" in line for r in rounds for line in r), "前言应被丢弃"


# ── 接线守卫 ──


def test_wiring_sys_prompt_uses_budget_packing():
    """``_build_sys_prompt`` 必须走装箱，不得回退成全有或全无。"""
    from coapis.agents.agent_business import CoApisBusinessMixin

    source = inspect.getsource(CoApisBusinessMixin._build_sys_prompt)
    assert "pack_scene_within_budget(" in source
    assert "_base_tokens + _scene_tokens <= _core_limit" not in source
    # 两条日志锚点保留，便于线上按关键字核对注入行为
    assert "scene layer injected" in source
    assert "scene layer skipped" in source