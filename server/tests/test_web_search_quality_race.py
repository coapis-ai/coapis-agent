# -*- coding: utf-8 -*-
"""质量竞速回归锁（2026-12-24 补丁）。

背景（实测取证）：用户问"今天有哪些热点"，拿到的是百度直连的 SEO 跳转页
（摘要全空）——旧"先非空即赢"竞速里它先回来直接获胜，稍晚归来的带摘要
searxng 结果被取消，模型只能回答"当日汇总未被搜索引擎收录"。本文件锁住
新契约：

1. 首个非空结果后在宽限窗（_QUALITY_GRACE_SECONDS）内继续收集，按质量分
   （摘要覆盖率 + 条数 + searxng 加成）择优，而非先到先得。
2. 空摘要结果不再压过带摘要结果。
3. 全空 → 仍走"所有搜索后端均无结果"错误路径（与旧行为一致）。
4. 单后端路径不受影响。

所有被测符号均 grep 实测存在（web_search.py 2026-12-24 质量竞速版）。
"""
from __future__ import annotations

import asyncio

import pytest

from coapis.agents.tools import web_search as ws


def _mk_results(snippet: str, n: int = 2) -> list[dict]:
    return [
        {"title": f"t{i}", "url": f"http://example.com/{i}", "snippet": snippet}
        for i in range(n)
    ]


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """切断缓存与真实可用性检查，让测试只验证竞速逻辑本身。"""
    monkeypatch.setattr(ws, "_get_cached", lambda q, b: None)
    monkeypatch.setattr(ws, "_set_cache", lambda q, b, r: None)
    monkeypatch.setattr(ws, "_backend_available", lambda b: True)
    monkeypatch.setattr(ws, "_QUALITY_GRACE_SECONDS", 1.0)


class TestQualityRace:
    async def test_rich_beats_fast_empty(self, monkeypatch):
        """用户真实场景：快而空的垃圾 vs 慢而有摘要的 searxng → 有摘要者胜。"""

        async def fast_junk(query, max_results):
            await asyncio.sleep(0.1)
            return _mk_results("")

        async def slow_rich(query, max_results):
            await asyncio.sleep(0.4)
            return _mk_results("真实摘要：12月24日隔夜要闻……")

        monkeypatch.setattr(
            ws, "_BACKENDS", {"baidu": fast_junk, "searxng": slow_rich}
        )
        out = await ws.web_search(query="今天有哪些热点", max_results=5)
        assert out["backend"] == "searxng"
        assert all(r["snippet"] for r in out["results"])

    async def test_searxng_bonus_on_tie(self, monkeypatch):
        """覆盖率打平（全有摘要）→ searxng 凭自托管加成获胜。"""

        async def baidu_ok(query, max_results):
            await asyncio.sleep(0.1)
            return _mk_results("摘要A")

        async def searxng_ok(query, max_results):
            await asyncio.sleep(0.2)
            return _mk_results("摘要B")

        monkeypatch.setattr(
            ws, "_BACKENDS", {"baidu": baidu_ok, "searxng": searxng_ok}
        )
        out = await ws.web_search(query="tie-break-唯一query", max_results=5)
        assert out["backend"] == "searxng"

    async def test_more_results_wins_on_equal_coverage(self, monkeypatch):
        """同源同覆盖率 → 条数多者胜（质量分第二维）。"""

        async def two(query, max_results):
            await asyncio.sleep(0.1)
            return _mk_results("摘要", 2)

        async def four(query, max_results):
            await asyncio.sleep(0.2)
            return _mk_results("摘要", 4)

        monkeypatch.setattr(ws, "_BACKENDS", {"baidu": two, "sogou": four})
        out = await ws.web_search(query="count-tiebreak-唯一query", max_results=5)
        assert out["count"] == 4

    async def test_all_empty_error_path(self, monkeypatch):
        """全部后端空手而归 → 错误路径（旧行为保持）。"""

        async def empty(query, max_results):
            return []

        monkeypatch.setattr(ws, "_BACKENDS", {"baidu": empty, "searxng": empty})
        out = await ws.web_search(query="全空-唯一query", max_results=5)
        assert "error" in out

    async def test_single_backend_path_unaffected(self, monkeypatch):
        """只有一个可用后端时走直通路径，质量分不介入。"""

        async def only(query, max_results):
            return _mk_results("唯一后端摘要")

        monkeypatch.setattr(ws, "_BACKENDS", {"searxng": only})
        out = await ws.web_search(query="单后端-唯一query", max_results=5)
        assert out["backend"] == "searxng"
        assert out["count"] == 2

    def test_quality_score_ordering(self):
        """单元级：质量分排序契约（覆盖率 > searxng 加成 > 条数）。"""
        rich = _mk_results("有摘要", 4)
        junk = _mk_results("", 4)
        assert ws._result_quality("baidu", rich) > ws._result_quality("baidu", junk)
        # 同覆盖率 → searxng 加成
        assert ws._result_quality("searxng", rich) > ws._result_quality("baidu", rich)
        # 同源同覆盖率 → 条数多者胜
        assert ws._result_quality("baidu", _mk_results("x", 5)) > ws._result_quality(
            "baidu", rich
        )
        # 空结果集最低
        assert ws._result_quality("searxng", []) == (0.0, 0)