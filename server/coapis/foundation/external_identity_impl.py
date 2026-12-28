# -*- coding: utf-8 -*-
"""SQLAlchemy external-identity repository (SSO bindings + external systems).

The SQLAlchemy successor of ``external_identity_store_sqlite.py`` — same
public interface, same dict contracts, same DDL (``external_bindings`` /
``external_systems`` mirror ``community_schema.sql`` column-for-column).

Dialect-neutral (D-13): no ``sqlite3`` specifics, no ``ON CONFLICT`` —
upserts are select-then-update-or-insert inside one session transaction,
which behaves identically on SQLite and PostgreSQL.

Wiring: ``RepositoryFactory.initialize()`` creates this store for
community deployments. All reads/writes go through the shared global
engine (``coapis.foundation.db.engine``).

Binding row mapping (DB columns ↔ community JSON keys) — unchanged:
    external_system  ↔ provider
    external_user_id ↔ external_id
    display_name     ↔ external_name
    extra_data       ↔ original community dict (lossless round-trip)
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import delete, select

from .db.engine import get_session
from .db.models.external import ExternalBinding, ExternalSystem

logger = logging.getLogger(__name__)

# ── 键名契约（与旧 SqliteExternalIdentityStore 完全一致）──────────────

_COLUMN_KEYS = (
    "user_id", "provider", "external_id",
    "external_name", "display_name", "email", "created_at",
    # B 方案：外部系统 token 四个字段是一等公民列，不进 extra_data
    "token", "refresh_token", "expires_at", "token_updated_at",
)

# (DB 列名, dict 键) — token 字段的列↔dict 双向映射
_TOKEN_FIELD_MAP = (
    ("external_access_token", "token"),
    ("external_refresh_token", "refresh_token"),
    ("token_expires_at", "expires_at"),
    ("token_updated_at", "token_updated_at"),
)

# ── 域A：external_systems 表字段 ─────────────────────────────
_SYSTEMS_COLUMNS = (
    "provider_id", "name", "icon", "description", "login_type", "sso",
    "status", "show_on_login", "display_order", "user_mapping", "client_id",
    "credential", "auth_mode", "base_urls", "identity_token_ttl", "extra_data",
    "created_at", "updated_at",
)
# 顶层直接映射到列的字段；其余（如 shared_secret_use_global / shared_secret）进 extra_data
_SYSTEMS_DIRECT = {
    "provider_id", "name", "icon", "description", "login_type", "sso",
    "status", "show_on_login", "display_order", "user_mapping", "client_id",
    "credential", "auth_mode", "base_urls", "identity_token_ttl",
    "created_at", "updated_at",
}


# NOT NULL 列的缺省值 —— 必须与 models/external.py 的 ``default`` 一致。
# 缺失字段不能填 None：``external_systems`` 除 identity_token_ttl 外全部 NOT NULL，
# 填 None 会让 INSERT 抛 IntegrityError（实测 save_systems 传入不含 icon 的
# dict 即 500）。identity_token_ttl 是唯一可空列，故不进此表。
_SYSTEMS_NOT_NULL_DEFAULTS = {
    "name": "",
    "icon": "",
    "description": "",
    "login_type": "password",
    "client_id": "",
    "auth_mode": "",
}


def _sys_dumps(value: Any, kind: str) -> str:
    if value is None:
        value = [] if kind == "list" else {}
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return json.dumps([] if kind == "list" else {}, ensure_ascii=False)


def _sys_loads(text: Optional[str], kind: str) -> Any:
    if text is None or text == "":
        return [] if kind == "list" else {}
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return [] if kind == "list" else {}


def _sys_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    return value if isinstance(value, str) else str(value)


def _orm_mapping(row: Any) -> Dict[str, Any]:
    """Build a plain dict from a query result row.

    Works for both ``sqlalchemy.Row`` (exposes ``._mapping``) and ORM
    entities (declarative ``Base`` subclasses expose ``__table__``).
    ``select(Entity).scalars()`` yields ORM objects which do NOT have
    ``._mapping`` — so we branch and fall back to the table columns.
    """
    if hasattr(row, "_mapping"):
        return dict(row._mapping)
    return {c.name: getattr(row, c.name) for c in row.__table__.columns}


def _binding_to_dict(row: Any) -> Dict[str, Any]:
    """Public dict for one ``ExternalBinding`` ORM row (chat.py contract).

    Keys align with ``load_bindings`` output — consumers only read
    ``user_id``/``provider``/``external_id``/``external_name``.
    """
    d = _orm_mapping(row)
    return {
        "user_id": d.get("user_id"),
        "provider": d.get("external_system"),
        "external_id": d.get("external_user_id"),
        "external_name": d.get("display_name"),
        "email": d.get("email"),
        "created_at": _sys_text(d.get("created_at")),
    }


class SqlaExternalIdentityStore:
    """SQLAlchemy-backed external identity store (community edition).

    Same public API as the legacy ``SqliteExternalIdentityStore``:
    ``load_systems`` / ``get_system_by_id`` / ``save_systems`` /
    ``seed_systems`` / ``load_bindings`` / ``save_bindings`` / ``close``.
    """

    def __init__(self, db_url: Optional[str] = None) -> None:
        # ``db_url`` accepted for interface parity with the legacy store
        # (which took a ``db_path``); the engine is global
        # (COAPIS_DATABASE_URL / test URL / community default).
        self._db_url = db_url

    # ------------------------------------------------------------------
    # External systems (SSO)
    # ------------------------------------------------------------------

    def load_systems(self) -> List[Dict[str, Any]]:
        with get_session() as session:
            rows = session.execute(
                select(ExternalSystem).order_by(ExternalSystem.display_order)
            ).scalars().all()
        return [self._system_row_to_dict(r) for r in rows]

    def get_system_by_id(self, provider_id: str) -> Optional[Dict[str, Any]]:
        if not provider_id:
            return None
        with get_session() as session:
            row = session.execute(
                select(ExternalSystem).where(ExternalSystem.provider_id == provider_id)
            ).scalar_one_or_none()
        return self._system_row_to_dict(row) if row else None

    def save_systems(self, systems: List[Dict[str, Any]]) -> None:
        """Full replace of the system list — upserts each provided system
        (duplicates allowed, last wins) and removes any ``provider_id``
        not present in the input.

        Dialect-neutral upsert: select-then-update-or-insert inside a
        single session transaction (no sqlite ON CONFLICT).
        """
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        clean = [
            self._system_dict_to_row(s)
            for s in systems
            if isinstance(s, dict) and s.get("provider_id")
        ]
        provider_ids = {row["provider_id"] for row in clean}
        with get_session() as session:
            if not provider_ids:
                session.execute(delete(ExternalSystem))
            else:
                session.execute(
                    delete(ExternalSystem).where(
                        ExternalSystem.provider_id.not_in(provider_ids)
                    )
                )
                for row in clean:
                    existing = session.execute(
                        select(ExternalSystem).where(
                            ExternalSystem.provider_id == row["provider_id"]
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        for key, val in row.items():
                            if key != "provider_id":
                                setattr(existing, key, val)
                    else:
                        session.add(ExternalSystem(**row))
            session.commit()
        logger.info("external_systems saved: %d rows", len(clean))

    def seed_systems(self, systems: List[Dict[str, Any]]) -> int:
        """Insert systems without touching existing rows. Returns count inserted."""
        count = 0
        for system in systems or []:
            if not isinstance(system, dict) or not system.get("provider_id"):
                continue
            row = self._system_dict_to_row(system)
            with get_session() as session:
                existing = session.execute(
                    select(ExternalSystem).where(
                        ExternalSystem.provider_id == row["provider_id"]
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    count += 1  # parity with legacy INSERT OR IGNORE semantics
                    continue
                session.add(ExternalSystem(**row))
                session.commit()
                count += 1
        return count

    @staticmethod
    def _system_dict_to_row(system: Dict[str, Any]) -> Dict[str, Any]:
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        out: Dict[str, Any] = {}
        extra: Dict[str, Any] = {}
        for key in _SYSTEMS_COLUMNS:
            if key == "extra_data":
                continue
            if key == "provider_id":
                out[key] = str(system.get("provider_id") or "")
            elif key in _SYSTEMS_DIRECT and key in system:
                out[key] = system[key]
            else:
                # NOT NULL 列缺省补默认值；唯一可空列(identity_token_ttl)保持 None。
                out[key] = _SYSTEMS_NOT_NULL_DEFAULTS.get(key)
        out["sso"] = _sys_dumps(system.get("sso"), "object")
        out["user_mapping"] = _sys_dumps(system.get("user_mapping"), "object")
        out["credential"] = _sys_dumps(system.get("credential"), "object")
        out["base_urls"] = _sys_dumps(system.get("base_urls"), "list")
        out["status"] = int(system.get("status", 1) or 1)
        out["show_on_login"] = int(bool(system.get("show_on_login", True)))
        out["display_order"] = int(system.get("display_order") or 0)
        out["created_at"] = _sys_text(system.get("created_at"))
        out["updated_at"] = _sys_text(system.get("updated_at")) or now
        # 保真：未直接映射到列的字段进 extra_data
        for key, val in system.items():
            if key not in _SYSTEMS_DIRECT and key != "extra_data":
                extra[key] = val
        merged_extra = _sys_loads(system.get("extra_data"), "object")
        if isinstance(merged_extra, dict):
            merged_extra.update(extra)
        out["extra_data"] = _sys_dumps(merged_extra, "object")
        return out

    @staticmethod
    def _system_row_to_dict(row: ExternalSystem) -> Dict[str, Any]:
        d = _orm_mapping(row)
        d["sso"] = _sys_loads(d.get("sso"), "object")
        d["user_mapping"] = _sys_loads(d.get("user_mapping"), "object")
        d["credential"] = _sys_loads(d.get("credential"), "object")
        d["base_urls"] = _sys_loads(d.get("base_urls"), "list")
        d["show_on_login"] = bool(d.get("show_on_login"))
        d["status"] = 1 if d.get("status") is None else int(d["status"])
        d["display_order"] = int(d.get("display_order") or 0)
        d["created_at"] = _sys_text(d.get("created_at"))
        d["updated_at"] = _sys_text(d.get("updated_at"))
        extra = _sys_loads(d.pop("extra_data", None), "object")
        if isinstance(extra, dict):
            d.update(extra)
        return d

    # ------------------------------------------------------------------
    # External bindings
    # ------------------------------------------------------------------

    def load_bindings(self) -> List[Dict[str, Any]]:
        with get_session() as session:
            rows = session.execute(
                select(ExternalBinding).order_by(
                    ExternalBinding.created_at, ExternalBinding.id
                )
            ).scalars().all()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = _orm_mapping(r)
            extra = _sys_loads(d.get("extra_data"), "object")
            if not isinstance(extra, dict):
                extra = {}
            # 兼容旧数据：迁移/老版本写入的行 extra_data 可能为空，
            # 缺 status 会导致 find_binding_by_external 永远查不到。
            merged = {
                "status": 1,
                "source": "manual",
                "last_login_at": None,
                "login_count": 0,
                "token": "",
                "refresh_token": "",
                "expires_at": "",
                "token_updated_at": "",
            }
            merged.update(extra)
            # B 方案：列值是权威；extra_data 里的残留值仅作旧数据兜底
            # （迁移 0002 会把它们搬进列并从 extra_data 清除）。
            for col, key in _TOKEN_FIELD_MAP:
                col_val = _sys_text(d.get(col))
                if col_val:
                    merged[key] = col_val
            out.append(
                {
                    "user_id": d.get("user_id"),
                    "provider": d.get("external_system"),
                    "external_id": d.get("external_user_id"),
                    "external_name": d.get("display_name"),
                    "email": d.get("email"),
                    "created_at": _sys_text(d.get("created_at")),
                    **merged,
                }
            )
        return out

    def save_bindings(self, bindings: List[Dict[str, Any]]) -> None:
        """Full replace of all bindings (single transaction)."""
        clean: List[Dict[str, Any]] = []
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        for b in bindings or []:
            if not isinstance(b, dict):
                continue
            row = {
                "user_id": _sys_text(b.get("user_id")),
                "provider": _sys_text(b.get("provider")),
                "external_id": _sys_text(b.get("external_id")),
                "external_name": _sys_text(b.get("external_name") or b.get("display_name")),
                "email": _sys_text(b.get("email")),
                "created_at": _sys_text(b.get("created_at")) or now,
            }
            if not (row["user_id"] and row["provider"] and row["external_id"]):
                continue
            extra: Dict[str, Any] = {
                k: v for k, v in b.items() if k not in _COLUMN_KEYS
            }
            clean.append(
                {
                    "user_id": row["user_id"],
                    "external_system": row["provider"],
                    "external_user_id": row["external_id"],
                    "display_name": row["external_name"],
                    "email": row["email"],
                    "created_at": row["created_at"],
                    "external_access_token": _sys_text(b.get("token")),
                    "external_refresh_token": _sys_text(b.get("refresh_token")),
                    "token_expires_at": _sys_text(b.get("expires_at")),
                    "token_updated_at": _sys_text(b.get("token_updated_at")),
                    "extra_data": _sys_dumps(extra, "object"),
                }
            )
        # 防呆：同一 (external_system, external_user_id) 只保留最后一条
        # （最新写入优先），否则全量替换会撞 UNIQUE 约束直接 500。
        deduped: Dict[tuple, Dict[str, Any]] = {}
        for row in clean:
            deduped[(row["external_system"], row["external_user_id"])] = row
        clean = list(deduped.values())
        with get_session() as session:
            session.execute(delete(ExternalBinding))
            for row in clean:
                session.add(ExternalBinding(**row))
            session.commit()
        logger.info("external_bindings saved: %d rows", len(clean))

    # ------------------------------------------------------------------
    # Single-binding lookup & incremental upsert (Open-API mode-B contract)
    #
    # Signatures mirror the enterprise store (``identity_repository.py``
    # ``get_binding``/``bind_user``, both ``async def``) so ``coapis_api/chat.py``
    # can ``await`` either implementation unchanged. The community bodies are
    # synchronous ORM calls behind an async signature — same dialect-neutral
    # discipline as the methods above (select-then-update-or-insert, no
    # dialect-specific SQL).
    # ------------------------------------------------------------------

    async def get_binding(
        self, provider_id: str, external_id: str
    ) -> Optional[Dict[str, Any]]:
        """One binding by (external_system, external_user_id), or None.

        Multiple rows (pre-0034 diverged DBs have no UNIQUE constraint) →
        first row wins; never raises on duplicates (unlike
        ``scalar_one_or_none``), keeping the Open-API path 500-free.
        """
        if not provider_id or not external_id:
            return None
        with get_session() as session:
            row = session.execute(
                select(ExternalBinding).where(
                    ExternalBinding.external_system == provider_id,
                    ExternalBinding.external_user_id == external_id,
                )
            ).scalars().first()
        if row is None:
            return None
        return _binding_to_dict(row)

    async def bind_user(
        self,
        provider_id: str,
        external_id: str,
        user_id: str,
        external_name: Optional[str] = None,
        source: str = "manual",
    ) -> Dict[str, Any]:
        """Incremental binding upsert — never touches other providers' rows.

        ``user_id`` is stored verbatim: the community contract is *username*
        (what ``coapis_api/chat.py`` passes), the enterprise contract is its
        own caller-provided identifier. Unlike the enterprise store this
        implementation does not verify the user exists — callers provision
        first; protocol consumers only read ``user_id`` back.

        Concurrent inserts racing on the UNIQUE constraint roll back and
        fall through to an update (last-write-wins is safe for the coapisapi
        provider: the same external id maps to the same username).
        """
        if not (provider_id and external_id and user_id):
            raise ValueError("provider_id/external_id/user_id are required")
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        with get_session() as session:
            row = session.execute(
                select(ExternalBinding).where(
                    ExternalBinding.external_system == provider_id,
                    ExternalBinding.external_user_id == external_id,
                )
            ).scalars().first()
            if row is not None:
                row.user_id = user_id
                if external_name:
                    row.display_name = external_name
                session.commit()
                return _binding_to_dict(row)
            extra: Dict[str, Any] = {}
            if source:
                extra["source"] = source
            try:
                session.add(
                    ExternalBinding(
                        user_id=user_id,
                        external_system=provider_id,
                        external_user_id=external_id,
                        display_name=external_name or "",
                        email="",
                        created_at=now,
                        external_access_token="",
                        external_refresh_token="",
                        token_expires_at="",
                        token_updated_at="",
                        extra_data=_sys_dumps(extra, "object"),
                    )
                )
                session.commit()
            except Exception:
                session.rollback()
                row = session.execute(
                    select(ExternalBinding).where(
                        ExternalBinding.external_system == provider_id,
                        ExternalBinding.external_user_id == external_id,
                    )
                ).scalars().first()
                if row is None:
                    raise
                row.user_id = user_id
                if external_name:
                    row.display_name = external_name
                session.commit()
                return _binding_to_dict(row)
            row = session.execute(
                select(ExternalBinding).where(
                    ExternalBinding.external_system == provider_id,
                    ExternalBinding.external_user_id == external_id,
                )
            ).scalars().first()
            return _binding_to_dict(row)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        # Sessions are per-call from the global engine — nothing to close,
        # and the shared engine must NOT be disposed here.
        return None
