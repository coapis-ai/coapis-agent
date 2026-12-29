# -*- coding: utf-8 -*-
"""0035: scenes.sort_order — manual list ordering weight.

Background
    场景管理弹窗只有名称/图标/描述等字段，列表顺序写死
    ``ORDER BY created_at ASC, scene_id ASC``（见 SqliteSceneRepository.list_scenes），
    管理员无法把常用场景置顶。本迁移给 ``scenes`` 增加 ``sort_order``
    INTEGER NOT NULL DEFAULT 0，列表排序改为
    ``sort_order ASC, created_at ASC, scene_id ASC``（小值在前，
    同值回退创建时间）。

Design rules (0034 precedent — dialect-neutral):
    * 存在性预检 ``sa.inspect(bind).get_columns()`` + 普通 ``op.add_column``；
      不用 ``ADD COLUMN IF NOT EXISTS``（PG-only 语法，会炸社区 SQLite）。
    * 带 server_default 的 NOT NULL 列可以直接 ADD（存量行自动填 0），
      社区 SQLite 与企业 PostgreSQL 同一路径。
    * 幂等：重复执行是 no-op。

Revision ID: 0035_scenes_sort_order
Revises: 0034_fix_diverged_tables
Create Date: 2026-12-18
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0035_scenes_sort_order"
down_revision: Union[str, None] = "0034_fix_diverged_tables"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table("scenes"):
        return  # fresh install: 0001 create_all 由 ORM metadata 带上新列
    existing = {c["name"] for c in sa.inspect(bind).get_columns("scenes")}
    if "sort_order" in existing:
        return
    op.add_column(
        "scenes",
        sa.Column(
            "sort_order",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table("scenes"):
        return
    existing = {c["name"] for c in sa.inspect(bind).get_columns("scenes")}
    if "sort_order" not in existing:
        return
    op.drop_column("scenes", "sort_order")