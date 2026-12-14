# -*- coding: utf-8 -*-
"""对外 v1 路由（W1 占位 + W2 聊天核心）.

红线（社区版执行方案 §七-4）：验 key 走**路由依赖注入**，绝不进中间件
（SSE 与 BaseHTTPMiddleware 死锁坑，auth_middleware.py:17-24 有注释实据）。
白名单在 constant.PUBLIC_PREFIXES 登记 ``/api/open/v1``（中间件放行），
认证由本文件的 require_open_api_key 依赖独立完成。
"""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Header, HTTPException

from ...foundation.db.models.open_api_key import OpenApiKey
from . import keys as _keys

router = APIRouter(prefix="/open/v1", tags=["open-api"])


def _invalid_key(message: str = "invalid or disabled API key") -> None:
    raise HTTPException(status_code=401, detail={"code": "invalid_api_key", "message": message})


async def require_open_api_key(
    x_api_key: str = Header(default="", alias="X-API-Key"),
) -> OpenApiKey:
    """X-API-Key 验 key 依赖：无效/停用/过期一律 401 invalid_api_key."""
    if not x_api_key:
        _invalid_key("missing API key")
    row = _keys.get_by_plain(x_api_key)
    if row is None:
        _invalid_key()
    if not row.enabled:
        _invalid_key("API key disabled")
    if row.expires_at is not None and row.expires_at < time.time():
        _invalid_key("API key expired")
    _keys.touch_last_used(row.id)
    return row


@router.get("/scene")
async def get_scene(key: OpenApiKey = Depends(require_open_api_key)) -> dict:
    """占位端点：验 key 通过后返回密钥绑定信息（W1 验收用；W3 补场景详情）."""
    return {
        "key_id": key.id,
        "key_name": key.name,
        "scene_id": key.scene_id,
        "owner_user": key.owner_user,
        "map_users": key.map_users,
        "status": "placeholder",
    }