# -*- coding: utf-8 -*-
"""对外 v1 路由：场景信息 / 聊天补全 / 中断 / 用量 / 文件.

红线（社区版执行方案 §七-4）：验 key 走**路由依赖注入**，绝不进中间件
（SSE 与 BaseHTTPMiddleware 死锁坑，auth_middleware.py:17-24 有注释实据）。
白名单在 constant.PUBLIC_PREFIXES 登记 ``/api/coapisapi/v1``（中间件放行），
认证由 deps.require_coapis_api_key 依赖独立完成。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ...foundation.db.models.coapis_api_key import CoapisApiKey
from .deps import require_coapis_api_key

router = APIRouter(prefix="/coapisapi/v1", tags=["coapis-api"])


@router.get("/scene")
async def get_scene(key: CoapisApiKey = Depends(require_coapis_api_key)) -> dict:
    """密钥绑定信息 + 场景详情.

    ``scene`` 为 null 表示场景不存在（key 绑了一个被删除的场景）；
    场景被停用（status != active）时 ``status`` 透出 ``disabled``。
    """
    from ..routers.scenes import get_scene_service

    scene_detail: dict | None = None
    scene_status = "missing"
    try:
        config = get_scene_service().get_scene(key.scene_id)
    except Exception:  # 场景服务不可用不拖垮密钥信息
        config = None
    if config is not None:
        scene_detail = {
            "id": config.id,
            "name": config.name,
            "description": config.description,
            "skills": config.skills,
            "status": config.status,
        }
        scene_status = config.status if config.status == "active" else "disabled"
    return {
        "key_id": key.id,
        "key_name": key.name,
        "scene_id": key.scene_id,
        "owner_user": key.owner_user,
        "map_users": key.map_users,
        "status": scene_status,
        "scene": scene_detail,
    }


# 聊天补全 / 中断 / 用量 / 文件端点（实现在 chat.py 与 files_api.py）
from .chat import open_chat_completions, open_stop, open_usage  # noqa: E402
from .files_api import open_files_list, open_files_upload  # noqa: E402

router.add_api_route(
    "/chat/completions",
    open_chat_completions,
    methods=["POST"],
    name="open_chat_completions",
)
router.add_api_route("/chat/stop", open_stop, methods=["POST"], name="open_stop")
router.add_api_route("/usage", open_usage, methods=["GET"], name="open_usage")
router.add_api_route(
    "/files", open_files_upload, methods=["POST"], name="open_files_upload"
)
router.add_api_route(
    "/files/list", open_files_list, methods=["GET"], name="open_files_list"
)