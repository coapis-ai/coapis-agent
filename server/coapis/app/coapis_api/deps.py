# -*- coding: utf-8 -*-
"""CoApis API 认证依赖与错误助手（W1-5，SSE 死锁红线）。

验 key 走**路由依赖注入**，绝不进中间件（auth_middleware.py:17-24 有
SSE + BaseHTTPMiddleware 死锁注释实据）。错误响应统一 OpenAI 风格：
``{"error": {"code", "message", "type"}}``，HTTP 状态码对齐社区版方案 §2.4。
"""

from __future__ import annotations

import ipaddress
import re
import time
from collections import defaultdict, deque
from typing import Deque, Dict

from fastapi import Header, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from ...foundation.db.models.coapis_api_key import CoapisApiKey
from . import keys as _keys


async def shaped_http_exception_handler(request, exc: StarletteHTTPException):
    """CoApis API 错误形态适配（W2）。

    open_error 的 detail 是 ``{"error": {code,message,type}}``（OpenAI 风格，
    对外契约）；FastAPI 默认会再包一层 ``{"detail": ...}``。此处仅对
    「detail 为含 error 键的 dict」改写为顶层 ``{"error": ...}``，
    其余 HTTPException 保持框架默认形态，不影响既有前端。
    _app.py 与各 mini-app 测试 fixture 共用本函数（单一来源）。
    """
    detail = exc.detail
    if isinstance(detail, dict) and "error" in detail:
        return JSONResponse(
            status_code=exc.status_code,
            content=detail,
            headers=getattr(exc, "headers", None),
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": detail},
        headers=getattr(exc, "headers", None),
    )


def open_error(
    status_code: int, code: str, message: str, headers: dict | None = None
) -> HTTPException:
    """构造 OpenAI 风格错误（§2.4 错误码表）。"""
    return HTTPException(
        status_code=status_code,
        detail={"error": {"code": code, "message": message, "type": code}},
        headers=headers,
    )


# ── 每密钥滑动窗口限流（W2-8；进程内，单实例口径）──────────────
_RATE_WINDOW_SECONDS = 60.0
_rate_buckets: Dict[str, Deque[float]] = defaultdict(deque)


def check_rate_limit(key: CoapisApiKey) -> None:
    """超过 rate_limit_per_min → 429 rate_limit_exceeded（带 Retry-After）。"""
    limit = key.rate_limit_per_min
    if not limit or limit <= 0:
        return
    now = time.monotonic()
    bucket = _rate_buckets[key.id]
    while bucket and now - bucket[0] > _RATE_WINDOW_SECONDS:
        bucket.popleft()
    if len(bucket) >= limit:
        retry_after = int(_RATE_WINDOW_SECONDS - (now - bucket[0])) + 1
        raise open_error(
            429,
            "rate_limit_exceeded",
            "Too many requests",
            headers={"Retry-After": str(retry_after)},
        )
    bucket.append(now)


def reset_rate_limits() -> None:  # 测试用
    _rate_buckets.clear()


def _parse_whitelist(raw: str) -> list:
    return [p for p in re.split(r"[,\s]+", (raw or "").strip()) if p]


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for") or ""
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else ""


def _ip_allowed(ip: str, raw: str) -> bool:
    """IP 白名单：空=不限；支持单 IP 与 CIDR 网段；取不到 IP 时拒绝."""
    allowed = _parse_whitelist(raw)
    if not allowed:
        return True
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    for entry in allowed:
        try:
            if "/" in entry:
                if addr in ipaddress.ip_network(entry, strict=False):
                    return True
            elif entry == ip:
                return True
        except ValueError:
            continue
    return False


def _origin_allowed(request: Request, raw: str) -> bool:
    """Origin 白名单：空=不限；Origin 缺失时回退 Referer 的 scheme://host."""
    allowed = _parse_whitelist(raw)
    if not allowed:
        return True
    origin = (request.headers.get("origin") or "").rstrip("/")
    if not origin:
        ref = request.headers.get("referer") or ""
        m = re.match(r"(https?://[^/]+)", ref)
        origin = m.group(1).rstrip("/") if m else ""
    if not origin:
        return False
    for entry in allowed:
        entry = entry.rstrip("/")
        if origin == entry:
            return True
        # 允许裸 host[:port] 写法：比 host 部分
        if origin.split("://", 1)[-1] == entry.split("://", 1)[-1]:
            return True
    return False


async def require_coapis_api_key(
    request: Request,
    x_api_key: str = Header(default="", alias="X-API-Key"),
) -> CoapisApiKey:
    """X-API-Key 验 key 依赖：无效/停用/过期一律 401 invalid_api_key."""
    if not x_api_key:
        raise open_error(401, "invalid_api_key", "Missing API key")
    row = _keys.get_by_plain(x_api_key)
    if row is None:
        raise open_error(401, "invalid_api_key", "Invalid API key")
    if not row.enabled:
        raise open_error(401, "invalid_api_key", "API key disabled")
    if row.expires_at is not None and row.expires_at < time.time():
        raise open_error(401, "invalid_api_key", "API key expired")
    # 白名单闸门（列早已落库但此前无人执行，2026-12-16 审查实锤）
    if not _ip_allowed(_client_ip(request), row.ip_whitelist):
        raise open_error(403, "ip_not_whitelisted", "Client IP is not in the key whitelist")
    if not _origin_allowed(request, row.origin_whitelist):
        raise open_error(403, "origin_not_whitelisted", "Origin is not in the key whitelist")
    # 限流前移至依赖：覆盖全部对外端点（此前仅 chat 设防，/scene 等裸奔）
    check_rate_limit(row)
    _keys.touch_last_used(row.id)
    return row