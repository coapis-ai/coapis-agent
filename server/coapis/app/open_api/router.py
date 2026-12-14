# -*- coding: utf-8 -*-
"""对外 v1 路由（W1 占位 + W2 聊天/文件/用量）.

红线（社区版执行方案 §七-4）：验 key 走**路由依赖注入**，绝不进中间件
（SSE 与 BaseHTTPMiddleware 死锁坑，auth_middleware.py:17-24 有注释实据）。
白名单在 constant.PUBLIC_PREFIXES 登记 ``/api/open/v1``（中间件放行），
认证由 deps.require_open_api_key 依赖独立完成。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ...foundation.db.models.open_api_key import OpenApiKey
from .deps import require_open_api_key

router = APIRouter(prefix="/open/v1", tags=["open-api"])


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


# W2：聊天核心 / 文件 / 用量
from .chat import open_chat_completions, open_usage  # noqa: E402
from .files_api import open_files_list, open_files_upload  # noqa: E402

router.add_api_route(
    "/chat/completions",
    open_chat_completions,
    methods=["POST"],
    name="open_chat_completions",
)
router.add_api_route("/usage", open_usage, methods=["GET"], name="open_usage")
router.add_api_route(
    "/files", open_files_upload, methods=["POST"], name="open_files_upload"
)
router.add_api_route(
    "/files/list", open_files_list, methods=["GET"], name="open_files_list"
)