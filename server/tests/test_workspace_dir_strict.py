"""Strict user-workspace routing locks (2026-12-29 audit P1-4).

Baseline: _get_workspace_dir fell back to agents/global_default (or the first
registered agent's dir) whenever the user dir was missing or username absent —
cross-user file access.
"""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from coapis.app.routers import workspace_config
from coapis import constant


def _req(username):
    return SimpleNamespace(state=SimpleNamespace(username=username))


def test_missing_user_dir_is_created_and_returned(monkeypatch, tmp_path):
    monkeypatch.setattr(constant, "WORKSPACES_DIR", tmp_path)
    got = workspace_config._get_workspace_dir(_req("alice"))
    assert got == tmp_path / "alice"
    assert got.is_dir()


def test_existing_user_dir_returned(monkeypatch, tmp_path):
    monkeypatch.setattr(constant, "WORKSPACES_DIR", tmp_path)
    (tmp_path / "bob").mkdir()
    assert workspace_config._get_workspace_dir(_req("bob")) == tmp_path / "bob"


def test_no_username_raises_401(monkeypatch, tmp_path):
    monkeypatch.setattr(constant, "WORKSPACES_DIR", tmp_path)
    with pytest.raises(HTTPException) as ei:
        workspace_config._get_workspace_dir(_req(None))
    assert ei.value.status_code == 401


def test_never_falls_back_to_shared_dir(monkeypatch, tmp_path):
    # username present but shared agents dir exists — must NOT be returned
    monkeypatch.setattr(constant, "WORKSPACES_DIR", tmp_path / "ws")
    (tmp_path / "ws").mkdir()
    got = workspace_config._get_workspace_dir(_req("carol"))
    assert got == tmp_path / "ws" / "carol"
    assert "global_default" not in str(got)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))