# -*- coding: utf-8 -*-
"""P1-1a cross-workspace path layer (2026-12-30 security audit).

Any tool call referencing an absolute path inside another user's workspace
(under WORKSPACES_DIR) must be escalated: block for non-admin owners,
confirm for admin/superadmin. Fail-open when no owner is resolvable.
"""
from __future__ import annotations

import pytest


@pytest.fixture
def ws_root(tmp_path, monkeypatch):
    ws = tmp_path / "workspaces"
    (ws / "alice").mkdir(parents=True)
    (ws / "bob").mkdir(parents=True)
    monkeypatch.setattr("coapis.constant.WORKSPACES_DIR", ws)

    import coapis.config.config as cfg

    monkeypatch.setattr(
        cfg,
        "derive_workspace_dir",
        lambda agent_id, username=None: ws / (
            agent_id.split(":", 1)[1] if ":" in agent_id else agent_id
        ),
    )
    # role fallback (contextvar) → no role ⇒ non-admin posture
    monkeypatch.setattr("coapis.config.context.get_current_user_role", lambda: None)
    return ws


@pytest.fixture
def eng(ws_root):
    from coapis.security.tool_guard.unified_engine import (
        get_unified_engine,
        reset_engine,
    )

    reset_engine()
    e = get_unified_engine()
    e._context["owner"] = "alice"
    yield e
    reset_engine()


def _rule_ids(result):
    return [str(r.get("id")) for r in result.get("matched_rules", []) if isinstance(r, dict)]


def test_own_workspace_allowed(eng, ws_root):
    r = eng.process_command(
        "execute_shell_command",
        {"command": f"cat {ws_root}/alice/notes.txt"},
    )
    assert r["action"] == "allow"
    assert "XWORKSPACE_CROSS_USER" not in _rule_ids(r)


def test_foreign_workspace_blocked_for_nonadmin(eng, ws_root):
    r = eng.process_command(
        "execute_shell_command",
        {"command": f"cat {ws_root}/bob/agent.json"},
    )
    assert r["action"] == "block"
    assert r["level"] == "L4"
    assert "XWORKSPACE_CROSS_USER" in _rule_ids(r)
    assert "cross_workspace" in str(r.get("reason", ""))


def test_foreign_workspace_confirm_for_admin(eng, ws_root, monkeypatch):
    monkeypatch.setattr(
        "coapis.config.context.get_current_user_role", lambda: "admin"
    )
    r = eng.process_command(
        "execute_shell_command",
        {"command": f"cat {ws_root}/bob/agent.json"},
    )
    assert r["action"] == "confirm"
    assert "XWORKSPACE_CROSS_USER" in _rule_ids(r)


def test_foreign_cwd_param_blocked(eng, ws_root):
    r = eng.process_command(
        "execute_shell_command",
        {"command": "ls", "cwd": str(ws_root / "bob")},
    )
    assert r["action"] == "block"
    assert "XWORKSPACE_CROSS_USER" in _rule_ids(r)


def test_no_owner_fail_open(eng, ws_root):
    eng._context.pop("owner", None)
    r = eng.process_command(
        "execute_shell_command",
        {"command": f"cat {ws_root}/bob/agent.json"},
    )
    assert "XWORKSPACE_CROSS_USER" not in _rule_ids(r)


def test_symlink_escape_resolved(eng, ws_root):
    link = ws_root / "alice" / "link"
    link.symlink_to(ws_root / "bob")
    r = eng.process_command(
        "execute_shell_command",
        {"command": f"cat {link}/agent.json"},
    )
    assert r["action"] == "block"
    assert "XWORKSPACE_CROSS_USER" in _rule_ids(r)


def test_existing_block_not_touched(eng, ws_root):
    # mkfs is blocked by the engine's own rules; the wrapper must not
    # fabricate a cross-workspace finding for a command without one.
    r = eng.process_command("execute_shell_command", {"command": "mkfs.ext4 /dev/sda1"})
    assert r["action"] == "block"
    assert "XWORKSPACE_CROSS_USER" not in _rule_ids(r)


def test_plain_command_unaffected(eng, ws_root):
    r = eng.process_command("execute_shell_command", {"command": "ls -la"})
    assert r["action"] == "allow"