# -*- coding: utf-8 -*-
"""0034 分叉表补列迁移 + 外部身份存储协议（get_binding/bind_user）验收.

三块：
1. 迁移 0034 —— 分叉库补列/回填/唯一索引/幂等/类型冲突 fail-fast/downgrade，
   社区库（Base.metadata create_all）零漂移；
2. 社区 ``SqlaExternalIdentityStore.get_binding``/``bind_user`` —— 真 SQLite
   上的增量 upsert 契约（对齐企业 ``identity_repository`` 同签名方法）；
3. ``chat.resolve_identity`` 的 store 协议路径 —— 命中复用/双查兜底/
   先建号后 bind/悬空自愈/建号失败 500/模式 A 不碰 store。
"""
from __future__ import annotations

import asyncio
import importlib.util
import time
import types

import pytest
import sqlalchemy as sa

from coapis.app.coapis_api import chat as chat_mod
from coapis.foundation.db.models.coapis_api_key import CoapisApiKey
from fastapi import HTTPException

import coapis as _coapis_pkg
from pathlib import Path as _Path

_MIG_PATH = str(
    _Path(_coapis_pkg.__file__).parent
    / "foundation/db/migrations/versions/0034_fix_diverged_tables.py"
)


# ── 迁移测试脚手架 ──────────────────────────────────────────────
def _load_migration():
    spec = importlib.util.spec_from_file_location("mig_0034", _MIG_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _StubOp:
    """Minimal alembic ``op`` stand-in backed by a real connection.

    Renders plain ``ALTER TABLE ... ADD/DROP COLUMN`` (dialect-neutral,
    SQLite >= 3.35 and PostgreSQL both support it) — never ``IF NOT EXISTS``
    DDL, matching the 0002 precedent.
    """

    _TYPE_SQL = {"TEXT": "TEXT", "INTEGER": "INTEGER"}

    def __init__(self, bind):
        self._bind = bind
        self.added = []

    def get_bind(self):
        return self._bind

    def add_column(self, table, col):
        t = self._TYPE_SQL.get(str(col.type).upper(), str(col.type).upper())
        sql = f"ALTER TABLE {table} ADD COLUMN {col.name} {t}"
        if not col.nullable:
            sql += " NOT NULL"
        if col.server_default is not None:
            default = col.server_default
            txt = getattr(getattr(default, "arg", default), "text", None)
            if txt is None:
                txt = str(default)
            sql += f" DEFAULT {txt}"
        self._bind.execute(sa.text(sql))
        self.added.append((table, col.name))

    def drop_column(self, table, col_name):
        self._bind.execute(
            sa.text(f"ALTER TABLE {table} DROP COLUMN {col_name}")
        )

    def execute(self, stmt):
        return self._bind.execute(stmt)


def _engine_with(bind_conn_setup):
    engine = sa.create_engine("sqlite://")
    conn = engine.connect()
    bind_conn_setup(conn)
    return engine, conn


def _col_names(conn, table):
    return {c["name"] for c in sa.inspect(conn).get_columns(table)}


def _enterprise_bindings(conn):
    """Enterprise-shaped external_bindings (02_schema.sql subset)."""
    conn.execute(sa.text(
        "CREATE TABLE external_bindings ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " user_id TEXT NOT NULL,"
        " provider_id TEXT,"
        " external_id TEXT,"
        " status INTEGER DEFAULT 1,"
        " created_at TEXT NOT NULL)"
    ))
    conn.execute(sa.text(
        "INSERT INTO external_bindings (user_id, provider_id, external_id, created_at)"
        " VALUES ('测试', 'dingtalk', 'ext-1', '2026-01-01T00:00:00')"
    ))


def test_upgrade_diverged_bindings_adds_columns_and_index():
    def setup(conn):
        _enterprise_bindings(conn)

    engine, conn = _engine_with(setup)
    mig = _load_migration()
    mig.op = _StubOp(conn)
    mig.upgrade()

    cols = _col_names(conn, "external_bindings")
    for name in ("external_system", "external_user_id", "display_name",
                 "email", "extra_data"):
        assert name in cols, name
    # 存量行不受影响 + 新默认值
    row = conn.execute(sa.text(
        "SELECT user_id, provider_id, external_id, display_name, email,"
        " extra_data, external_system, external_user_id"
        " FROM external_bindings"
    )).fetchone()
    assert row[0] == "测试" and row[1] == "dingtalk" and row[2] == "ext-1"
    assert row[3] == "" and row[4] == "" and row[5] == "{}"
    assert row[6] is None and row[7] is None  # 无默认列 = 诚实 NULL
    # 唯一索引已建，且多 NULL 不冲突（索引存在本身即证明插入成功）
    idx = conn.execute(sa.text(
        "SELECT name FROM sqlite_master WHERE type='index'"
        " AND name='ix_external_bindings_system_user'"
    )).fetchone()
    assert idx is not None


def test_upgrade_backfills_provider_id_and_scene_id():
    def setup(conn):
        conn.execute(sa.text(
            "CREATE TABLE external_systems (id TEXT PRIMARY KEY,"
            " name TEXT NOT NULL)"
        ))
        conn.execute(sa.text(
            "INSERT INTO external_systems (id, name) VALUES ('sys-1', '钉钉')"
        ))
        conn.execute(sa.text(
            "CREATE TABLE scenes (id INTEGER PRIMARY KEY, name TEXT NOT NULL)"
        ))
        conn.execute(sa.text(
            "INSERT INTO scenes (id, name) VALUES (7, '客服')"
        ))

    engine, conn = _engine_with(setup)
    mig = _load_migration()
    mig.op = _StubOp(conn)
    mig.upgrade()

    pid = conn.execute(sa.text(
        "SELECT provider_id, extra_data FROM external_systems"
    )).fetchone()
    assert pid[0] == "sys-1"  # 一次性回填 = CAST(id AS TEXT)
    assert pid[1] == "{}"
    sid = conn.execute(sa.text("SELECT scene_id FROM scenes")).fetchone()
    assert sid[0] == "7"


def test_upgrade_community_db_noop():
    """社区库（0001 create_all 全列）→ 零改动、不建冗余索引。"""
    from coapis.foundation.db.base import Base
    import coapis.foundation.db.models  # noqa: F401  注册全部模型

    engine = sa.create_engine("sqlite://")
    Base.metadata.create_all(engine)
    conn = engine.connect()
    before = _col_names(conn, "external_bindings")
    mig = _load_migration()
    mig.op = _StubOp(conn)
    mig.upgrade()
    assert _col_names(conn, "external_bindings") == before
    idx = conn.execute(sa.text(
        "SELECT name FROM sqlite_master WHERE type='index'"
        " AND name='ix_external_bindings_system_user'"
    )).fetchone()
    assert idx is None  # 社区库靠模型 UniqueConstraint，不建冗余索引


def test_upgrade_type_conflict_raises():
    def setup(conn):
        conn.execute(sa.text(
            "CREATE TABLE users (id TEXT PRIMARY KEY, username TEXT NOT NULL,"
            " password_hash TEXT NOT NULL, salt TEXT NOT NULL DEFAULT '',"
            " is_active VARCHAR DEFAULT '1')"
        ))

    engine, conn = _engine_with(setup)
    mig = _load_migration()
    mig.op = _StubOp(conn)
    with pytest.raises(RuntimeError):
        mig.upgrade()


def test_upgrade_idempotent_and_downgrade():
    def setup(conn):
        _enterprise_bindings(conn)

    engine, conn = _engine_with(setup)
    mig = _load_migration()
    mig.op = _StubOp(conn)
    mig.upgrade()
    mig.upgrade()  # 重跑 = no-op，不炸
    assert "external_system" in _col_names(conn, "external_bindings")
    mig.op = _StubOp(conn)
    mig.downgrade()
    assert "external_system" not in _col_names(conn, "external_bindings")
    idx = conn.execute(sa.text(
        "SELECT name FROM sqlite_master WHERE type='index'"
        " AND name='ix_external_bindings_system_user'"
    )).fetchone()
    assert idx is None


# ── store 协议测试（真 SQLite）──────────────────────────────────
@pytest.fixture()
def store(tmp_path):
    from coapis.foundation.db.base import Base
    from coapis.foundation.db.engine import get_engine, init_engine, reset_engine
    from coapis.foundation.external_identity_impl import SqlaExternalIdentityStore

    db = tmp_path / "store.db"
    init_engine(f"sqlite:///{db}")
    Base.metadata.create_all(get_engine())
    yield SqlaExternalIdentityStore()
    reset_engine()


def test_bind_insert_then_get(store):
    out = asyncio.run(store.bind_user("coapisapi", "cust1", "alice",
                                      external_name="cust1", source="coapisapi"))
    assert out["user_id"] == "alice"
    assert out["provider"] == "coapisapi"
    assert out["external_id"] == "cust1"
    got = asyncio.run(store.get_binding("coapisapi", "cust1"))
    assert got is not None and got["user_id"] == "alice"
    assert got["external_name"] == "cust1"


def test_bind_update_reuses_row(store):
    asyncio.run(store.bind_user("coapisapi", "cust1", "alice"))
    asyncio.run(store.bind_user("coapisapi", "cust1", "bob"))
    got = asyncio.run(store.get_binding("coapisapi", "cust1"))
    assert got["user_id"] == "bob"  # update 分支，不新增行


def test_bind_incremental_keeps_other_providers(store):
    asyncio.run(store.bind_user("coapisapi", "cust1", "alice"))
    asyncio.run(store.bind_user("dingtalk", "cust1", "ding-user"))
    assert asyncio.run(store.get_binding("coapisapi", "cust1"))["user_id"] == "alice"
    assert asyncio.run(store.get_binding("dingtalk", "cust1"))["user_id"] == "ding-user"


def test_get_binding_miss_and_empty_args(store):
    assert asyncio.run(store.get_binding("coapisapi", "nope")) is None
    assert asyncio.run(store.get_binding("", "x")) is None
    assert asyncio.run(store.get_binding("coapisapi", "")) is None


def test_bind_requires_all_ids(store):
    with pytest.raises(ValueError):
        asyncio.run(store.bind_user("coapisapi", "", "alice"))


def test_bind_row_shape(store):
    """列即权威：token 四列空串、source 进 extra_data（契约与 save_bindings 一致）。"""
    from coapis.foundation.db.engine import get_session
    from coapis.foundation.db.models.external import ExternalBinding

    asyncio.run(store.bind_user("coapisapi", "cust1", "alice", source="coapisapi"))
    with get_session() as session:
        row = session.execute(
            sa.select(ExternalBinding).where(
                ExternalBinding.external_system == "coapisapi"
            )
        ).scalars().one()
        assert row.external_access_token == ""
        assert row.external_refresh_token == ""
        assert row.token_expires_at == ""
        assert row.token_updated_at == ""
        import json
        assert json.loads(row.extra_data) == {"source": "coapisapi"}
        assert row.created_at  # 与 save_bindings 同格式（非空）


# ── resolve_identity store 协议路径 ─────────────────────────────
def _key(**kw):
    defaults = dict(
        id="k1", name="OA", scene_id="scene-1", owner_user="svc_oa",
        key_hash="h", key_prefix="cak-k1", map_users=False, provider_id="",
        rate_limit_per_min=None, token_quota_monthly=None,
        ip_whitelist="", origin_whitelist="", enabled=True,
        expires_at=None, created_by="admin", created_at=time.time(),
        last_used_at=None,
    )
    defaults.update(kw)
    return CoapisApiKey(**defaults)


class _FakeStore:
    """与 Sqla/企业 store 同签名的假存储（async 方法）。"""

    def __init__(self, binding=None):
        self.binding = binding
        self.bound = []
        self.get_calls = 0

    async def get_binding(self, provider_id, external_id):
        self.get_calls += 1
        return self.binding

    async def bind_user(self, provider_id, external_id, user_id,
                        external_name=None, source="manual"):
        self.bound.append((provider_id, external_id, user_id,
                           external_name, source))
        self.binding = {"user_id": user_id}
        return dict(self.binding)


def _install_store(monkeypatch, store):
    monkeypatch.setattr(chat_mod, "_get_ext_store", lambda: store)


def test_store_hit_reuses_binding(monkeypatch):
    store = _FakeStore(binding={"user_id": "alice"})
    _install_store(monkeypatch, store)
    monkeypatch.setattr(
        chat_mod, "_user_row",
        lambda u: types.SimpleNamespace(username=u) if u == "alice" else None,
    )
    username, info = asyncio.run(chat_mod.resolve_identity(
        _key(map_users=True), "cust1"))
    assert username == "alice" and info["username"] == "alice"
    assert store.bound == []  # 命中不重绑


def test_store_binding_pk_fallback(monkeypatch):
    """旧 ORM 路径写的 PK 行：username 查 miss → 主键查命中。"""
    store = _FakeStore(binding={"user_id": "9"})
    _install_store(monkeypatch, store)
    monkeypatch.setattr(chat_mod, "_user_row", lambda u: None)
    user = types.SimpleNamespace(username="coapisapi_legacy")

    class _S:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, model, pk):
            assert pk == "9"
            return user

    monkeypatch.setattr(chat_mod, "get_session_factory", lambda: (lambda: _S()))
    username, _ = asyncio.run(chat_mod.resolve_identity(
        _key(map_users=True), "cust1"))
    assert username == "coapisapi_legacy"
    assert store.bound == []


def test_store_miss_creates_and_binds_username(monkeypatch):
    store = _FakeStore(binding=None)
    _install_store(monkeypatch, store)
    created = []
    monkeypatch.setattr(chat_mod, "_ensure_local_user",
                        lambda u, dn: created.append(u) or True)
    new_user = types.SimpleNamespace(username="coapisapi_cust2")
    seq = [None, new_user]  # 第一次查 miss → 建号 → 复查命中
    monkeypatch.setattr(chat_mod, "_user_row", lambda u: seq.pop(0) if seq else None)
    username, _ = asyncio.run(chat_mod.resolve_identity(
        _key(map_users=True), "cust2"))
    assert created == ["coapisapi_cust2"]
    assert username == "coapisapi_cust2"
    # 先建号后 bind；user_id 传 username（存储契约）；source=coapisapi
    assert store.bound == [("coapisapi", "cust2", "coapisapi_cust2",
                            "cust2", "coapisapi")]


def test_store_dangling_binding_self_heals(monkeypatch):
    """绑定悬空（用户被删）→ 重建同名账号 + bind_user update 指回新账号。"""
    store = _FakeStore(binding={"user_id": "ghost"})
    _install_store(monkeypatch, store)

    class _S:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, model, pk):
            return None  # PK 语义也查不到 → 悬空

    monkeypatch.setattr(chat_mod, "get_session_factory", lambda: (lambda: _S()))
    monkeypatch.setattr(chat_mod, "_user_row", lambda u: None)
    monkeypatch.setattr(chat_mod, "_ensure_local_user", lambda u, dn: True)
    new_user = types.SimpleNamespace(username="coapisapi_cust3")
    seq = [None, new_user]
    monkeypatch.setattr(
        chat_mod, "_user_row",
        lambda u: (seq.pop(0) if seq else None) if u == "coapisapi_cust3" else None,
    )
    username, _ = asyncio.run(chat_mod.resolve_identity(
        _key(map_users=True), "cust3"))
    assert username == "coapisapi_cust3"
    assert store.bound == [("coapisapi", "cust3", "coapisapi_cust3",
                            "cust3", "coapisapi")]


def test_store_provision_failure_500(monkeypatch):
    store = _FakeStore(binding=None)
    _install_store(monkeypatch, store)
    monkeypatch.setattr(chat_mod, "_user_row", lambda u: None)
    monkeypatch.setattr(chat_mod, "_ensure_local_user", lambda u, dn: False)
    with pytest.raises(HTTPException) as ei:
        asyncio.run(chat_mod.resolve_identity(_key(map_users=True), "cust4"))
    assert ei.value.status_code == 500
    assert store.bound == []  # 建号失败绝不 bind


def test_mode_a_ignores_store(monkeypatch):
    store = _FakeStore(binding={"user_id": "x"})
    _install_store(monkeypatch, store)
    monkeypatch.setattr(
        chat_mod, "_user_row",
        lambda u: types.SimpleNamespace(username=u),
    )
    username, _ = asyncio.run(chat_mod.resolve_identity(_key(), ""))
    assert username == "svc_oa"
    assert store.get_calls == 0 and store.bound == []


# ── _get_ext_store 接线（封闭：monkeypatch 工厂类属性）──────────
def test_get_ext_store_returns_none_when_uninitialized(monkeypatch):
    from coapis.foundation.repository_factory import RepositoryFactory

    monkeypatch.setattr(RepositoryFactory, "is_initialized", lambda: False)
    assert chat_mod._get_ext_store() is None


def test_get_ext_store_returns_store_when_ready(monkeypatch):
    from coapis.foundation.repository_factory import RepositoryFactory

    fake = object()
    monkeypatch.setattr(RepositoryFactory, "is_initialized", lambda: True)
    monkeypatch.setattr(RepositoryFactory, "get_external_identity_store",
                        lambda: fake, raising=False)
    assert chat_mod._get_ext_store() is fake


def test_get_ext_store_swallows_errors(monkeypatch):
    from coapis.foundation import repository_factory as rf

    def boom():
        raise RuntimeError("factory broken")

    monkeypatch.setattr(rf.RepositoryFactory, "is_initialized", boom)
    assert chat_mod._get_ext_store() is None  # 任何异常 → None → ORM 回退
