# -*- coding: utf-8 -*-
"""Open API 认证依赖与错误助手（W1-5，SSE 死锁红线）。

验 key 走**路由依赖注入**，绝不进中间件（auth_middleware.py:17-24 有
SSE + BaseHTTPMiddleware 死锁注释实据）。错误响应统一 OpenAI 风格：
``{"error": {"code", "message", "type"}}``，HTTP 状态码对齐社区版方案 §2.4。
"""

from __future__ import annotations

import time
from collections import defaultdict, deque
from typing import Deque, Dict

from fastapi import Header, HTTPException
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from ...foundation.db.models.open_api_key import OpenApiKey
from . import keys as _keys


async def shaped_http_exception_handler(request, exc: StarletteHTTPException):
    """Open API 错误形态适配（W2）。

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


def open_error(status_code: int, code: str, message: str) -> HTTPException:
    """构造 OpenAI 风格错误（§2.4 错误码表）。"""
    return HTTPException(
        status_code=status_code,
        detail={"error": {"code": code, "message": message, "type": code}},
    )


# ── 每密钥滑动窗口限流（W2-8；进程内，单实例口径）──────────────
_RATE_WINDOW_SECONDS = 60.0
_rate_buckets: Dict[str, Deque[float]] = defaultdict(deque)


def check_rate_limit(key: OpenApiKey) -> None:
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
        raise open_error(429, "rate_limit_exceeded", "Too many requests")
    bucket.append(now)


def reset_rate_limits() -> None:  # 测试用
    _rate_buckets.clear()


async def require_open_api_key(
    x_api_key: str = Header(default="", alias="X-API-Key"),
) -> OpenApiKey:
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
    _keys.touch_last_used(row.id)
    return row