# -*- coding: utf-8 -*-
"""token_usage: cached_tokens 列（W2-8 缓存命中口径）.

agentscope ChatUsage 的 ``input_tokens`` 本身就**包含**缓存读写
（cache_input_tokens + cache_creation_input_tokens），此前落库后缓存命中
与全新输入不可区分，对外 API 的「命中缓存不重复计费」无从对账。
补 cached_tokens 列记 **缓存读命中**（ChatUsage.cache_input_tokens），
仅作展示与对账拆分——**不改 total 口径、不产生新计费**。

存量行不回填（NULL = 未知，诚实缺项，0030 同口径）。

Revision ID: 0033_usage_cached_tokens
Revises: 0032_open_api_keys
Create Date: 2026-12-14
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0033_usage_cached_tokens"
down_revision: Union[str, None] = "0032_open_api_keys"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _existing_columns(table: str) -> set:
    insp = sa.inspect(op.get_bind())
    return {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    cols = _existing_columns("token_usage")
    if "cached_tokens" not in cols:
        op.add_column(
            "token_usage",
            sa.Column("cached_tokens", sa.Integer(), nullable=True),
        )


def downgrade() -> None:
    if "cached_tokens" in _existing_columns("token_usage"):
        op.drop_column("token_usage", "cached_tokens")