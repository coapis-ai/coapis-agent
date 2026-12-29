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

2026-12-01 补方言判断：原实现无条件执行 PRAGMA，而 PRAGMA 是 SQLite 专有语法，
连 PostgreSQL 时启动期直接抛 syntax error 导致服务起不来。沿用 0029 已确立的
"按 bind.dialect.name 分支"约定：SQLite 走 PRAGMA，其余走 information_schema；
列类型 SQLite 用 TEXT 存 JSON 字符串、其余用 JSON 类型。
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0031_scene_resources"
down_revision: Union[str, None] = "0030_usage_source"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLES = ("scenes",)
_COLUMNS = (
    ("knowledge_bases", "[]"),
    ("tools", "[]"),
    ("mcp_servers", "[]"),
    ("model", "{}"),
)


def _existing_columns(bind, table: str) -> set:
    """表内已有的列名（兼容 SQLite 与 PostgreSQL 等）。"""
    if bind.dialect.name == "sqlite":
        return {
            row[1]
            for row in bind.execute(sa.text("PRAGMA table_info(%s)" % table)).fetchall()
        }
    return {
        row[0]
        for row in bind.execute(
            sa.text(
                "select column_name from information_schema.columns "
                "where table_name = :table"
            ),
            {"table": table},
        ).fetchall()
    }


def upgrade() -> None:
    bind = op.get_bind()
    is_sqlite = bind.dialect.name == "sqlite"
    for table in _TABLES:
        existing = _existing_columns(bind, table)
        if not existing:
            continue
        for col, default in _COLUMNS:
            if col in existing:
                continue
            if is_sqlite:
                # SQLite 无原生 JSON 类型，用 TEXT 存 JSON 字符串。
                op.add_column(
                    table,
                    sa.Column(
                        col, sa.Text(), nullable=False,
                        server_default=sa.text("'%s'" % default),
                    ),
                )
            else:
                # PG 等：用 JSON 类型，与 ORM/建表脚本一致；允许 NULL 兼容存量写法。
                op.add_column(
                    table,
                    sa.Column(
                        col, sa.JSON(), nullable=True,
                        server_default=sa.text("'%s'" % default),
                    ),
                )


def downgrade() -> None:
    bind = op.get_bind()
    for table in _TABLES:
        existing = _existing_columns(bind, table)
        for col, _default in _COLUMNS:
            if col in existing:
                op.drop_column(table, col)
