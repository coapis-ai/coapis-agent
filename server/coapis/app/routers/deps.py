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

"""Dependency install API — powers the「依赖与安装」console panel.

设计文档：``analysis/2026-12-27-扩展运行时安装机制方案设计.md``。

- ``GET  /deps/status``   各频道依赖安装状态 + 当前源配置（离线/镜像）
- ``POST /deps/install``  手动触发安装（按频道批量，或按单个包）
- ``GET  /deps/state``    结构化安装历史（install_state.json 原样）

权限：读走 ``channels:read``，装走 ``channels:update``（安装是频道配置
操作的延伸，且 enforce 白名单在 dep_hub 内二次把关）。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Body, Request

from coapis.utils.dep_hub import (
    get_channels_deps_status,
    install_channel_deps,
    install_package,
    load_install_state,
)

from ..permissions.decorators import require_permission

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/deps", tags=["deps"])


def _actor(request: Request) -> str:
    """从请求上下文取操作者标识（审计用）。"""
    try:
        user = getattr(request.state, "user", None)
        if isinstance(user, dict):
            return str(user.get("username") or user.get("id") or "api")
        if user is not None:
            name = getattr(user, "username", None) or getattr(user, "id", None)
            if name:
                return str(name)
    except Exception:
        pass
    return "api"


@router.get("/status")
@require_permission("channels:read")
async def deps_status(request: Request) -> Dict[str, Any]:
    """频道依赖安装状态 + 源配置概览。"""
    return get_channels_deps_status()


@router.get("/state")
@require_permission("channels:read")
async def deps_state(request: Request) -> Dict[str, Any]:
    """结构化安装历史（最近事件都在 packages 表里）。"""
    return load_install_state()


@router.post("/install")
@require_permission("channels:update")
async def deps_install(
    request: Request,
    payload: Dict[str, Any] = Body(...),
) -> Dict[str, Any]:
    """手动安装依赖。

    Body 二选一：
      - ``{"channel": "wecom"}``        安装该频道全部缺失依赖
      - ``{"manager": "pip", "spec": "requests>=2.31"}``  安装单个包
    """
    actor = _actor(request)
    channel = payload.get("channel")
    spec = payload.get("spec")
    manager = str(payload.get("manager") or "pip")
    if channel:
        result = await install_channel_deps(str(channel), actor=actor)
        logger.info(
            "[deps] install channel=%s actor=%s ok=%s",
            channel, actor, result.get("ok"),
        )
        return result
    if spec:
        result = await install_package(
            str(spec), manager, timeout=int(payload.get("timeout") or 300),
            actor=actor,
        )
        logger.info(
            "[deps] install %s:%s actor=%s ok=%s",
            manager, spec, actor, result.get("ok"),
        )
        return result
    return {"ok": False, "error": "需要 channel 或 spec 参数"}