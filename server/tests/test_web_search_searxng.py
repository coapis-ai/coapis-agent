# -*- coding: utf-8 -*-
"""SearXNG 自托管后端回归锁（2026-12-24 补丁）。

背景（实测取证）：本机外抓后端全灭——baidu 安全验证墙 / sogou captcha /
ddgs 返回 None / tavily 无 key，只剩 bing 直连独活；竞速"先非空即赢"
又无比质量判断，单点后塌即全塌。故补自托管 SearXNG（docker: coapis-searxng，
360search/sepiasearch 引擎实测可用），本文件锁住接入契约：

1. ``_backend_available("searxng")``：仅当 COAPIS_SEARXNG_URL 配置时为真
   （未配置不进竞速白起线程，与其它后端的可用性判据同构）。
2. ``_search_searxng``：JSON API 解析（title/url/content→snippet）、
   max_results 截断、非 200/异常/空结果一律返回 None（交给竞速兜底）。
3. 注册面：``_BACKENDS`` 含 searxng；默认 ``_BACKEND_ORDER`` 首位是 searxng。

所有被测符号均 grep 实测存在（web_search.py 2026-12-24 版）。
"""
from __future__ import annotations

import pytest

from coapis.agents.tools import web_search as ws

_SEARXNG_JSON = {
    "query": "发改委 民营企业座谈会",
    "results": [
        {
            "title": "国家发展改革委召开民企座谈会 强化存量政策和增量政策协同发力",
            "url": "https://finance.cnr.cn/gundong/20261011/t20261011_52783875",
            "content": "会议要求，推动民间资本放心投、投得动、多参与。",
        },
        {
            "title": "让民间资本 放心投、投得动、多参与",
            "url": "https://www.toutiao.com/article/7686783957148402230/",
            "content": "",
        },
        {
            "title": "",
            "url": "https://example.com/no-title",
            "content": "x",
        },
        {
            "title": "无链接条目",
            "url": "",
            "content": "y",
        },
    ],
    "unresponsive_engines": [],
}


class _FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else _SEARXNG_JSON

    def json(self):
        return self._payload


@pytest.fixture
def fake_httpx(monkeypatch):
    """替换 httpx.get，返回安装器。"""
    import httpx

    def _install(resp=None, exc=None):
        calls = []

        def _fake_get(url, **kw):
            calls.append(dict(kw, url=url))
            if exc is not None:
                raise exc
            return resp or _FakeResp()

        monkeypatch.setattr(httpx, "get", _fake_get)
        return calls

    return _install


class TestSearxngAvailability:
    def test_unavailable_without_url(self, monkeypatch):
        monkeypatch.delenv("COAPIS_SEARXNG_URL", raising=False)
        assert ws._backend_available("searxng") is False

    def test_available_with_url(self, monkeypatch):
        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://coapis-searxng:8080")
        assert ws._backend_available("searxng") is True

    def test_blank_url_counts_as_unavailable(self, monkeypatch):
        monkeypatch.setenv("COAPIS_SEARXNG_URL", "   ")
        assert ws._backend_available("searxng") is False


class TestSearchSearxng:
    def test_no_url_returns_none(self, monkeypatch):
        monkeypatch.delenv("COAPIS_SEARXNG_URL", raising=False)
        assert ws._search_searxng("any-query") is None

    def test_parses_results_and_drops_incomplete(self, monkeypatch, fake_httpx):
        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://sx.local/")
        calls = fake_httpx(_FakeResp())
        out = ws._search_searxng("发改委 座谈会")
        assert out is not None and len(out) == 2
        first = out[0]
        assert first["url"].startswith("https://finance.cnr.cn/")
        assert "民企座谈会" in first["title"]
        assert first["snippet"]
        assert calls[0]["url"] == "http://sx.local/search"
        assert calls[0]["params"]["q"] == "发改委 座谈会"
        assert calls[0]["params"]["format"] == "json"

    def test_max_results_truncation(self, monkeypatch, fake_httpx):
        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://sx.local")
        fake_httpx()
        out = ws._search_searxng("q", max_results=1)
        assert out is not None and len(out) == 1

    def test_http_error_returns_none(self, monkeypatch, fake_httpx):
        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://sx.local")
        fake_httpx(_FakeResp(status_code=503))
        assert ws._search_searxng("q") is None

    def test_exception_returns_none(self, monkeypatch, fake_httpx):
        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://sx.local")
        fake_httpx(exc=ConnectionError("boom"))
        assert ws._search_searxng("q") is None

    def test_empty_results_returns_none(self, monkeypatch, fake_httpx):
        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://sx.local")
        fake_httpx(_FakeResp(payload={"results": []}))
        assert ws._search_searxng("q") is None


class TestRegistration:
    def test_backend_registry_contains_searxng(self):
        assert "searxng" in ws._BACKENDS
        assert ws._BACKENDS["searxng"] is ws._search_searxng

    def test_default_order_has_searxng_first(self):
        import os

        if os.environ.get("COAPIS_WEB_SEARCH_BACKEND_ORDER"):
            pytest.skip("env overrides backend order")
        assert ws._BACKEND_ORDER[0] == "searxng"
        assert "searxng" in ws._BACKEND_ORDER


class TestSearxngTimelyQuality:
    """2026-12-24 质量劣化修复锁：时效查询→news 分类+日期保留+新鲜重排。

    背景（实测取证）：用户问"今天有哪些热点"，返回 SEO 聚合页 / 2004
    旧闻 / 公考资料站，且 publishedDate 被原代码丢弃、模型无从判新鲜度。
    修复 = 时效查询自动走 categories=news + 保留日期 + 新鲜优先重排。
    """

    _TIMELY = "今天有哪些热点"

    def test_timely_query_uses_news_category(self, monkeypatch, fake_httpx):
        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://sx.local")
        calls = fake_httpx(_FakeResp(payload={"results": [
            {"title": "t", "url": "https://a", "content": "c"},
        ]}))
        out = ws._search_searxng(self._TIMELY)
        assert out is not None
        assert calls[0]["params"].get("categories") == "news"

    def test_nontimely_query_no_news_category(self, monkeypatch, fake_httpx):
        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://sx.local")
        calls = fake_httpx(_FakeResp(payload={"results": [
            {"title": "t", "url": "https://a", "content": "c"},
        ]}))
        ws._search_searxng("什么是光合作用")
        assert "categories" not in calls[0]["params"]

    def test_news_empty_falls_back_to_plain(self, monkeypatch):
        import httpx

        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://sx.local")
        calls = []

        def _fake_get(url, **kw):
            calls.append(kw.get("params") or {})
            if (kw.get("params") or {}).get("categories") == "news":
                return _FakeResp(payload={"results": []})
            return _FakeResp(payload={"results": [
                {"title": "t", "url": "https://a", "content": "c"},
            ]})

        monkeypatch.setattr(httpx, "get", _fake_get)
        out = ws._search_searxng("今天有什么大事")
        assert out is not None and len(out) == 1
        assert len(calls) == 2 and "categories" not in calls[1]

    def test_published_date_kept_and_normalized(self, monkeypatch, fake_httpx):
        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://sx.local")
        fake_httpx(_FakeResp(payload={"results": [
            {"title": "t", "url": "https://a", "content": "c",
             "publishedDate": "2026-12-18T01:53:33"},
        ]}))
        out = ws._search_searxng("发改委 座谈会")  # 非时效：保留日期但不重排
        assert out[0]["publishedDate"] == "2026-12-18"

    def test_timely_rerank_fresh_first_old_last(self, monkeypatch, fake_httpx):
        from datetime import date, timedelta

        today = date.today().isoformat()
        old = (date.today() - timedelta(days=30)).isoformat()
        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://sx.local")
        fake_httpx(_FakeResp(payload={"results": [
            {"title": "old", "url": "https://old", "content": "c",
             "publishedDate": old},
            {"title": "undated", "url": "https://und", "content": "c"},
            {"title": "fresh", "url": "https://fresh", "content": "c",
             "publishedDate": today},
        ]}))
        out = ws._search_searxng("最新 热点")
        assert [r["title"] for r in out] == ["fresh", "undated", "old"]

    def test_time_sensitive_regex_signals(self):
        for q in ["今天有哪些热点", "最新财经新闻", "12月24日 要闻",
                  "最近的快讯", "今日头条"]:
            assert ws._TIME_SENSITIVE_RE.search(q), q
        for q in ["什么是光合作用", "发改委 座谈会", "python 教程",
                  "西红柿炒鸡蛋怎么做"]:
            assert not ws._TIME_SENSITIVE_RE.search(q), q

    def test_timely_appends_current_date(self, monkeypatch, fake_httpx):
        from datetime import date

        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://sx.local")
        calls = fake_httpx(_FakeResp(payload={"results": [
            {"title": "t", "url": "https://a", "content": "c"},
        ]}))
        ws._search_searxng("今天有哪些热点")
        d = date.today()
        suffix = f"{d.year}年{d.month}月{d.day}日"
        assert calls[0]["params"]["q"].endswith(suffix)

    def test_existing_date_not_doubled(self, monkeypatch, fake_httpx):
        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://sx.local")
        calls = fake_httpx(_FakeResp(payload={"results": [
            {"title": "t", "url": "https://a", "content": "c"},
        ]}))
        ws._search_searxng("12月24日 要闻")
        assert calls[0]["params"]["q"] == "12月24日 要闻"

    def test_nontimely_query_not_rewritten(self, monkeypatch, fake_httpx):
        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://sx.local")
        calls = fake_httpx(_FakeResp(payload={"results": [
            {"title": "t", "url": "https://a", "content": "c"},
        ]}))
        ws._search_searxng("什么是光合作用")
        assert calls[0]["params"]["q"] == "什么是光合作用"


class TestSearxngThinMerge:
    """2026-12-25: news 分类返回少结果时合并全分类兜底。

    背景（实测取证）：timely 查询先发 categories=news，旧逻辑"非空即
    break"——实测 `2026年12月25日 要闻` news 分类只回 1 条时也立即
    break，全分类兜底永不触发，选择太薄。修复后不足
    ``_SEARXNG_MIN_RESULTS`` 条时继续合并全分类结果（按 URL 去重），
    够数提前退出（时延与旧行为一致）。
    """

    @staticmethod
    def _install_dispatch(monkeypatch, news_payload, all_payload):
        import httpx
        calls = []

        def _fake_get(url, **kw):
            calls.append(dict(kw, url=url))
            params = kw.get("params") or {}
            if params.get("categories") == "news":
                return _FakeResp(payload=news_payload)
            return _FakeResp(payload=all_payload)

        monkeypatch.setattr(httpx, "get", _fake_get)
        return calls

    def test_news_thin_merges_all_categories(self, monkeypatch):
        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://sx.local")
        news = {"results": [
            {"title": "N1", "url": "https://a.cn/1", "content": "n"},
        ]}
        alls = {"results": [
            {"title": "N1dup", "url": "https://a.cn/1", "content": "dup"},
            {"title": "A2", "url": "https://b.cn/2", "content": "x"},
            {"title": "A3", "url": "https://c.cn/3", "content": "y"},
        ]}
        calls = self._install_dispatch(monkeypatch, news, alls)
        results = ws._search_searxng("12月25日 要闻")
        assert results is not None
        assert len(results) == 3
        assert len({r["url"] for r in results}) == 3
        assert len(calls) == 2  # news 只回 1 条 → 补发全分类

    def test_news_sufficient_skips_all(self, monkeypatch):
        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://sx.local")
        news = {"results": [
            {"title": f"N{i}", "url": f"https://n.cn/{i}", "content": "c"}
            for i in range(3)
        ]}
        calls = self._install_dispatch(monkeypatch, news, {"results": []})
        results = ws._search_searxng("12月25日 要闻")
        assert results is not None and len(results) == 3
        assert len(calls) == 1  # 够数即提前退出，时延不变

    def test_news_empty_falls_back_all(self, monkeypatch):
        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://sx.local")
        alls = {"results": [
            {"title": "A", "url": "https://a.cn/x", "content": "c"},
        ]}
        calls = self._install_dispatch(monkeypatch, {"results": []}, alls)
        results = ws._search_searxng("今天有什么热点")
        assert results is not None and len(results) == 1
        assert len(calls) == 2  # 旧行为回归：空 → 回退全分类

    def test_non_timely_single_call(self, monkeypatch):
        monkeypatch.setenv("COAPIS_SEARXNG_URL", "http://sx.local")
        calls = self._install_dispatch(monkeypatch, {"results": []}, {"results": []})
        ws._search_searxng("什么是光合作用")
        assert len(calls) == 1  # 非时效查询仍单发，行为不变