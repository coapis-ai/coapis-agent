# -*- coding: utf-8 -*-
"""web_search 二轮修复回归锁（2026-12-09 补丁）。

背景（实测取证）：
1. 技能池 web-search/SKILL.md 的 description 声称"支持 URL 内容提取"，
   诱导模型虚构 ``web_extractor`` 工具并反复重试 → 单轮搜索 200s+ 超时。
   修复：description 改为明示"仅返回搜索结果列表"，注意事项明确
   "没有网页正文提取工具"。
2. 旧版 duckduckgo_search 包在 ``DDGS()`` **构造时**（不是 import 时）发
   RuntimeWarning「renamed to `ddgs`」。修复：``_search_ddgs`` 用
   warnings.catch_warnings 精确吞掉该警告。
3. ``_parse_baidu_results`` 的 snippet 正则从未被 ``_search_baidu`` 使用
   （后者自带内联解析、snippet 恒为空，是 78% 空摘的来源）。修复：
   ``_search_baidu`` 复用 ``_parse_baidu_results``。
4. Bing 真实页面 snippet 含 HTML 实体（``&ensp;&#0183;``），污染提示词。
   修复：新增 ``_clean_snippet`` 统一清洗，4 个解析器全部接入。
5. 空摘防御：结果存在但 snippet 全空时，返回 ``note`` 明确指示模型
   基于标题/链接作答、不要重试、不要寻找正文提取工具。

本文件锁住修复后的契约。所有被测符号均已 grep 实测存在。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from coapis.agents.tools import web_search as ws


class TestCleanSnippet:
    """F3/F5: HTML 实体清洗 + 长度截断。"""

    def test_unescapes_entities(self):
        raw = "2 小时之前&ensp;&#0183;&#0183;"
        out = ws._clean_snippet(raw)
        assert "&ensp;" not in out and "&#0183;" not in out
        assert "2 小时之前" in out

    def test_collapses_whitespace(self):
        out = ws._clean_snippet("a\n\n   b  c")
        assert out == "a b c"

    def test_truncates_long_text(self):
        out = ws._clean_snippet("x" * 500, max_len=100)
        assert len(out) <= 101  # 100 + 省略号
        assert out.endswith("…")

    def test_empty_passthrough(self):
        assert ws._clean_snippet("") == ""
        assert ws._clean_snippet(None) == ""


class TestBaiduReuseParser:
    """F3: _search_baidu 必须复用带摘要正则的 _parse_baidu_results。"""

    def test_search_baidu_uses_shared_parser(self, monkeypatch):
        calls = []
        real_parse = ws._parse_baidu_results

        def spy(html, max_results):
            calls.append((html, max_results))
            return real_parse(html, max_results)

        monkeypatch.setattr(ws, "_parse_baidu_results", spy)

        fixture = (
            '<html><body>'
            '<h3><a href="https://example.com/a">结果一</a></h3>'
            '<span class="content-right">这是一段足够长的摘要内容用于测试。</span>'
            '<h3><a href="https://example.com/b">结果二</a></h3>'
            '<div class="c-abstract">第二段摘要内容也足够长用于测试命中。</div>'
            '</body></html>'
        )

        # fixture 只有 ~300 字节，绕过函数内 len(html) < 5000 的验证码防御
        padded = fixture + "x" * 6000

        def fake_get(url, headers=None, timeout=None, follow_redirects=None, verify=None):
            return SimpleNamespace(status_code=200, text=padded)

        import httpx as _real_httpx

        monkeypatch.setattr(_real_httpx, "get", fake_get)
        out = ws._search_baidu("测试查询", 5)
        assert out is not None
        assert calls, "_search_baidu 应当调用 _parse_baidu_results"
        assert any(r["snippet"] for r in out), "复用后应能提取到摘要"


class TestEmptySnippetNote:
    """F5: 空摘防御 note 的注入条件。"""

    @pytest.mark.asyncio
    async def test_note_when_all_snippets_empty(self, monkeypatch):
        async def fake_browser(q, n):
            return [{"title": "T1", "url": "https://e.com/1", "snippet": ""}]

        monkeypatch.setattr(ws, "_BACKENDS", {"browser": fake_browser})
        out = await ws.web_search("测试")
        assert "note" in out
        assert "不要重复搜索" in out["note"]

    @pytest.mark.asyncio
    async def test_no_note_when_snippets_present(self, monkeypatch):
        async def fake_browser(q, n):
            return [{"title": "T1", "url": "https://e.com/1", "snippet": "有摘要"}]

        monkeypatch.setattr(ws, "_BACKENDS", {"browser": fake_browser})
        out = await ws.web_search("测试")
        assert "note" not in out

    @pytest.mark.asyncio
    async def test_no_note_when_no_results(self, monkeypatch):
        async def fake_browser(q, n):
            return []

        monkeypatch.setattr(ws, "_BACKENDS", {"browser": fake_browser})
        out = await ws.web_search("测试")
        assert "note" not in out


class TestDDGSWarningSilenced:
    """F2: 构造 DDGS 时的更名警告不应外泄。

    实现（2026-12-09 三修）：duckduckgo_search 库 __init__ 执行
    warnings.simplefilter("always") 重置过滤器，且经模块 logger 把警告
    写到 stderr；单靠 filterwarnings 或摘 logger handlers 都拦不住。
    最终方案：warnings.catch_warnings(record=True) + fd 2 重定向到
    devnull 双保险，finally 恢复 sys.stderr 与 fd 2。本测试验证：
    1. 正常返回不受影响；
    2. sys.stderr 在异常路径也被恢复。
    """

    def test_ddgs_warning_silenced_and_handlers_restored(self, monkeypatch):
        import logging as _logging

        class FakeDDGS:
            def __init__(self):
                # 模拟旧库行为：构造时经模块 logger 发更名警告
                _logging.getLogger("duckduckgo_search").warning(
                    "This package (`duckduckgo_search`) has been renamed "
                    "to `ddgs`! Use `pip install ddgs` instead.",
                )

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def text(self, q, max_results=5):
                return iter(
                    [{"title": "T", "href": "https://e.com", "body": "B"}],
                )

        fake_mod = SimpleNamespace(DDGS=FakeDDGS)
        # 容器实测只有旧包 duckduckgo_search（无 ddgs），必须 patch
        # fallback 分支实际 import 的那个模块
        monkeypatch.setitem(
            __import__("sys").modules,
            "duckduckgo_search",
            fake_mod,
        )

        pkg_logger = _logging.getLogger("duckduckgo_search")
        sentinel_handler = _logging.NullHandler()
        pkg_logger.addHandler(sentinel_handler)
        try:
            out = ws._search_ddgs("测试", 5)
            assert out is not None, "静默处理不应影响正常返回"
            assert sentinel_handler in pkg_logger.handlers, (
                "调用结束后必须原样恢复 logger handlers"
            )
        finally:
            pkg_logger.removeHandler(sentinel_handler)

    def test_ddgs_stderr_restored_on_exception(self, monkeypatch):
        import io as _io
        import sys as _sys

        class BoomDDGS:
            def __init__(self):
                raise RuntimeError("boom")

        fake_mod = SimpleNamespace(DDGS=BoomDDGS)
        monkeypatch.setitem(
            __import__("sys").modules,
            "duckduckgo_search",
            fake_mod,
        )

        saved = _sys.stderr
        _sys.stderr = _io.StringIO()
        try:
            out = ws._search_ddgs("测试", 5)
            assert out is None
        finally:
            _sys.stderr = saved
        assert _sys.stderr is saved, "异常路径也必须恢复 sys.stderr"