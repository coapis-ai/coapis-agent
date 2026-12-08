# -*- coding: utf-8 -*-
"""web_search 免费后端可用性回归锁（2026-12-08 补丁）。

背景（实测取证）：线上"网络搜索基本全部不成功"的根因有三层——
1. ``core._get_tool_availability_hint`` 旧判据只看 TAVILY/EXA_API_KEY，
   无 key 就向模型注入「web_search 不可用，不要尝试调用」，而 browser/
   baidu/sogou 免费后端根本不需要 key（Bing 实测 0.5-1.6s 出真结果）。
2. ``_search_browser`` 旧实现要求 ``BROWSER_CDP_URL`` 环境变量，但该函数
   其实只用 httpx 抓 HTML、从不碰浏览器；容器里该变量未设 → 后端每次
   调用都静默 return None。
3. Bing 解析正则与真实 DOM 不符（<h2> 与 <a> 并非相邻），实测保存页上
   旧模式 0 命中；且块级 href 搜索会先撞到 <link rel=stylesheet> 的 css
   地址（2026-12-08 补丁自测时实锤并二次修复：改为从 <h2> 内部取 href）。

本文件锁住修复后的契约，防止回退。所有被测符号均已 grep 实测存在。
"""
from __future__ import annotations

import asyncio
import sys
import types
from types import SimpleNamespace

import pytest

from coapis.agents.tools import web_search as ws

# 真实 Bing 页面结构的最小fixture：块首的 <link rel=stylesheet> 是
# 「块级 href 搜索撞到 css 地址」回归的直接复现材料。
_BING_FIXTURE = (
    '<html><head>'
    '<link rel="stylesheet" href="https://s2.tc.bing.net/rp/f1a.css"/>'
    '</head><body><ol id="b_results">'
    '<li class="b_algo"><h2><a href="https://example.com/guide">'
    'Example Guide - Free Tutorials</a></h2>'
    '<div class="b_caption"><p>A detailed guide for example users.</p></div></li>'
    '<li class="b_algo"><h2><a href="https://hupu.com/bbs">Hupu Community</a></h2>'
    '<div class="b_caption"><p>Ad host must be filtered.</p></div></li>'
    '<li class="b_algo"><h2><a href="https://example.com/other">'
    'Second Example Page</a></h2>'
    '<div class="b_caption"><p>Same host dedup keeps only the first.</p></div></li>'
    '</ol></body></html>'
)

_NO_KEY_VARS = ("TAVILY_API_KEY", "TAVILY_SEARCH_API_KEY",
                "EXA_API_KEY", "EXA_SEARCH_API_KEY")


def _clear_keys(monkeypatch):
    for var in _NO_KEY_VARS:
        monkeypatch.delenv(var, raising=False)


# ── 后端可用性判据 ─────────────────────────────────────────────────


class TestBackendAvailable:
    def test_free_backends_need_no_keys(self, monkeypatch):
        """browser/baidu/sogou 是免费 HTTP 解析器，无 key 也必须可用。"""
        _clear_keys(monkeypatch)
        assert ws._backend_available("browser") is True
        assert ws._backend_available("baidu") is True
        assert ws._backend_available("sogou") is True

    def test_tavily_needs_key_and_sdk(self, monkeypatch):
        _clear_keys(monkeypatch)
        monkeypatch.setattr(ws, "_has_module", lambda name: True)
        # 有 SDK 但没 key → 不可用
        assert ws._backend_available("tavily") is False
        # 有 key 有 SDK → 可用
        monkeypatch.setenv("TAVILY_API_KEY", "test-key")
        assert ws._backend_available("tavily") is True
        # 有 key 没 SDK → 不可用
        monkeypatch.setattr(ws, "_has_module", lambda name: False)
        assert ws._backend_available("tavily") is False

    def test_ddgs_needs_sdk(self, monkeypatch):
        monkeypatch.setattr(ws, "_has_module", lambda name: False)
        assert ws._backend_available("ddgs") is False
        monkeypatch.setattr(ws, "_has_module", lambda name: name == "ddgs")
        assert ws._backend_available("ddgs") is True


def test_backend_order_puts_free_backends_first():
    """默认调度顺序免费后端在前、需 key 的在后（模块导入期常量）。"""
    order = ws._BACKEND_ORDER
    for name in ("browser", "baidu", "sogou"):
        assert name in order, f"{name} 不在默认调度表: {order}"
    assert order.index("browser") < order.index("tavily")


# ── core 侧判据（旧 bug 的直接回归锁）─────────────────────────────


class TestHasAnyBackend:
    def test_true_without_any_api_key(self, monkeypatch):
        """无 TAVILY/EXA key 时探测必须为 True（旧实现误报 False）。"""
        _clear_keys(monkeypatch)
        from coapis.agents import core
        assert core._web_search_has_any_backend() is True


class TestAvailabilityHint:
    def test_web_search_marked_available_without_keys(self, monkeypatch):
        """无 key 时提示词必须标 ✅ web_search，绝不能出现 ❌。"""
        _clear_keys(monkeypatch)
        from coapis.agents import core
        # 隔离 browser_use / http_client 检查，聚焦 web_search 判据
        monkeypatch.setattr(core, "_safe_import", lambda name: False)
        stub = SimpleNamespace(_tool_availability_cache=None)
        hint = core.AgentCore._get_tool_availability_hint(stub)
        assert "✅ web_search" in hint
        assert "❌ web_search" not in hint
        # 缓存语义不变
        assert stub._tool_availability_cache == hint


# ── Bing 解析器 ────────────────────────────────────────────────────


class TestParseBingResults:
    def test_href_taken_from_h2_not_stylesheet(self):
        """结果 URL 必须取自 <h2> 内部锚点，不能撞到块首 css 地址。"""
        results = ws._parse_bing_results(_BING_FIXTURE, 5)
        assert len(results) == 1  # hupu 被广告过滤、example.com 同host去重
        r = results[0]
        assert r["url"] == "https://example.com/guide"
        assert ".css" not in r["url"]
        assert r["title"].startswith("Example Guide")
        assert r["snippet"] == "A detailed guide for example users."

    def test_ad_host_filtered(self):
        fixture = _BING_FIXTURE.replace(
            'href="https://example.com/guide"', 'href="https://aihuushouliang.com/x"'
        )
        results = ws._parse_bing_results(fixture, 5)
        assert all("aihuushouliang" not in r["url"] for r in results)

    def test_max_results_respected(self):
        results = ws._parse_bing_results(_BING_FIXTURE, 1)
        assert len(results) <= 1


# ── _search_browser（无 CDP 前置 + 镜像兜底）──────────────────────


def _make_fake_httpx(routes, requested):
    """构造 httpx 替身模块：routes 为 {url片段: (status, body)}。"""
    fake = types.ModuleType("httpx")

    class _Resp:
        def __init__(self, status_code, text):
            self.status_code = status_code
            self.text = text

    class _Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, headers=None):
            requested.append(url)
            for frag, (code, body) in routes.items():
                if frag in url:
                    return _Resp(code, body)
            return _Resp(404, "not found")

    fake.AsyncClient = _Client
    return fake


class TestSearchBrowser:
    def test_no_cdp_env_required_and_cn_mirror_fallback(self, monkeypatch):
        """BROWSER_CDP_URL 未设也能抓；www 解析 0 条时自动切 cn 镜像。"""
        monkeypatch.delenv("BROWSER_CDP_URL", raising=False)
        monkeypatch.delenv("COAPIS_WEB_SEARCH_ENGINE", raising=False)
        requested: list = []
        routes = {
            "www.bing.com": (200, "<html><body>challenge page</body></html>"),
            "cn.bing.com": (200, _BING_FIXTURE),
        }
        monkeypatch.setitem(sys.modules, "httpx", _make_fake_httpx(routes, requested))
        out = asyncio.run(ws._search_browser("test query"))
        assert out is not None
        assert len(out) == 1
        assert out[0]["url"] == "https://example.com/guide"
        assert any("www.bing.com" in u for u in requested)
        assert any("cn.bing.com" in u for u in requested)

    def test_returns_empty_list_not_none_when_all_fail(self, monkeypatch):
        """全部镜像失败时返回 []（不是 None），让竞速循环继续换后端。"""
        monkeypatch.delenv("BROWSER_CDP_URL", raising=False)
        monkeypatch.delenv("COAPIS_WEB_SEARCH_ENGINE", raising=False)
        requested: list = []
        routes = {"bing.com": (200, "<html>empty</html>")}
        monkeypatch.setitem(sys.modules, "httpx", _make_fake_httpx(routes, requested))
        out = asyncio.run(ws._search_browser("test query"))
        assert out == []
        assert requested, "应当实际发起过 HTTP 请求"

    def test_http_error_treated_as_mirror_failure(self, monkeypatch):
        """非 200 状态码视为该镜像失败并继续兜底，不抛异常。"""
        monkeypatch.delenv("BROWSER_CDP_URL", raising=False)
        monkeypatch.delenv("COAPIS_WEB_SEARCH_ENGINE", raising=False)
        routes = {
            "www.bing.com": (503, "unavailable"),
            "cn.bing.com": (200, _BING_FIXTURE),
        }
        monkeypatch.setitem(
            sys.modules, "httpx", _make_fake_httpx(routes, [])
        )
        out = asyncio.run(ws._search_browser("test query"))
        assert out is not None and len(out) == 1