# -*- coding: utf-8 -*-
"""0034: backfill columns of diverged tables (enterprise-deploy schema forks).

Background
    Enterprise deployments create their tables from ``02_schema.sql``; four
    tables share names with community models but their column sets diverged:

    * ``external_bindings`` — missing ``external_system`` / ``external_user_id``
      / ``display_name`` / ``email`` / ``extra_data``
    * ``external_systems``  — missing ``provider_id`` / ``extra_data``
    * ``users``             — missing ``salt`` / ``is_active`` / ``muga_key`` /
                              ``onboarding_completed`` / ``token_quota_monthly``
                              / ``token_used_monthly``
    * ``scenes``            — missing ``scene_id``

    Community ORM full-column SELECTs then hit missing columns →
    ``UndefinedColumn`` → 500 (root cause of the Open-API mode-B first-call
    failure; see GAPS.md §六). This migration aligns the four column sets
    with ``Base.metadata`` (``coapis.foundation.db.models``).

Design rules (dialect-neutral, 0002 precedent — never ``IF NOT EXISTS`` DDL):
    * Existence pre-check via ``sa.inspect(bind).get_columns()`` + plain
      ``op.add_column``. ``ADD COLUMN IF NOT EXISTS`` is PG-only syntax and
      would break community SQLite.
    * Columns that carry ``server_default`` in the model follow the model
      default (existing rows get the same value a fresh insert would).
    * Model-NOT-NULL **without** default (``external_system`` /
      ``external_user_id`` / ``provider_id`` / ``scene_id``) → added as
      **nullable without default**: NOT NULL + no default cannot be added to
      a table with existing rows on PostgreSQL. Existing rows keep NULL =
      honestly "unknown". The UNIQUE (external_system, external_user_id)
      treats multiple NULLs as non-conflicting (PG and SQLite alike).
    * Diverged PKs (``external_systems.provider_id``, ``scenes.scene_id``):
      the PK itself is NOT changed; a nullable column is added and backfilled
      once with ``col = CAST(id AS TEXT)`` (only when the table also has an
      ``id`` column).
    * Same-name column with a different type → ``raise`` (fail-fast, 0001
      lesson), never silently coerced.
    * Table absent → skipped (fresh installs are covered by 0001 create_all).

    Idempotent: re-running is a full no-op.

    UNIQUE index: created only when this migration actually added columns to
    ``external_bindings`` (diverged case; fresh community DBs already carry
    the model's ``UniqueConstraint``). Duplicate pairs are detected first —
    on duplicates the index is skipped with a warning instead of failing the
    migration.

DOWNGRADE WARNING: downgrade only drops what this migration added, i.e. it
is an emergency path for a *diverged* (enterprise) database. On community
databases these columns come from 0001 — do NOT run downgrade there.

Revision ID: 0034_fix_diverged_tables
Revises: 0033_usage_cached_tokens
Create Date: 2026-12-17
"""
import logging
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0034_fix_diverged_tables"
down_revision: Union[str, None] = "0033_usage_cached_tokens"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger(__name__)

# (column, type, nullable, server_default_sql or None)
_PENDING_COLUMNS = {
    "external_bindings": (
        ("external_system", sa.Text(), True, None),
        ("external_user_id", sa.Text(), True, None),
        ("display_name", sa.Text(), False, "''"),
        ("email", sa.Text(), False, "''"),
        ("extra_data", sa.Text(), False, "'{}'"),
    ),
    "external_systems": (
        ("provider_id", sa.Text(), True, None),
        ("extra_data", sa.Text(), False, "'{}'"),
    ),
    "users": (
        ("salt", sa.Text(), False, "''"),
        ("is_active", sa.Integer(), False, "1"),
        ("muga_key", sa.Text(), True, None),
        ("onboarding_completed", sa.Integer(), False, "1"),
        ("token_quota_monthly", sa.Integer(), False, "1000000"),
        ("token_used_monthly", sa.Integer(), False, "0"),
    ),
    "scenes": (
        ("scene_id", sa.Text(), True, None),
    ),
}

# One-time backfill: (table, new_col) — only when the table also has an
# ``id`` column (diverged tables keep their ``id`` PK; community tables
# never reach this branch because the column already exists).
_BACKFILLS = (
    ("external_systems", "provider_id"),
    ("scenes", "scene_id"),
)

_UNIQUE_INDEX = "ix_external_bindings_system_user"


def _columns(bind, table: str) -> dict:
    return {c["name"]: c for c in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    bindings_cols_added = False
    for table, cols in _PENDING_COLUMNS.items():
        if not sa.inspect(bind).has_table(table):
            continue  # fresh install: 0001 create_all owns the schema
        existing = _columns(bind, table)
        for name, col_type, nullable, server_default in cols:
            if name in existing:
                got = str(existing[name]["type"]).upper()
                want = str(col_type).upper()
                if got != want:
                    raise RuntimeError(
                        f"0034 abort: {table}.{name} exists with type {got!r}, "
                        f"expected {want!r} — manual inspection required"
                    )
                continue
            kwargs = {}
            if server_default is not None:
                kwargs["server_default"] = sa.text(server_default)
            op.add_column(
                table,
                sa.Column(name, col_type, nullable=nullable, **kwargs),
            )
            if table == "external_bindings":
                bindings_cols_added = True

    # One-time PK-equivalent backfill (diverged tables only).
    for table, col in _BACKFILLS:
        if not sa.inspect(bind).has_table(table):
            continue
        names = {c["name"] for c in _columns(bind, table).values()}
        if col not in names or "id" not in names:
            continue
        op.execute(
            sa.text(
                f"UPDATE {table} SET {col} = CAST(id AS TEXT) "
                f"WHERE {col} IS NULL"
            )
        )

    # UNIQUE index — only for the diverged case (this run added columns).
    if bindings_cols_added:
        names = {c["name"] for c in _columns(bind, "external_bindings").values()}
        if {"external_system", "external_user_id"} <= names:
            dup = bind.execute(
                sa.text(
                    "SELECT COUNT(*) FROM (SELECT 1 FROM external_bindings "
                    "WHERE external_system IS NOT NULL "
                    "AND external_user_id IS NOT NULL "
                    "GROUP BY external_system, external_user_id "
                    "HAVING COUNT(*) > 1) AS dup_pairs"
                )
            ).scalar()
            if dup:
                logger.warning(
                    "0034: %d duplicate (external_system, external_user_id) "
                    "pair(s) — unique index %s skipped (manual cleanup "
                    "required)",
                    dup,
                    _UNIQUE_INDEX,
                )
            else:
                op.execute(
                    sa.text(
                        f"CREATE UNIQUE INDEX IF NOT EXISTS {_UNIQUE_INDEX} "
                        "ON external_bindings (external_system, external_user_id)"
                    )
                )


def downgrade() -> None:
    bind = op.get_bind()
    op.execute(sa.text(f"DROP INDEX IF EXISTS {_UNIQUE_INDEX}"))
    for table, cols in _PENDING_COLUMNS.items():
        if not sa.inspect(bind).has_table(table):
            continue
        existing = {c["name"] for c in _columns(bind, table).values()}
        for name, _t, _nullable, _default in cols:
            if name in existing:
                op.drop_column(table, name)
