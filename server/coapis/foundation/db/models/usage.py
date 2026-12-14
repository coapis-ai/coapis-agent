# -*- coding: utf-8 -*-
"""Usage-domain models: point_transactions / token_usage.

Mirrors ``community_schema.sql`` exactly (see ``models/user.py`` header for
the nullability / default conventions).
"""

from __future__ import annotations

from typing import Optional

from sqlalchemy import Boolean, Index, Integer, REAL, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from ..base import BaseRow


class PointTransaction(BaseRow):
    __tablename__ = "point_transactions"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, nullable=False
    )
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    balance_after: Mapped[int] = mapped_column(Integer, nullable=False)
    transaction_type: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[Optional[str]] = mapped_column(Text)
    reference_id: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[Optional[float]] = mapped_column(REAL)

    __table_args__ = (Index("idx_points_user", "user_id"),)


class TokenUsage(BaseRow):
    __tablename__ = "token_usage"

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, autoincrement=True, nullable=False
    )
    user_id: Mapped[str] = mapped_column(Text, nullable=False)
    username: Mapped[Optional[str]] = mapped_column(Text)
    agent_id: Mapped[Optional[str]] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    input_tokens: Mapped[Optional[int]] = mapped_column(
        Integer, default=0, server_default=text("0")
    )
    output_tokens: Mapped[Optional[int]] = mapped_column(
        Integer, default=0, server_default=text("0")
    )
    total_tokens: Mapped[Optional[int]] = mapped_column(
        Integer, default=0, server_default=text("0")
    )
    cost_cents: Mapped[Optional[float]] = mapped_column(
        REAL, default=0.0, server_default=text("0")
    )
    created_at: Mapped[Optional[float]] = mapped_column(REAL)

    # 逐轮明细列（0026，QwenPaw 借鉴 B1）：旧聚合面行 NULL = 诚实缺项。
    provider_id: Mapped[Optional[str]] = mapped_column(Text)
    session_id: Mapped[Optional[str]] = mapped_column(Text)
    chat_id: Mapped[Optional[str]] = mapped_column(Text)
    turn_index: Mapped[Optional[int]] = mapped_column(Integer)
    latency_ms: Mapped[Optional[int]] = mapped_column(Integer)
    stream_interrupted: Mapped[Optional[bool]] = mapped_column(Boolean)

    # 调用来源（0030）：哪条链路烧的 token。旧行 NULL = 诚实缺项，
    # 读面只按相等值过滤，未知不等于零。
    source: Mapped[Optional[str]] = mapped_column(Text)
    # 缓存读命中（ChatUsage.cache_input_tokens，0033）；仅对账拆分，
    # 不参与 total 口径（input_tokens 本身已含缓存读写）。存量 NULL。
    cached_tokens: Mapped[Optional[int]] = mapped_column(Integer)

    __table_args__ = (
        Index("idx_token_usage_user", "user_id"),
        Index("idx_token_usage_created", "created_at"),
        Index("idx_token_usage_scope", "username", "session_id", "chat_id", "turn_index"),
        Index("idx_token_usage_source", "source", "created_at"),
    )
