# -*- coding: utf-8 -*-
"""scenes: 场景资源绑定列（知识库 / 工具 / MCP / 模型）.

scenes 表此前只有 system_prompt + skills 两列被运行时消费。用户在场景里
指定"这个场景要用哪些知识库、哪些 MCP、用哪个模型"这件事**没有地方可存**
（SceneConfig 无字段、DB 无列），所以场景永远只是"提示词贴纸"——进去以后
该查的库查不到，该连的 MCP 也谈不上优先。

新增 4 列，语义统一为**优先，而非排他**：
    knowledge_bases  JSON 数组，绑定的知识库名/ID
    tools            JSON 数组，绑定的工具名
    mcp_servers      JSON 数组，绑定的 MCP 服务 key
    model            JSON 对象，{"provider_id": ..., "model": ...}

存量行不回填：默认空数组 / 空对象，行为与改造前完全一致。
运行时读侧（runner 场景装配）只有在非空时才改变装配策略。

Revision ID: 0031_scene_resources
Revises: 0030_usage_source
Create Date: 2026-11-30
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0031_scene_resources"
down_revision: Union[str, None] = "0030_usage_source"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLES = ("scenes",)


def upgrade() -> None:
    bind = op.get_bind()
    for table in _TABLES:
        existing = {
            row[1]
            for row in bind.execute(
                sa.text("PRAGMA table_info(%s)" % table)
            ).fetchall()
        }
        if not existing:
            continue
        for col, default in (
            ("knowledge_bases", "[]"),
            ("tools", "[]"),
            ("mcp_servers", "[]"),
            ("model", "{}"),
        ):
            if col in existing:
                continue
            op.add_column(
                table,
                sa.Column(
                    col, sa.Text(), nullable=False,
                    server_default=sa.text("'%s'" % default),
                ),
            )


def downgrade() -> None:
    bind = op.get_bind()
    for table in _TABLES:
        existing = {
            row[1]
            for row in bind.execute(
                sa.text("PRAGMA table_info(%s)" % table)
            ).fetchall()
        }
        for col in ("knowledge_bases", "tools", "mcp_servers", "model"):
            if col in existing:
                op.drop_column(table, col)
