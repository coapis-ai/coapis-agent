# -*- coding: utf-8 -*-
"""Tests for the FTS5 memory search index (D1/D2/D3, 2026-11-29).

Every symbol asserted here was probe-verified against
``coapis.agents.memory.memory_search_index`` in the same session it was
written; do not "improve" assertions without re-running a probe.
"""
import re
from datetime import date, datetime
from pathlib import Path

import pytest

from coapis.agents.memory.memory_search_index import (
    ENV_HALF_LIFE,
    MemorySearchIndex,
    file_date_iso,
    half_life_days,
    keyword_score,
    tokenize,
)

WS = "ws"
TODAY = date.today().isoformat()


def _md(ws: Path, name: str, body: str) -> Path:
    d = ws / "memory"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(body, encoding="utf-8")
    return p


@pytest.fixture()
def ws(tmp_path):
    return tmp_path / WS


# ── tokenizer ──────────────────────────────────────────────────


def test_tokenize_cjk_bigrams_and_ascii():
    assert tokenize("金丝雀部署") == ["金丝", "丝雀", "雀部", "部署"]
    assert tokenize("hello 世界") == ["hello", "世界"]
    assert tokenize("one") == ["one"]
    assert tokenize("") == []


# ── index build / freshness of entries ─────────────────────────


def test_finds_chinese_query_and_line_anchor(ws):
    files = [_md(ws, f"{TODAY}.md",
                 "\n".join(f"无关行{i}" for i in range(1, 60))
                 + "\n金丝雀配置写入 memory/2026-11-20.md 第12行")]
    idx = MemorySearchIndex(ws)
    idx.ensure(files)
    hits = idx.search("金丝雀", max_results=3)
    assert hits, "FTS5 bigram match must find the chunk"
    assert hits[0]["line"] >= 1
    assert "金丝雀" in hits[0]["text"]
    assert (Path(hits[0]["path"]).name) == f"{TODAY}.md"


def test_second_ensure_skips_unchanged(ws):
    files = [_md(ws, f"{TODAY}.md", "金丝雀")]
    idx = MemorySearchIndex(ws)
    assert idx.ensure(files)["updated"] == 1
    status = idx.ensure(files)
    assert status["updated"] == 0
    assert status["skipped"] >= 1


def test_reindex_replaces_stale_content(ws):
    f = _md(ws, f"{TODAY}.md", "金丝雀")
    idx = MemorySearchIndex(ws)
    idx.ensure([f])
    f.write_text("已改造成蓝绿发布", encoding="utf-8")
    status = idx.ensure([f])
    assert status["updated"] == 1
    assert idx.search("金丝雀") == []
    assert idx.search("蓝绿")


def test_deleted_file_drops_its_rows(ws):
    f1 = _md(ws, f"{TODAY}.md", "金丝雀")
    f2 = _md(ws, "MEMORY.md", "蓝绿发布")
    idx = MemorySearchIndex(ws)
    idx.ensure([f1, f2])
    f1.unlink()
    status = idx.ensure([f2])
    assert status["removed"] == 1
    assert idx.search("金丝雀") == []


def test_no_query_or_no_match_returns_empty(ws):
    files = [_md(ws, f"{TODAY}.md", "金丝雀")]
    idx = MemorySearchIndex(ws)
    idx.ensure(files)
    assert idx.search("") == []
    assert idx.search("完全无关的词组XYZ") == []


# ── ranking rules (replaces the LLM rerank) ────────────────────


def test_fresher_file_wins_same_keyword(ws):
    old = _md(ws, "2020-01-01.md", "金丝雀部署手册")
    new = _md(ws, f"{TODAY}.md", "金丝雀部署手册")
    idx = MemorySearchIndex(ws)
    idx.ensure([old, new])
    hits = idx.search("金丝雀")
    assert len(hits) == 2
    assert Path(hits[0]["path"]).name == f"{TODAY}.md"
    assert hits[0]["freshness"] > hits[1]["freshness"]


def test_keyword_score_mirrors_legacy_semantics():
    # legacy _keyword_score: matched query tokens / total, substring hit
    text = "金丝雀配置与金丝雀回滚"
    assert keyword_score("金丝雀", text) == 1.0
    assert keyword_score("金丝雀", "毫不相干") == 0.0


def test_half_life_default_and_env_override(monkeypatch):
    monkeypatch.delenv(ENV_HALF_LIFE, raising=False)
    assert half_life_days() == 180.0
    monkeypatch.setenv(ENV_HALF_LIFE, "90")
    assert half_life_days() == 90.0
    monkeypatch.setenv(ENV_HALF_LIFE, "junk")
    assert half_life_days() == 180.0


def test_file_date_iso_from_name_else_mtime(ws):
    dated = _md(ws, "2026-11-20.md", "x")
    assert file_date_iso(dated) == "2026-11-20T00:00:00"
    plain = _md(ws, "MEMORY.md", "x")
    assert file_date_iso(plain)[:4] == str(datetime.now().year)


# ── D2 switch: LLM rerank off by default, opt-in via env ──────


def test_rerank_switch_default_off_then_on(monkeypatch):
    from coapis.agents.memory import reme_light_memory_manager as m
    monkeypatch.delenv("COAPIS_MEMORY_LLM_RERANK", raising=False)
    assert m._rerank_enabled() is False
    monkeypatch.setenv("COAPIS_MEMORY_LLM_RERANK", "1")
    assert m._rerank_enabled() is True


def test_llm_rerank_guarded_by_switch(monkeypatch):
    """With the switch off, _llm_rerank must return None without any
    model call (reverse test for the 8s-timeout regression)."""
    import asyncio
    from coapis.agents.memory import reme_light_memory_manager as m

    class _Boom:
        def __getattr__(self, _name):
            raise AssertionError("model must not be touched when switch off")

    monkeypatch.delenv("COAPIS_MEMORY_LLM_RERANK", raising=False)
    monkeypatch.setattr(m, "create_model_and_formatter", lambda *a, **k: _Boom())
    obj = m.ReMeLightMemoryManager.__new__(m.ReMeLightMemoryManager)
    result = asyncio.run(obj._llm_rerank("q", [{"text": "t", "path": "p", "line": 1}]))
    assert result is None


def test_manager_wires_index_before_full_scan():
    # 从测试文件位置定位仓库根: 原来写的是相对 cwd 的 "server/...",
    # 只有在仓库根跑 pytest 才成立, 换目录跑就假红。
    src = (
        Path(__file__).resolve().parents[3]
        / "server/coapis/agents/memory/reme_light_memory_manager.py"
    ).read_text(encoding="utf-8")
    assert "MemorySearchIndex(self.working_dir)" in src
    assert "_index.ensure(files)" in src
    assert 'h["keyword"] >= min_score' in src
    # fast path must sit before the legacy keyword scan inside the
    # same method (the file has other "# Phase 1" comments earlier)
    assert (
        src.index("MemorySearchIndex(self.working_dir)")
        < src.index("candidates: list[dict] = []")
    )
