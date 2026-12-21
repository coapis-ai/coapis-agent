# -*- coding: utf-8 -*-
"""对外 API 密钥服务：生成 / 哈希 / 查取（W1-2、W1-5）.

规范（社区版执行方案 §3.1）：明文 ``cak-`` + 43 位随机、仅创建时展示一次；
落库只存 SHA-256 哈希 + 前 8 位前缀。仓储层为社区版默认实现，
企业版注入接缝预留于 create_key / get_by_plain 的调用点（不实现企业版侧）。
"""

from __future__ import annotations

import hashlib
import secrets
import time
import uuid
from typing import Optional, Tuple

from ...foundation.db.engine import get_session_factory
from ...foundation.db.models.coapis_api_key import CoapisApiKey

KEY_PREFIX = "cak-"
KEY_BODY_LEN = 43


def sha256_hex(plain: str) -> str:
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


def generate_api_key() -> Tuple[str, str, str, str]:
    """生成新密钥，返回 (明文, sha256 哈希, 前 8 位前缀, 行 id)."""
    plain = KEY_PREFIX + secrets.token_urlsafe(32)[:KEY_BODY_LEN]
    return plain, sha256_hex(plain), plain[:8], uuid.uuid4().hex


def create_key(
    name: str,
    scene_id: str,
    owner_user: str,
    created_by: str = "",
    map_users: bool = False,
    provider_id: str = "",
    rate_limit_per_min: Optional[int] = None,
    token_quota_monthly: Optional[int] = None,
    ip_whitelist: str = "",
    origin_whitelist: str = "",
    expires_at: Optional[float] = None,
) -> str:
    """建密钥行，返回明文（仅创建时可见一次）."""
    plain, key_hash, key_prefix, row_id = generate_api_key()
    factory = get_session_factory()
    with factory() as session:
        session.add(
            CoapisApiKey(
                id=row_id,
                name=name,
                scene_id=scene_id,
                owner_user=owner_user,
                key_hash=key_hash,
                key_prefix=key_prefix,
                map_users=map_users,
                provider_id=provider_id,
                rate_limit_per_min=rate_limit_per_min,
                token_quota_monthly=token_quota_monthly,
                ip_whitelist=ip_whitelist,
                origin_whitelist=origin_whitelist,
                enabled=True,
                expires_at=expires_at,
                created_by=created_by,
                created_at=time.time(),
            )
        )
        session.commit()
    return plain


def get_by_plain(plain: str) -> Optional[CoapisApiKey]:
    """按明文密钥查行（哈希命中）；未命中返回 None."""
    if not plain:
        return None
    target = sha256_hex(plain)
    factory = get_session_factory()
    with factory() as session:
        return session.query(CoapisApiKey).filter(CoapisApiKey.key_hash == target).one_or_none()


def touch_last_used(key_id: str) -> None:
    factory = get_session_factory()
    with factory() as session:
        row = session.get(CoapisApiKey, key_id)
        if row is not None:
            row.last_used_at = time.time()
            session.commit()