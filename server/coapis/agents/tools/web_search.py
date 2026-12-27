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

"""Built-in web search tool with browser + Baidu/Sogou fallback.

Provides a unified ``web_search`` tool that tries browser (Bing) first
(no API key needed), then falls back to Baidu, Sogou, DuckDuckGo, Tavily.
Results are cached in-memory to avoid redundant calls.
"""

from __future__ import annotations

import hashlib
from html import unescape as _html_unescape
import importlib
import json
import logging
import os
import re
import threading
import time
import warnings

from typing import Any
from urllib.parse import quote

from .registry import register_tool

logger = logging.getLogger(__name__)

# Sentinel value for required parameters
_REQUIRED = object()

# ── Config (env-driven) ─────────────────────────────────────────────
_DEFAULT_BACKEND = os.environ.get("COAPIS_WEB_SEARCH_DEFAULT_BACKEND", "browser")
_BACKEND_ORDER = [
    b.strip()
    for b in os.environ.get(
        "COAPIS_WEB_SEARCH_BACKEND_ORDER",
        "searxng,browser,baidu,sogou,ddgs,tavily",
    ).split(",")
    if b.strip()
]
_CACHE_TTL = int(os.environ.get("COAPIS_WEB_SEARCH_CACHE_TTL", "600"))
_TIMEOUT = int(os.environ.get("COAPIS_WEB_SEARCH_TIMEOUT", "15"))
# 2026-12-24 质量竞速宽限窗：拿到首个非空结果后再收集该秒数才择优，
# 让慢而好的后端（自托管 searxng）有机会完成。env 可调。
_QUALITY_GRACE_SECONDS = float(os.environ.get("COAPIS_WEB_SEARCH_GRACE_SECONDS", "4"))

# ── Backend availability ──────────────────────────────────────────────
# 不可用的后端不进竞速：tavily 缺 API key、或 ddgs/tavily 的 SDK 没装时，
# 每次调用都会白起一个线程，还会把失败信息写成「已尝试: …,ddgs,tavily」骗人。
# SDK 能否导入只做一次探测（进程内缓存）；API key 每次现读，改了即生效。
_MODULE_PROBE: dict[str, bool] = {}


def _has_module(name: str) -> bool:
    if name not in _MODULE_PROBE:
        try:
            importlib.import_module(name)
            _MODULE_PROBE[name] = True
        except Exception:
            _MODULE_PROBE[name] = False
    return _MODULE_PROBE[name]


def _backend_available(name: str) -> bool:
    """Cheap probe: can this backend possibly serve a request right now?"""
    if name == "tavily":
        return bool(
            os.environ.get("TAVILY_API_KEY")
            or os.environ.get("TAVILY_SEARCH_API_KEY")
        ) and _has_module("tavily")
    if name == "ddgs":
        return _has_module("ddgs") or _has_module("duckduckgo_search")
    if name == "searxng":
        # 2026-12-24: 自托管 SearXNG——配了 URL 才可用（未配时不进竞速白起线程）。
        return bool((os.environ.get("COAPIS_SEARXNG_URL") or "").strip())
    return True


# ── Cache ─────────────────────────────────────────────────────────────

_cache: dict[str, tuple[float, list[dict]]] = {}


def _cache_key(query: str, backend: str) -> str:
    return hashlib.md5(f"{backend}:{query}".encode()).hexdigest()


def _get_cached(query: str, backend: str) -> list[dict] | None:
    key = _cache_key(query, backend)
    if key in _cache:
        ts, results = _cache[key]
        if time.time() - ts < _CACHE_TTL:
            return results
        del _cache[key]
    return None


def _set_cache(query: str, backend: str, results: list[dict]) -> None:
    key = _cache_key(query, backend)
    _cache[key] = (time.time(), results)
    if len(_cache) > 200:
        now = time.time()
        stale = [k for k, (ts, _) in _cache.items() if now - ts > _CACHE_TTL]
        for k in stale:
            del _cache[k]


# ── Backend: Browser (Playwright CDP → Bing) ─────────────────────────

async def _search_browser(query: str, max_results: int = 5) -> list[dict] | None:
    """Search via Bing (or fallback engine) by scraping the results page.

    2026-12-08 rewrite — three fixes verified against live HTML in the dev
    container:

    1. No more ``BROWSER_CDP_URL`` precondition. The old code bailed out
       with ``return None`` when the env var was unset, which silently
       disabled the whole browser backend even though this function never
       touched a browser — it just scrapes HTML with httpx. Measured:
       BROWSER_CDP_URL is unset in the runtime container, so the backend
       was a no-op on every call.

    2. Bing result parsing now matches the real DOM. Old regex required
       ``<h2>`` and ``<a>`` to be directly adjacent; the live page nests
       them deeper inside ``<li class="b_algo">`` blocks. Measured on the
       saved HTML: old pattern matched 0 results on cn.bing.com and only
       ~half on www.bing.com. New strategy: split by the ``b_algo`` marker,
       then take the first http(s) href + ``<h2>`` title inside each block.

    3. Mirror fallback. If the primary Bing host yields 0 parseable results
       (challenge page, regional empty page), try the other Bing mirror
       before giving up. Measured: cn.bing.com intermittently returns a
       page with zero ``b_algo`` blocks.

    Still free / no API key. Returns an empty list (not None) when all
    mirrors fail, so the race loop moves on to the next backend.
    """
    import httpx

    engine = os.environ.get("COAPIS_WEB_SEARCH_ENGINE", "bing")
    if engine not in ("bing", "baidu", "google"):
        engine = "bing"

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }

    # 2026-12-09: browser 后端（Bing HTML/RSS）单次请求用更短的超时。
    # 实测容器网络对 Bing 的抖动是间歇性的（0.5s~12s，偶发
    # ConnectTimeout），_TIMEOUT=15 会让单个镜像耗光竞速预算；
    # 8s 内成功率实测 >90%，且给镜像回退和 RSS fallback 留出空间。
    _BROWSER_FETCH_TIMEOUT = min(_TIMEOUT, 8)

    async def _fetch(url: str) -> str | None:
        try:
            async with httpx.AsyncClient(
                timeout=_BROWSER_FETCH_TIMEOUT,
                follow_redirects=True,
                verify=False,
            ) as client:
                resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                logger.warning("Browser search %s returned status %d", url, resp.status_code)
                return None
            return resp.text
        except Exception as e:
            logger.warning("Browser search fetch failed (%s): %s", url, e)
            return None

    if engine == "bing":
        # Mirror fallback: primary host first, then the other Bing mirror.
        for host in ("www.bing.com", "cn.bing.com"):
            html = await _fetch(f"https://{host}/search?q={quote(query)}&count={max_results}")
            if not html:
                continue
            results = _parse_bing_results(html, max_results)
            if results:
                logger.info(
                    "Browser search (bing via %s) returned %d results for: %s",
                    host, len(results), query,
                )
                return results
            logger.warning(
                "Browser search bing via %s parsed 0 results (html len=%d)",
                host, len(html),
            )
        # 2026-12-09: HTML 两个镜像都失败后，fallback 到 Bing RSS 端点。
        # 实测（容器环境，20 次采样）：RSS 单路径成功率 95%（19/20），
        # 显著高于 HTML 的 40-50%；RSS 返回结构化 XML，含 title/link/
        # description，摘要质量稳定。网络抖动时段两者都会掉，但 RSS
        # 通常更抗抖。
        for host in ("www.bing.com", "cn.bing.com"):
            xml_text = await _fetch(
                f"https://{host}/search?q={quote(query)}"
                f"&format=rss&count={max_results}",
            )
            if not xml_text:
                continue
            results = _parse_bing_rss(xml_text, max_results)
            if results:
                logger.info(
                    "Browser search (bing RSS via %s) returned %d results "
                    "for: %s",
                    host, len(results), query,
                )
                return results
        return []

    # baidu / google single-engine paths (unchanged behavior, shared fetch)
    if engine == "baidu":
        html = await _fetch(f"https://www.baidu.com/s?wd={quote(query)}&rn={max_results}")
        if not html:
            return []
        results = _parse_baidu_results(html, max_results)
    else:
        html = await _fetch(
            f"https://www.google.com/search?q={quote(query)}&num={max_results}"
        )
        if not html:
            return []
        results = _parse_google_results(html, max_results)

    if results:
        logger.info("Browser search (%s) returned %d results for: %s", engine, len(results), query)
    else:
        logger.warning("Browser search (%s) parsed 0 results", engine)
    return results


def _clean_snippet(text: str, max_len: int = 300) -> str:
    """Unescape HTML entities and normalise whitespace for snippets.

    2026-12-09: live Bing snippets contained raw entities like
    ``2 小时之前&ensp;&#0183;&#0183;`` which polluted model prompts.
    Shared by all HTML parsers (bing/baidu/google/sogou).
    """
    if not text:
        return ""
    s = _html_unescape(text)
    s = re.sub(r"[\u200b-\u200f\ufeff]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > max_len:
        s = s[:max_len].rstrip() + "…"
    return s


def _parse_bing_rss(xml_text: str, max_results: int) -> list[dict]:
    """Extract results from a Bing RSS feed (``format=rss``).

    2026-12-09: added as a fallback when both HTML mirrors fail. Live
    sampling in the dev container (20 runs): RSS succeeded 19/20 vs HTML
    40-50%, and its ``<description>`` snippets are stable and clean.
    """
    import xml.etree.ElementTree as ET

    results: list[dict] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        logger.warning("Bing RSS parse failed: %s", e)
        return results
    for item in root.findall(".//item")[:max_results]:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        desc = _clean_snippet(item.findtext("description") or "")
        if not title or not link:
            continue
        results.append({"title": title, "url": link, "snippet": desc})
    return results


def _parse_bing_results(html: str, max_results: int) -> list[dict]:
    """Extract results from a Bing search HTML page.

    2026-12-08: the old pattern ``<h2>\\s*<a ...>`` requires the anchor to
    sit immediately inside the ``<h2>``; the live DOM nests markup between
    them (``<li class="b_algo">...<h2 ...>...<a ...>``), so it matched 0
    results on cn.bing.com and roughly half on www.bing.com. We split by the
    ``b_algo`` marker instead and pull the first http(s) href plus the h2
    title out of each block. Ad/promo hosts are filtered out.
    """
    results: list[dict] = []
    seen: set[str] = set()
    ad_hints = (
        "aihuushouliang", "huhufund", "huhufinance", "hupu", "bdstatic",
        "baidu.com/baidu.php", "baidu.com/ad",
    )
    for block in re.split(r'(?=<li class="b_algo")', html)[1:max_results + 1]:
        # 2026-12-08 post-patch fix: parse the <h2> title FIRST and take
        # the href from INSIDE it. Measured on the saved www.bing.com
        # page: each b_algo block starts with <link rel="stylesheet"
        # href="...css"> tags, so a block-wide href search returned the
        # CSS url as the result url (first result became
        # s2.tc.bing.net/rp/*.css). Every h2 contains its own anchor.
        title_m = re.search(r"<h2[^>]*>(.*?)</h2>", block, re.DOTALL)
        if not title_m:
            continue
        title = re.sub(r"<[^>]+>", "", title_m.group(1)).strip()
        if not title or len(title) <= 5:
            continue
        href_m = re.search(r'href="(https?://[^"]+)"', title_m.group(1))
        if not href_m:
            continue
        url = href_m.group(1)
        host_part = url.split("/")[2] if "/" in url else url
        if host_part in seen:
            continue
        if any(hint in host_part or hint in url for hint in ad_hints):
            continue
        snippet = ""
        for sp in (
            r'<div class="b_caption"[^>]*>(.*?)</div>',
            r"<p[^>]*>(.*?)</p>",
        ):
            sm = re.search(sp, block, re.DOTALL)
            if sm:
                text = _clean_snippet(re.sub(r"<[^>]+>", "", sm.group(1)))
                if len(text) > len(snippet):
                    snippet = text
        seen.add(host_part)
        results.append({"title": title, "url": url, "snippet": snippet})
    return results


def _parse_baidu_results(html: str, max_results: int) -> list[dict]:
    """Extract results from a Baidu search HTML page."""
    results: list[dict] = []
    for block in re.split(r'(?=<h3[^>]*>)', html)[1:max_results + 1]:
        title_m = re.search(
            r'<h3[^>]*>\s*<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>', block, re.DOTALL
        )
        if not title_m:
            continue
        title = re.sub(r"<[^>]+>", "", title_m.group(2)).strip()
        if not title or len(title) <= 2:
            continue
        snippet = ""
        for sp in (
            r'<span[^>]*class="[^"]*content-right[^"]*"[^>]*>(.*?)</span>',
            r'<div[^>]*class="[^"]*c-abstract[^"]*"[^>]*>(.*?)</div>',
            r'<span[^>]*class="[^"]*c-color-text[^"]*"[^>]*>(.*?)</span>',
            r'<div[^>]*class="[^"]*c-span-last[^"]*"[^>]*>(.*?)</div>',
        ):
            sm = re.search(sp, block, re.DOTALL)
            if sm:
                text = _clean_snippet(re.sub(r"<[^>]+>", "", sm.group(1)))
                if len(text) > 10:
                    snippet = text
                    break
        results.append({"title": title, "url": title_m.group(1), "snippet": snippet})
    return results


def _parse_google_results(html: str, max_results: int) -> list[dict]:
    """Extract results from a Google search HTML page."""
    results: list[dict] = []
    for block in re.split(r'(?=<a[^>]*href="/url\?q=)', html)[1:max_results + 1]:
        title_m = re.search(
            r'<a[^>]*href="/url\?q=([^&"]*)"[^>]*>(.*?)</a>', block, re.DOTALL
        )
        if not title_m:
            continue
        title = re.sub(r"<[^>]+>", "", title_m.group(2)).strip()
        if not title or len(title) <= 2:
            continue
        snippet = ""
        for sp in (
            r"<span[^>]*>(.*?)</span>",
            r"<div[^>]*>(.*?)</div>",
        ):
            sm = re.search(sp, block, re.DOTALL)
            if sm:
                text = _clean_snippet(re.sub(r"<[^>]+>", "", sm.group(1)))
                if len(text) > 20:
                    snippet = text
                    break
        results.append({"title": title, "url": title_m.group(1), "snippet": snippet})
    return results


# ── Backend: Baidu (httpx direct) ───────────────────────────────────

def _search_baidu(query: str, max_results: int = 5) -> list[dict] | None:
    """Search via Baidu by scraping search results page with httpx."""
    try:
        import httpx
        url = f"https://www.baidu.com/s?wd={quote(query)}&rn={max_results}"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        resp = httpx.get(url, headers=headers, timeout=_TIMEOUT, follow_redirects=True, verify=False)
        if resp.status_code != 200:
            return None
        html = resp.text
        if len(html) < 5000 or "百度安全验证" in html or "wappass.baidu.com" in html:
            logger.warning("Baidu returned captcha or empty page (len=%d)", len(html))
            return None
        # 2026-12-09: 旧的内联解析只取 <h3><a> 标题、snippet 恒为空
        # （实测空摘的主要来源）。改为复用带 4 组摘要正则的
        # _parse_baidu_results，并统一走 _clean_snippet 清洗。
        results = _parse_baidu_results(html, max_results)
        if results:
            logger.info("Baidu search returned %d results for: %s", len(results), query)
            return results
        return None
    except Exception as e:
        logger.warning("Baidu search failed: %s", e)
        return None


# ── Backend: Sogou ──────────────────────────────────────────────────

def _search_sogou(query: str, max_results: int = 5) -> list[dict] | None:
    """Search via Sogou by scraping search results page."""
    try:
        import httpx
        url = f"https://www.sogou.com/web?query={quote(query)}"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "zh-CN,zh;q=0.9",
        }
        resp = httpx.get(url, headers=headers, timeout=_TIMEOUT, follow_redirects=True, verify=False)
        if resp.status_code != 200:
            return None
        html = resp.text
        if len(html) < 5000:
            return None
        results = []
        # Sogou wraps each result in a block; split by <h3> to get per-result chunks
        blocks = re.split(r'(?=<h3[^>]*>)', html)
        for block in blocks[1:max_results + 1]:
            title_m = re.search(r'<h3[^>]*>\s*<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>', block, re.DOTALL)
            if not title_m:
                continue
            href, title_html = title_m.group(1), title_m.group(2)
            title = re.sub(r'<[^>]+>', '', title_html).strip()
            if not title or len(title) <= 2:
                continue
            full_url = href if href.startswith("http") else f"https://www.sogou.com{href}"
            # Snippet: try multiple Sogou DOM patterns
            snippet = ""
            for sp in [
                r'<p[^>]*class="[^"]*str_info[^"]*"[^>]*>(.*?)</p>',
                r'<p[^>]*class="[^"]*str-text[^"]*"[^>]*>(.*?)</p>',
                r'<div[^>]*class="[^"]*space-txt[^"]*"[^>]*>(.*?)</div>',
                r'<div[^>]*class="[^"]*rb[^"]*"[^>]*>(.*?)</div>',
            ]:
                sm = re.search(sp, block, re.DOTALL)
                if sm:
                    snippet = _clean_snippet(re.sub(r'<[^>]+>', '', sm.group(1)))
                    if len(snippet) > 10:
                        break
                    snippet = ""
            results.append({"title": title, "url": full_url, "snippet": snippet})
        if results:
            logger.info("Sogou search returned %d results for: %s", len(results), query)
            return results
        return None
    except Exception as e:
        logger.warning("Sogou search failed: %s", e)
        return None


# ── Backend: DuckDuckGo ──────────────────────────────────────────────

# P28 修复（2026-12-27）：下面的 stderr/fd2 重定向段必须串行执行。
# 事故根因：fd 2 与 sys.stderr 都是进程级资源，两个并发调用交错时，
# 后完成方的 finally 会把「已被对方关闭的 devnull 文件对象」写回
# sys.stderr，从此全进程日志瘫痪（ValueError: I/O operation on
# closed file），随后服务路由全线 500，只能重启容器。复现：工作流
# 并行分支里两个步骤的 agent 同时自发调用 web_search（2026-12-27
# 两次踩中）。单线程下原实现无恙，所以此前的探针测试没有复现。
_DDGS_REDIRECT_LOCK = threading.Lock()


def _search_ddgs(query: str, max_results: int = 5) -> list[dict] | None:
    """Search via DuckDuckGo (free, no API key)."""
    try:
        try:
            from ddgs import DDGS
        except ImportError:
            from duckduckgo_search import DDGS
    except ImportError:
        logger.debug("duckduckgo-search not installed")
        return None

    items: list = []
    try:
        # 旧包名 duckduckgo_search 在 DDGS() 构造时发 RuntimeWarning
        # （"renamed to ddgs"），2026-12-09 实测确认触发点是构造函数
        # （DDGS() __init__ 第一行）而非 import。三轮实测排除的修法：
        # ①warnings.filterwarnings 拦不住——库 __init__ 会执行
        #   warnings.simplefilter("always") 重置过滤器；
        # ②只摘 logger handlers 也拦不住——库模块级 logger 挂了
        #   propagate 的 StreamHandler，且 __init__ 在 catch_warnings
        #   作用域内重置过滤器后警告经 handler 直接写 stderr。
        # 因此双保险：warnings.catch_warnings(record=True) 捕获 +
        # 临时把 sys.stderr 重定向到 devnull 防止任何打印路径外泄，
        # 两条路径的 finally 都恢复原状。
        # 整段用 _DDGS_REDIRECT_LOCK 串行化，杜绝并发交错（见上方
        # P28 注释）；恢复步骤各自容错，确保 sys.stderr 必被恢复。
        import sys as _sys

        with _DDGS_REDIRECT_LOCK:
            _devnull = open(os.devnull, "w")  # noqa: SIM115 — 进程级 devnull
            _saved_stderr = _sys.stderr
            _saved_fileno = os.dup(2)
            try:
                with warnings.catch_warnings(record=True):
                    try:
                        _sys.stderr = _devnull
                        os.dup2(_devnull.fileno(), 2)
                        with DDGS() as ddgs:
                            items = list(
                                ddgs.text(query, max_results=max_results),
                            )
                    finally:
                        # P28 修复：先恢复 Python 级 stderr（最关键），
                        # fd 级恢复各自吞错，任一步失败不再连坐后续步骤。
                        _sys.stderr = _saved_stderr
                        try:
                            os.dup2(_saved_fileno, 2)
                        finally:
                            try:
                                os.close(_saved_fileno)
                            except OSError:
                                pass
            finally:
                _devnull.close()
        results = []
        for item in items:
            results.append({
                "title": item.get("title", ""),
                "url": item.get("href", ""),
                "snippet": item.get("body", ""),
            })
        return results
    except Exception as e:
        logger.warning("DDGS search failed: %s", e)
        return None


# ── Backend: Tavily ──────────────────────────────────────────────────

def _search_tavily(query: str, max_results: int = 5) -> list[dict] | None:
    """Search via Tavily API. Returns None if unavailable."""
    try:
        from tavily import TavilyClient
        api_key = os.environ.get("TAVILY_API_KEY") or os.environ.get("TAVILY_SEARCH_API_KEY")
        if not api_key:
            return None
        client = TavilyClient(api_key=api_key)
        response = client.search(query=query, max_results=max_results, search_depth="basic")
        results = []
        for item in response.get("results", []):
            results.append({
                "title": item.get("title", ""),
                "url": item.get("url", ""),
                "snippet": item.get("content", ""),
            })
        return results
    except ImportError:
        return None
    except Exception as e:
        logger.warning("Tavily search failed: %s", e)
        return None


# ── Backend dispatch table ──────────────────────────────────────────

# ── Backend: SearXNG (self-hosted meta search) ──────────────────────

# 2026-12-24 时效性查询识别（用户实测"今天有哪些热点"返回 SEO 聚合页 /
# 2004 旧闻，质量劣化根因修复）：命中时效语义时自动走 SearXNG 新闻分类
# （实测 categories=news 返回的全是带日期的新闻引擎结果，质量显著提升）
# + 新鲜优先重排。注意 time_range 参数实测无效（day 单用仍返回垃圾站、
# day+news 组合返回零条），故不使用。
_TIME_SENSITIVE_RE = re.compile(
    r"今天|今日|今晨|今晚|最新|最近|即时|实时|当前|热点|要闻|头条|快讯|"
    r"本周|本月|今年|日前|近日|\d{1,2}月\d{1,2}[日号]|\d{4}年"
)


# 2026-12-24 查询是否已含日期：时效查询自动追加当前日期前先看这里，
# 避免"12月24日 要闻 2026年12月24日"这种重复追加。
_QUERY_HAS_DATE_RE = re.compile(
    r"\d{4}年|\d{1,2}月\d{1,2}[日号]|\d{4}-\d{1,2}(-\d{1,2})?"
)


def _iso_day(value: Any) -> str:
    """从 SearXNG 的 publishedDate 提取 ``YYYY-MM-DD``；解析失败返回 ``""``。

    publishedDate 通常是 ISO 形态（"2026-12-18T01:53:33"），也有引擎用
    空格分隔（"2026-12-18 01:53:33"）——两种都能命中。
    """
    if not isinstance(value, str):
        return ""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", value.strip())
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else ""


def _rerank_fresh(results: list[dict]) -> list[dict]:
    """时效性查询重排：≤7 天有日期 > 无日期 > 旧日期（>7 天）。

    稳定排序，同桶内保持原序。实测 360 等垃圾引擎会把 2004/2021/2023
    旧闻混进时效查询结果，旧日期条目沉底后新鲜新闻自然上浮。无日期
    条目可能其实就是今天的（部分引擎不给日期），放中间桶——不上浮
    也不沉底。
    """
    from datetime import date, timedelta

    cutoff = (date.today() - timedelta(days=7)).isoformat()

    def _bucket(row: dict) -> int:
        day = row.get("publishedDate") or ""
        if not day:
            return 1
        return 0 if day >= cutoff else 2

    return sorted(results, key=_bucket)


# 2026-12-25: 时效查询 news 分类返回少于此数时，合并全分类结果
# 兜底（见 _search_searxng）。
_SEARXNG_MIN_RESULTS = 3


def _search_searxng(query: str, max_results: int = 5) -> list[dict] | None:
    """Search via a self-hosted SearXNG instance (JSON API).

    Requires ``COAPIS_SEARXNG_URL`` (e.g. ``http://coapis-searxng:8080``).
    SearXNG itself fans out to Google/Bing/Brave/etc. and needs no API key —
    a free multi-engine backend that keeps working when the direct parsers
    (baidu/sogou/ddgs) are blocked by anti-bot walls.

    2026-12-24 质量深度优化：①时效性查询自动加 ``categories=news``
    （带日期的新闻引擎结果；不足 3 条自动合并全分类兜底）+ 查询自动追加
    当前日期（查询本身不含日期时）——实测追加日期是时效质量关键；②保留
    ``publishedDate``（原代码丢弃，模型完全看不到新鲜度）；③时效性
    查询按新鲜优先重排（≤7 天 > 无日期 > 旧日期），截断在重排之后。
    """
    base = (os.environ.get("COAPIS_SEARXNG_URL") or "").strip().rstrip("/")
    if not base:
        return None
    timely = bool(_TIME_SENSITIVE_RE.search(query))
    if timely and not _QUERY_HAS_DATE_RE.search(query):
        # 2026-12-24 实测（决定性）：时效查询追加当前日期是质量关键——
        # "今天有哪些热点"命中 2005 搜狐快照页；追加"2026年12月24日"后
        # 直出当日新浪热点小时报；"热点+日期"+news 分类 10/10 全带日期。
        from datetime import date as _date_today

        _t = _date_today.today()
        query = f"{query} {_t.year}年{_t.month}月{_t.day}日"
    param_sets: list[dict] = [{"q": query, "format": "json"}]
    if timely:
        # news 分类优先；不足 _SEARXNG_MIN_RESULTS 条时下面循环自动合并全分类
        param_sets.insert(0, {"q": query, "format": "json", "categories": "news"})
    try:
        import httpx

        # 2026-12-25: news 分类返回不足 _SEARXNG_MIN_RESULTS 条时继续
        # 合并全分类结果（旧"非空即 break"实测会让 news 只回 1 条时永不
        # 回退，选择太薄）；按 URL 去重，够数即提前退出，结果充足时
        # 时延与旧行为一致。
        raw: list = []
        seen_urls: set = set()
        for params in param_sets:
            resp = httpx.get(
                f"{base}/search",
                params=params,
                timeout=_TIMEOUT,
                verify=False,
            )
            if resp.status_code != 200:
                logger.warning("SearXNG returned HTTP %d", resp.status_code)
                continue
            for item in (resp.json() or {}).get("results") or []:
                u = (item.get("url") or "").strip()
                if u:
                    if u in seen_urls:
                        continue
                    seen_urls.add(u)
                raw.append(item)
            if len(raw) >= _SEARXNG_MIN_RESULTS:
                break
        results = []
        for item in raw:
            url = (item.get("url") or "").strip()
            title = re.sub(r"\s+", " ", (item.get("title") or "")).strip()
            if not url or not title:
                continue
            snippet = _clean_snippet(item.get("content") or "")
            row: dict = {"title": title, "url": url, "snippet": snippet}
            day = _iso_day(item.get("publishedDate"))
            if day:
                row["publishedDate"] = day
            results.append(row)
        if timely and results:
            results = _rerank_fresh(results)
        if len(results) > max_results:
            results = results[:max_results]
        if results:
            logger.info(
                "SearXNG search returned %d results (timely=%s) for: %s",
                len(results), timely, query,
            )
            return results
        logger.warning("SearXNG returned 0 results for: %s", query)
        return None
    except Exception as e:
        logger.warning("SearXNG search failed: %s", e)
        return None


_BACKENDS = {
    "browser": _search_browser,
    "baidu": _search_baidu,
    "sogou": _search_sogou,
    "ddgs": _search_ddgs,
    "tavily": _search_tavily,
    "searxng": _search_searxng,
}


def _result_quality(b_name: str, results: list[dict]) -> tuple[float, int]:
    """结果集质量分：(摘要覆盖率+后端加成, 条数)，越大越好。

    2026-12-24 实测：百度直连常返回 SEO 聚合落地页（摘要全空），旧
    "先非空即赢"会让它压过有摘要的 searxng 结果。searxng 为自托管、
    产出稳定，同等覆盖率下 +0.15 加成作平手破缺。
    """
    n = len(results)
    if n == 0:
        return (0.0, 0)
    with_snippet = sum(1 for r in results if (r.get("snippet") or "").strip())
    coverage = with_snippet / n
    bonus = 0.15 if b_name == "searxng" else 0.0
    return (round(coverage + bonus, 4), n)

# ── Tool entry ────────────────────────────────────────────────────────

@register_tool(
    name="web_search",
    description="网络搜索工具，无需 API Key 即可使用。自托管 SearXNG 多引擎聚合优先，百度/Bing/ddgs 自动竞速兜底。返回 results 数组含 title/url/snippet。参数 query 为必填项。时效性查询（如今日热点、最新新闻）务必在 query 中带具体日期或要闻类关键词（如'12月24日 要闻'）；纯口语化查询（如'今天有哪些热点'）易命中 SEO 聚合页而搜不到当日内容。",
    category="builtin",
    tags=["search", "web"],
    dependencies=[
        {"name": "duckduckgo-search", "manager": "pip", "required": False, "reason": "搜索引擎后端"},
    ],
)
async def web_search(
    query: str = _REQUIRED,    # Sentinel 标记必填
    backend: str = "",
    max_results: int = 5,
) -> dict[str, Any]:
    """网络搜索，无需 API Key。默认直连 Bing HTML（免浏览器），可自动 fallback 到百度/搜狗。

    Args:
        query: 搜索关键词（必填）
        backend: 搜索后端（browser/baidu/sogou/tavily/ddgs），默认 browser
        max_results: 最大返回结果数，默认 5

    Returns:
        搜索结果列表 + 使用的后端
    """
    # 快速失败：参数检查
    if query is _REQUIRED:
        return {
            "error": "query 是必填参数",
            "hint": "请提供搜索关键词。示例: web_search(query='Python教程')",
            "usage": "web_search(query='搜索词', backend='browser', max_results=5)",
        }
    if not query or not query.strip():
        return {
            "error": "搜索关键词不能为空",
            "hint": "请提供有效的搜索关键词",
            "usage": "web_search(query='搜索词', backend='browser', max_results=5)",
        }

    query = query.strip()
    try:
        max_results = int(max_results)
    except (ValueError, TypeError):
        max_results = 5
    max_results = max(1, min(max_results, 10))
    backend = (backend or "").strip() or _DEFAULT_BACKEND

    # Check cache first
    cached = _get_cached(query, backend)
    if cached is not None:
        return {
            "results": cached,
            "count": len(cached),
            "backend": f"{backend} (cached)",
            "query": query,
        }

    # Build backend order
    # 2026-11-26：指定后端只当"优先"，不当"唯一"。此前 order=[backend]，
    # 模型传一个不可用的后端名就直接空手而归（实测 dev 里模型传 sogou →
    # 单后端失败 → 整次搜索 0 结果，且台账此前还把它记成成功）。
    # 真正用哪个后端会写进返回的 backend 字段，对调用方透明。
    if backend != "auto":
        order = [backend] + [b for b in _BACKEND_ORDER if b != backend]
    else:
        order = list(_BACKEND_ORDER)

    # ── 并发竞速 + 总超时 ──
    import asyncio

    _TOTAL_TIMEOUT = int(os.environ.get("COAPIS_WEB_SEARCH_TOTAL_TIMEOUT", "20"))
    results = None
    used_backend = backend

    # 构建可用 backend 任务
    available = []
    for b in order:
        search_fn = _BACKENDS.get(b)
        if search_fn is None:
            continue
        available.append((b, search_fn))

    # 不可用的后端不进竞速：省线程，失败信息也不再骗人
    usable = []
    skipped = []
    for b, search_fn in available:
        if _backend_available(b):
            usable.append((b, search_fn))
        else:
            skipped.append(b)
    if skipped:
        logger.debug(
            "web_search: skipping unavailable backends: %s",
            ", ".join(skipped),
        )
    if not usable:
        return {
            "error": (
                "没有可用的搜索后端（已跳过: "
                + ", ".join(skipped)
                + "）。请配置 TAVILY_API_KEY 或安装 ddgs。"
            ),
            "query": query,
        }
    available = usable

    if len(available) == 1:
        # 只有一个 backend，直接调用（带单个超时）
        b, search_fn = available[0]
        try:
            if asyncio.iscoroutinefunction(search_fn):
                results = await asyncio.wait_for(
                    search_fn(query, max_results),
                    timeout=_TOTAL_TIMEOUT,
                )
            else:
                # 同上：同步后端走线程池，否则 timeout 不生效
                results = await asyncio.wait_for(
                    asyncio.to_thread(search_fn, query, max_results),
                    timeout=_TOTAL_TIMEOUT,
                )
            if results is not None:
                used_backend = b
        except (asyncio.TimeoutError, Exception) as e:
            logger.warning("Backend %s failed: %s", b, e)
    else:
        # 多个 backend：并发竞速，返回第一个成功的结果
        async def _try_backend(b_name, fn, q=None):
            q = query if q is None else q
            try:
                if asyncio.iscoroutinefunction(fn):
                    r = await asyncio.wait_for(fn(q, max_results), timeout=_TIMEOUT)
                else:
                    # 同步后端必须丢线程池：直接在事件循环里调用会阻塞
                    # 整个 loop，导致 asyncio.wait 的 timeout 失效、
                    # 多后端退化为串行（实测 20s 全灭的根因）。
                    r = await asyncio.wait_for(
                        asyncio.to_thread(fn, q, max_results),
                        timeout=_TIMEOUT,
                    )
                return b_name, r
            except (asyncio.TimeoutError, Exception) as e:
                logger.debug("Backend %s failed: %s", b_name, e)
                return b_name, None

        tasks = {
            asyncio.create_task(_try_backend(b, fn)): b
            for b, fn in available
        }

        # 官网定向源竞速（2026-12-27）：政府官网自家搜索接口（gov.cn 统一
        # 搜索、新华社搜索）对服务器直连一律 403 拒绝（实测），但借搜索
        # 引擎的 site: 语法可拿到官网内容——searxng＋"site:gov.cn" 实测
        # 7/7 全官方域（国务院办公厅文件原文/民政部/省政府门户）。加一路
        # 定向竞速，与主查询并行、不吃总超时预算；质量竞速择优，官网源
        # 打不过普通源时自然不采纳。用户已查询本身带 site: 时不重复加。
        if _gov_fn := next(((b, fn) for b, fn in available
                            if b == "searxng"), None):
            if not re.search(r"\bsite:", query, re.IGNORECASE):
                tasks[asyncio.create_task(
                    _try_backend("searxng_gov", _gov_fn[1],
                                 f"{query} site:gov.cn"))] = "searxng_gov"

        # 逐个收割。FIRST_COMPLETED 只保证"有任务结束"，而先回来的很可能是
        # 空手而归的后端（实测 browser 0.00s 返回 None）。旧写法拿完这一批
        # 就 cancel 其余，把仍在正常工作的 baidu/sogou 杀掉，导致明明有结果
        # 却报"所有后端不可用"（实测 0.00s 全灭的根因）。这里循环等到拿到
        # 非空结果、全部结束或总超时为止。
        pending = set(tasks.keys())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _TOTAL_TIMEOUT
        # 2026-12-24 质量竞速改造：旧"先非空即赢"实测会让百度 SEO 跳转页
        # （摘要全空）先回来直接获胜，稍晚归来的带摘要 searxng 结果被取消，
        # 模型对热点查询回答"找不到内容"（用户真实 query"今天有哪些热点"）。
        # 改为：首个非空结果后再收集 _QUALITY_GRACE_SECONDS 秒，然后按
        # "摘要覆盖率 + 条数 + searxng 加成"择优（_result_quality）。
        candidates: list[tuple[str, list]] = []
        first_at: float | None = None
        try:
            while pending:
                now = loop.time()
                remaining = deadline - now
                if remaining <= 0:
                    break
                if first_at is not None:
                    grace_left = first_at + _QUALITY_GRACE_SECONDS - now
                    if grace_left <= 0:
                        break
                    remaining = min(remaining, grace_left)
                done, pending = await asyncio.wait(
                    pending,
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for t in done:
                    try:
                        b_name, r = t.result()
                    except (asyncio.CancelledError, Exception):
                        continue
                    # 空列表不入候选（同旧版理由：空手而归不算赢）。
                    if r:
                        candidates.append((b_name, r))
                        if first_at is None:
                            first_at = loop.time()
        except Exception as e:  # pragma: no cover - 防御性兜底
            logger.warning("backend race loop aborted: %s", e)

        # 取消剩余任务
        for t in pending:
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass

        if candidates:
            used_backend, results = max(
                candidates, key=lambda cr: _result_quality(cr[0], cr[1])
            )

    if results is None:
        return {
            "error": (
                f"所有搜索后端均无结果（总时限 {_TOTAL_TIMEOUT}s）。"
                f"已尝试: {', '.join(b for b, _ in available)}"
            ),
            "query": query,
        }

    # Cache results
    _set_cache(query, backend, results)

    # 2026-12-09 空摘防御：实测 78% 的结果 snippet 为空，模型会误以为
    # 工具故障而无限重试（曾造成单轮搜索 200s+ 超时）。结果可用但摘要
    # 缺失时，明确指示模型基于标题/链接作答、不要重试或寻找"正文提取"
    # 工具（不存在）。
    out: dict[str, Any] = {
        "results": results,
        "count": len(results),
        "backend": used_backend,
        "query": query,
    }
    n_empty = sum(1 for r in results if not (r.get("snippet") or "").strip())
    if results and n_empty == len(results):
        out["note"] = (
            "所有结果的摘要均为空，这是搜索引擎反爬的正常现象，不是工具故障。"
            "请直接基于标题和链接回答，不要重复搜索，也不要寻找网页正文提取工具"
            "（本工具不提供该能力）。"
        )
    elif results and n_empty > 0:
        out["note"] = (
            f"{n_empty}/{len(results)} 条结果缺少摘要（反爬正常现象）。"
            "缺少摘要的条目请基于标题和链接作答，不要重试。"
        )
    return out
