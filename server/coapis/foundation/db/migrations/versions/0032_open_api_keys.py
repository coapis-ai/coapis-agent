# -*- coding: utf-8 -*-
"""open_api_keys: 对外 API 密钥台账（W1 认证与数据底座）.

列定义逐字承袭《智能体对外API_社区版执行方案_20261214.md》§3.1：
一把钥匙 = 属主用户 + 一个场景（scene_id 必填锁定）；明文不落库，
只存 SHA-256 哈希 + 前 8 位前缀。企业版侧 init SQL 登记以本迁移为准（E5）。

bool 默认值按方言分支（0031 先例）：SQLite 用 "0"/"1"，其余用 "false"/"true"。

Revision ID: 0032_open_api_keys
Revises: 0031_scene_resources
Create Date: 2026-12-14
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0032_open_api_keys"
down_revision: Union[str, None] = "0031_scene_resources"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    # 守卫（0006/0018 惯例）：0001_initial 按 ORM metadata 全量建表
    # （checkfirst），新库上本表已由 0001 建出；存量库缺表时才在这里补。
    if {"open_api_keys", "coapis_api_keys"} & set(sa.inspect(bind).get_table_names()):  # 0036 改名：新库经 0001 已带新名表，两个名字任一存在即跳过
        return
    is_sqlite = bind.dialect.name == "sqlite"
    bool_default = (lambda on: "1" if on else "0") if is_sqlite else (lambda on: "true" if on else "false")

    op.create_table(
        "open_api_keys",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False, server_default=""),
        sa.Column("scene_id", sa.Text(), nullable=False, server_default=""),
        sa.Column("owner_user", sa.Text(), nullable=False, server_default=""),
        sa.Column("key_hash", sa.Text(), nullable=False),
        sa.Column("key_prefix", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "map_users",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text(bool_default(False)),
        ),
        sa.Column("provider_id", sa.Text(), nullable=False, server_default=""),
        sa.Column("rate_limit_per_min", sa.Integer(), nullable=True),
        sa.Column("token_quota_monthly", sa.Integer(), nullable=True),
        sa.Column("ip_whitelist", sa.Text(), nullable=False, server_default=""),
        sa.Column("origin_whitelist", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text(bool_default(True)),
        ),
        sa.Column("expires_at", sa.Float(), nullable=True),
        sa.Column("created_by", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.Float(), nullable=False, server_default=sa.text("0")),
        sa.Column("last_used_at", sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("uq_open_api_keys_key_hash", "open_api_keys", ["key_hash"], unique=True)
    op.create_index("ix_open_api_keys_scene", "open_api_keys", ["scene_id"])


def downgrade() -> None:
    op.drop_index("ix_open_api_keys_scene", table_name="open_api_keys")
    op.drop_index("uq_open_api_keys_key_hash", table_name="open_api_keys")
    op.drop_table("open_api_keys")