# -*- coding: utf-8 -*-
# Copyright 2026 蜜蜂 & CoApis Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Admin open-api keys router — 对外 API 密钥生命周期管理（W3-1）.

管理端走 BUC/JWT + ``admin:admin`` 权限；对外 v1 走 X-API-Key。两套互不干扰。
明文密钥仅创建/轮换时返回一次，列表与详情一律只回 ``key_prefix + "…"``。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException, Query, Request
from pydantic import BaseModel

from ...permissions import require_permission
from ....foundation.db.engine import get_session_factory
from ....foundation.db.models.coapis_api_key import CoapisApiKey

logger = logging.getLogger(__name__)

router = APIRouter(tags=["admin/open-keys"])


def _to_dict(row: CoapisApiKey) -> Dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "scene_id": row.scene_id,
        "owner_user": row.owner_user,
        "key_prefix": row.key_prefix,
        "map_users": row.map_users,
        "provider_id": row.provider_id,
        "rate_limit_per_min": row.rate_limit_per_min,
        "token_quota_monthly": row.token_quota_monthly,
        "ip_whitelist": row.ip_whitelist,
        "origin_whitelist": row.origin_whitelist,
        "enabled": row.enabled,
        "expires_at": row.expires_at,
        "created_by": row.created_by,
        "created_at": row.created_at,
        "last_used_at": row.last_used_at,
    }


def _get_row(key_id: str) -> CoapisApiKey:
    factory = get_session_factory()
    with factory() as session:
        row = session.get(CoapisApiKey, key_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Key not found")
        session.expunge(row)
        return row


# ── 请求模型 ────────────────────────────────────────────────────
class OpenKeyCreate(BaseModel):
    name: str
    scene_id: str
    owner_user: str = ""
    map_users: bool = False
    provider_id: str = ""
    rate_limit_per_min: Optional[int] = None
    token_quota_monthly: Optional[int] = None
    ip_whitelist: str = ""
    origin_whitelist: str = ""
    expires_at: Optional[float] = None


class OpenKeyUpdate(BaseModel):
    name: Optional[str] = None
    map_users: Optional[bool] = None
    provider_id: Optional[str] = None
    rate_limit_per_min: Optional[int] = None
    token_quota_monthly: Optional[int] = None
    ip_whitelist: Optional[str] = None
    origin_whitelist: Optional[str] = None
    enabled: Optional[bool] = None
    expires_at: Optional[float] = None


# ── 端点 ────────────────────────────────────────────────────────
@router.get("/admin/open-keys")
@require_permission("admin:admin")
async def list_open_keys(
    request: Request,
    scene_id: Optional[str] = Query(None),
    include_disabled: bool = Query(False),
) -> Dict[str, Any]:
    """列出密钥（明文不回，仅前缀）."""
    factory = get_session_factory()
    with factory() as session:
        q = session.query(CoapisApiKey)
        if scene_id:
            q = q.filter(CoapisApiKey.scene_id == scene_id)
        if not include_disabled:
            q = q.filter(CoapisApiKey.enabled.is_(True))
        rows = q.order_by(CoapisApiKey.created_at.desc()).all()
        return {"keys": [_to_dict(r) for r in rows], "total": len(rows)}


@router.post("/admin/open-keys")
@require_permission("admin:admin")
async def create_open_key(
    request: Request,
    payload: OpenKeyCreate = Body(...),
) -> Dict[str, Any]:
    """创建密钥，明文仅返回一次."""
    from ....app.coapis_api import keys as keys_mod

    username = getattr(getattr(request.state, "user_info", None), "username", "") or ""
    # 模式 A 属主必填（与 UI 契约一致）：否则 chat 恒 500 "no owner_user"
    if not payload.map_users and not (payload.owner_user or "").strip():
        raise HTTPException(
            status_code=400,
            detail="owner_user is required when map_users is false (mode A)",
        )
    plain = keys_mod.create_key(
        name=payload.name,
        scene_id=payload.scene_id,
        owner_user=payload.owner_user,
        created_by=username,
        map_users=payload.map_users,
        provider_id=payload.provider_id,
        rate_limit_per_min=payload.rate_limit_per_min,
        token_quota_monthly=payload.token_quota_monthly,
        ip_whitelist=payload.ip_whitelist,
        origin_whitelist=payload.origin_whitelist,
        expires_at=payload.expires_at,
    )
    return {"api_key": plain, "key_prefix": plain[:8], "warning": "Show once; cannot be retrieved later"}


@router.patch("/admin/open-keys/{key_id}")
@require_permission("admin:admin")
async def update_open_key(
    key_id: str,
    request: Request,
    payload: OpenKeyUpdate = Body(...),
) -> Dict[str, Any]:
    """部分更新（name/限额/白名单/有效期/启停）."""
    factory = get_session_factory()
    with factory() as session:
        row = session.get(CoapisApiKey, key_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Key not found")
        data = payload.model_dump(exclude_unset=True)
        for field, value in data.items():
            setattr(row, field, value)
        session.commit()
        session.refresh(row)
        return _to_dict(row)


@router.post("/admin/open-keys/{key_id}/rotate")
@require_permission("admin:admin")
async def rotate_open_key(key_id: str, request: Request) -> Dict[str, Any]:
    """轮换密钥：生成新明文、重置哈希/前缀、清 last_used_at，旧明文即刻失效."""
    from ....app.coapis_api import keys as keys_mod

    plain, key_hash, key_prefix, _ = keys_mod.generate_api_key()
    factory = get_session_factory()
    with factory() as session:
        row = session.get(CoapisApiKey, key_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Key not found")
        row.key_hash = key_hash
        row.key_prefix = key_prefix
        row.last_used_at = None
        session.commit()
    return {"api_key": plain, "key_prefix": key_prefix, "warning": "Show once; old key is now invalid"}


@router.delete("/admin/open-keys/{key_id}")
@require_permission("admin:admin")
async def delete_open_key(key_id: str, request: Request) -> Dict[str, Any]:
    """删除密钥."""
    factory = get_session_factory()
    with factory() as session:
        row = session.get(CoapisApiKey, key_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Key not found")
        session.delete(row)
        session.commit()
    return {"deleted": True, "id": key_id}