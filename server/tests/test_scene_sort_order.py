# -*- coding: utf-8 -*-
"""场景手工排序（sort_order）契约测试 — 批1。

覆盖：
  1. 迁移链（run_migrations = alembic upgrade head，生产启动同款入口）
     跑完后 scenes 带 sort_order 列（0035 验收）；
  2. 仓储 ORDER BY 契约：sort_order 升序在前，同值回退 created_at；
  3. dict ↔ 行 双向映射保留 sort_order（int 化，缺字段落 0）；
  4. 模型契约：SceneConfig 默认 0 / Create 可显式 / Update partial 可写 0；
  5. 服务层 JSON 回退分支（无仓储）与仓储同排序契约。

建库方式 = init_engine(显式 sqlite URL) + run_migrations()，
与生产启动同一条 alembic 链（不用 ensure_migrated：它在 users.json
缺失时整段跳过，不建 schema——test_foundation 的 A 档测试会先造 json）。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from coapis.foundation.scene_repository_sqlite import SqliteSceneRepository  # noqa: E402


@pytest.fixture(autouse=True)
def _engine_isolation():
    """测试前后重置全局 SQLAlchemy engine，避免串库（照 test_foundation）。"""
    from coapis.foundation.db.engine import reset_engine

    reset_engine()
    yield
    reset_engine()


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    """空库 + 跑完整 alembic 链（0001→head，含 0035）。"""
    from coapis.foundation.db.engine import init_engine
    from coapis.foundation.db.migrate import run_migrations

    path = tmp_path / "coapis.db"
    init_engine(f"sqlite:///{path}")
    run_migrations()
    return path


def _scene(scene_id: str, sort_order: int, created_at: str) -> dict:
    return {
        "id": scene_id,
        "name": f"场景-{scene_id}",
        "sort_order": sort_order,
        "created_at": created_at,
        "updated_at": created_at,
    }


def test_migration_chain_adds_sort_order(db_path):
    conn = sqlite3.connect(str(db_path))
    try:
        cols = {r[1]: r for r in conn.execute("PRAGMA table_info(scenes)")}
        assert "sort_order" in cols, "迁移链跑完 scenes 仍缺 sort_order（0035 未生效）"
        _cid, _name, ctype, notnull, dflt, _pk = cols["sort_order"]
        assert ctype.upper() == "INTEGER"
        assert notnull == 1
        assert str(dflt) == "0"
    finally:
        conn.close()


def test_repo_orders_by_sort_order_then_created(db_path):
    repo = SqliteSceneRepository(db_path)
    try:
        repo.save_scene(_scene("b", 2, "2026-01-01T00:00:00"))
        repo.save_scene(_scene("a", 0, "2026-03-01T00:00:00"))
        repo.save_scene(_scene("c", 1, "2026-02-01T00:00:00"))
        ids = [s["id"] for s in repo.list_scenes()]
        assert ids == ["a", "c", "b"], f"排序契约破：{ids}"
    finally:
        repo.close()


def test_repo_tie_falls_back_to_created_at(db_path):
    repo = SqliteSceneRepository(db_path)
    try:
        repo.save_scene(_scene("late", 5, "2026-06-01T00:00:00"))
        repo.save_scene(_scene("early", 5, "2026-05-01T00:00:00"))
        ids = [s["id"] for s in repo.list_scenes()]
        assert ids == ["early", "late"], f"同值回退破：{ids}"
    finally:
        repo.close()


def test_sort_order_roundtrip(db_path):
    repo = SqliteSceneRepository(db_path)
    try:
        repo.save_scene(_scene("rt", 7, "2026-01-01T00:00:00"))
        got = repo.get_scene("rt")
        assert got["sort_order"] == 7
        # 缺字段落 0（存量行 / 旧调用方）
        row = SqliteSceneRepository.scene_dict_to_row(
            {"id": "x", "name": "x", "created_at": "", "updated_at": ""}
        )
        assert row["sort_order"] == 0
    finally:
        repo.close()


def test_model_contracts():
    from coapis.models.scene import SceneConfig, SceneConfigCreate, SceneConfigUpdate

    assert SceneConfig(id="s", name="s").sort_order == 0
    assert SceneConfigCreate(id="s", name="s", sort_order=3).sort_order == 3
    upd = SceneConfigUpdate(sort_order=0)
    dumped = upd.model_dump(exclude_unset=True)
    assert dumped == {"sort_order": 0}, "sort_order=0 必须能显式下发（置顶/置底）"
    assert "sort_order" not in SceneConfigUpdate(name="n").model_dump(exclude_unset=True)


def test_service_json_fallback_sorts(tmp_path):
    """无仓储（JSON 回退分支）时服务层 list_scenes 同契约排序。"""
    from coapis.services.scene_agent_service import SceneAgentService

    env = SimpleNamespace(data_dir=tmp_path)
    scenes_file = tmp_path / "scenes.json"
    scenes_file.write_text(
        '{"version": 1, "scenes": ['
        + ",".join(
            f'{{"id": "{sid}", "name": "{sid}", "sort_order": {so}, '
            f'"created_at": "2026-0{i}-01T00:00:00", "updated_at": "2026-0{i}-01T00:00:00"}}'
            for i, (sid, so) in enumerate([("x", 2), ("y", 0), ("z", 1)], start=1)
        )
        + "]}",
        encoding="utf-8",
    )
    svc = SceneAgentService(data_dir=str(tmp_path))
    if svc._community_repo is not None:
        # 同进程前序测试可能已初始化全局工厂 → 手动断仓模拟回退安装
        svc._community_repo = None
    # 单测环境不初始化 RepositoryFactory → 两个 repo 均为 None → 走 JSON 回退
    assert svc._community_repo is None and svc._enterprise_repo is None
    ids = [s.id for s in svc.list_scenes().scenes]
    assert ids == ["y", "z", "x"], f"回退分支排序破：{ids}"