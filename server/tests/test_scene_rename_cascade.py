# -*- coding: utf-8 -*-
"""场景 ID 改名级联测试 — 批2。

覆盖：
  1. 仓储 rename_cascade：scenes/coapis_api_keys/resource_refs(agent+scene 行)/
     user_scene_settings 两 JSON 列同步换 id，计数正确；
  2. rename_preview 只读计数与 cascade 一致；
  3. 服务层：校验（格式/重复/不存在/同名）+ 智能体目录随改名 + dry_run 不落盘；
  4. 服务层 JSON 回退分支（无仓储）改名 scenes.json。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from coapis.foundation.scene_repository_sqlite import SqliteSceneRepository  # noqa: E402


@pytest.fixture(autouse=True)
def _engine_isolation():
    from coapis.foundation.db.engine import reset_engine

    reset_engine()
    yield
    reset_engine()


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    """空库 + COAPIS_DATABASE_URL 指向临时库 + 跑完整 alembic 链。

    不用 init_engine 显式 URL：RepositoryFactory._initialize_community 走
    resolve_db_path()（读 COAPIS_DATABASE_URL），显式 engine URL 只影响
    SQLAlchemy 全局 engine、管不到工厂选库（2026-12-18 实测踩坑：工厂
    一度落回宿主默认库 /root/.coapis/system/coapis.db）。
    """
    from coapis.foundation import db_settings
    from coapis.foundation.db.migrate import run_migrations

    path = tmp_path / "coapis.db"
    # D-9 护栏：COAPIS_DATABASE_URL 必须落在 WORKING_DIR 内 → 同步改 WORKING_DIR
    monkeypatch.setattr(db_settings, "WORKING_DIR", str(tmp_path))
    monkeypatch.setenv("COAPIS_DATABASE_URL", str(path))
    run_migrations()
    return path


def _seed_refs(db_path, old="old-scene"):
    """往三张引用表塞指向 old 的行，返回插入数。"""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO coapis_api_keys (id, name, scene_id, owner_user, key_hash)"
            " VALUES ('k1', 'k1', ?, 'u1', 'h1')",
            (old,),
        )
        conn.execute(
            "INSERT INTO resource_refs (id, resource_key, referrer_kind, referrer_id)"
            " VALUES (1, 'rk1', 'agent', ?)",
            (f"scene-{old}",),
        )
        conn.execute(
            "INSERT INTO resource_refs (id, resource_key, referrer_kind, referrer_id)"
            " VALUES (2, 'rk2', 'scene', ?)",
            (old,),
        )
        conn.execute(
            "INSERT INTO user_scene_settings (user_id, enabled_scenes, custom_scenes)"
            " VALUES ('u1', ?, '[]')",
            (json.dumps([old, "other"]),),
        )
        conn.commit()
    finally:
        conn.close()


def _scene(sid):
    return {
        "id": sid,
        "name": f"场景-{sid}",
        "sort_order": 0,
        "created_at": "2026-01-01T00:00:00",
        "updated_at": "2026-01-01T00:00:00",
    }


def test_repo_cascade_renames_all_refs(db_path):
    repo = SqliteSceneRepository(db_path)
    try:
        repo.save_scene(_scene("old-scene"))
        _seed_refs(db_path)
        preview = repo.rename_preview("old-scene")
        assert preview == {
            "coapis_api_keys": 1,
            "resource_refs": 2,
            "user_scene_settings": 1,
        }, f"preview 计数错: {preview}"

        counts = repo.rename_cascade("old-scene", "new-scene")
        assert counts == {
            "scenes": 1,
            "coapis_api_keys": 1,
            "resource_refs": 2,
            "user_scene_settings": 1,
        }, f"cascade 计数错: {counts}"

        conn = sqlite3.connect(str(db_path))
        try:
            assert [r[0] for r in conn.execute("SELECT scene_id FROM scenes")] == ["new-scene"]
            assert [r[0] for r in conn.execute("SELECT scene_id FROM coapis_api_keys")] == ["new-scene"]
            kinds = list(
                conn.execute(
                    "SELECT referrer_id FROM resource_refs ORDER BY id"
                )
            )
            assert kinds == [("scene-new-scene",), ("new-scene",)], f"refs 未换: {kinds}"
            en = json.loads(
                conn.execute(
                    "SELECT enabled_scenes FROM user_scene_settings WHERE user_id='u1'"
                ).fetchone()[0]
            )
            assert en == ["new-scene", "other"], f"settings JSON 未换: {en}"
        finally:
            conn.close()
    finally:
        repo.close()


def test_repo_cascade_missing_scene_raises(db_path):
    repo = SqliteSceneRepository(db_path)
    try:
        with pytest.raises(ValueError):
            repo.rename_cascade("ghost", "whatever")
    finally:
        repo.close()


def _make_service(tmp_path, db_path):
    from coapis.foundation.repository_factory import RepositoryFactory
    from coapis.services.scene_agent_service import SceneAgentService

    RepositoryFactory.initialize(edition="community")
    return SceneAgentService(data_dir=tmp_path)
def test_service_rename_with_agent_dir_and_dry_run(tmp_path, db_path):
    svc = _make_service(tmp_path, db_path)
    repo = svc._community_repo
    assert repo is not None, "工厂未接社区仓储，测试前提破"
    repo.save_scene(_scene("old-scene"))
    _seed_refs(db_path)
    agent_dir = tmp_path / "agents" / "scene-old-scene"
    agent_dir.mkdir(parents=True)
    (agent_dir / "MEMORY.md").write_text("m", encoding="utf-8")

    # dry_run：只计数不落盘
    preview = svc.rename_scene("old-scene", "new-scene", dry_run=True)
    assert preview["dry_run"] is True
    assert preview["coapis_api_keys"] == 1 and preview["resource_refs"] == 2
    assert preview["agent_dir"] == 1
    assert repo.get_scene("old-scene") is not None and repo.get_scene("new-scene") is None
    assert agent_dir.exists(), "dry_run 不得动目录"

    counts = svc.rename_scene("old-scene", "new-scene")
    assert counts["scenes"] == 1 and counts["agent_dir"] == 1
    assert repo.get_scene("old-scene") is None
    assert repo.get_scene("new-scene") is not None
    assert (tmp_path / "agents" / "scene-new-scene" / "MEMORY.md").exists()
    assert not agent_dir.exists()


def test_service_rename_validation(tmp_path, db_path):
    svc = _make_service(tmp_path, db_path)
    repo = svc._community_repo
    repo.save_scene(_scene("ok-scene"))
    repo.save_scene(_scene("occupied"))
    with pytest.raises(ValueError):  # 非法格式：大写
        svc.rename_scene("ok-scene", "OK-Scene")
    with pytest.raises(ValueError):  # 非法格式：连字符开头
        svc.rename_scene("ok-scene", "-lead")
    with pytest.raises(ValueError):  # 同名
        svc.rename_scene("ok-scene", "ok-scene")
    with pytest.raises(ValueError):  # 新 ID 被占用
        svc.rename_scene("ok-scene", "occupied")
    with pytest.raises(ValueError):  # 旧 ID 不存在
        svc.rename_scene("ghost", "whatever")


def test_service_json_fallback_rename(tmp_path, db_path):
    """无仓储连接（JSON 回退）时 scenes.json 同步改 id。"""
    from coapis.services.scene_agent_service import SceneAgentService

    scenes_file = tmp_path / "scenes.json"
    scenes_file.write_text(
        json.dumps({"version": 1, "scenes": [_scene("old-scene")]}), encoding="utf-8"
    )
    svc = SceneAgentService(data_dir=tmp_path)
    if svc._community_repo is not None:
        # 同进程前序测试已初始化全局工厂 → 手动断仓模拟回退安装
        svc._community_repo = None
    assert svc._community_repo is None
    counts = svc.rename_scene("old-scene", "new-scene")
    assert counts["scenes"] == 1
    data = json.loads(scenes_file.read_text(encoding="utf-8"))
    assert data["scenes"][0]["id"] == "new-scene"