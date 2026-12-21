# -*- coding: utf-8 -*-
"""对外 API 密钥台账（coapis_api_keys，W1）。

一把钥匙 = 属主用户 + 一个场景（scene_id 必填锁定），请求方不可切换能力。
明文密钥永不落库：只存 SHA-256 哈希 + 前 8 位前缀（列表展示 ``cak-ab12…``）。
列定义逐字承袭《智能体对外API_社区版执行方案_20261214.md》§3.1；
企业版侧 init SQL 登记以本表为准（执行计划配合项 E5）。

时间用 epoch **float**（与 decision_events / token_usage 台账同域约定）。
"""

from __future__ import annotations

from sqlalchemy import Boolean, Float, Index, Integer, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from ..base import BaseRow


class CoapisApiKey(BaseRow):
    """对外 API 密钥行。"""

    __tablename__ = "coapis_api_keys"

    # 主键（uuid4 hex）
    id: Mapped[str] = mapped_column(Text, primary_key=True, nullable=False)

    # 场景名（如「OA 智能客服」），管理列表展示用
    name: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")

    # 场景实体：密钥只能调用该场景；必填锁定，无「空=默认」回退
    scene_id: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")

    # 模式 A 属主用户；模式 B 时为建号父账号
    owner_user: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")

    # SHA-256 哈希（明文不落库）
    key_hash: Mapped[str] = mapped_column(Text, nullable=False)

    # 前 8 位前缀（展示 cak-ab12…）
    key_prefix: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")

    # 终端用户映射开关（模式 B）
    map_users: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))

    # 关联外部系统（绑定表 provider 字段来源）
    provider_id: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")

    # 每密钥限额（模式 B 下为汇总限额）；NULL = 不限
    rate_limit_per_min: Mapped[int] = mapped_column(Integer, nullable=True)
    token_quota_monthly: Mapped[int] = mapped_column(Integer, nullable=True)

    # 可选 CIDR 列表 / embed 凭证域名白名单；纯 API 密钥可留空
    ip_whitelist: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    origin_whitelist: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")

    # 开关与有效期（epoch float；NULL = 永不过期）
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("1"))
    expires_at: Mapped[float] = mapped_column(Float, nullable=True)

    # 管理字段
    created_by: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    created_at: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default=text("0"))
    last_used_at: Mapped[float] = mapped_column(Float, nullable=True)

    __table_args__ = (
        Index("uq_coapis_api_keys_key_hash", "key_hash", unique=True),
        Index("ix_coapis_api_keys_scene", "scene_id"),
    )