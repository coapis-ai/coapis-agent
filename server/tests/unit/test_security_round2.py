# -*- coding: utf-8 -*-
"""2026-12-30 security audit round-2 regression (batch 1+2).

Covers the four fixes agreed with the owner:
- P0-1: post-resolution boundary re-check in file_io — relative ``..``
  escapes and symlink escapes are denied on read and write; the
  context-free legacy track stays lenient;
- P0-2: ``auth.json`` (JWT master key) joins the sensitive-name guardian;
- P1: ``$VAR`` expansion and code_exec ``code``-payload scanning in the
  engine cross-workspace layer;
- P1: SYSTEM_DIR references and system-root writes gated by the new
  SYSDIR_PROTECTED net (non-admin -> block, admin -> confirm).
"""
from __future__ import annotations

import pytest


# --------------------------------------------------------------- P0-1 file_io
@pytest.fixture()
def io_ctx(tmp_path, monkeypatch):
    """Two sibling user workspaces; context = alice, no folder ref."""
    from coapis.agents.tools import file_io as fi
    from coapis.config.context import (
        set_current_folder_ref,
        set_current_workspace_dir,
    )

    ws_root = tmp_path / "workspaces"
    alice = ws_root / "alice"
    bob = ws_root / "bob"
    (alice / "files").mkdir(parents=True)
    (bob / "files").mkdir(parents=True)
    (bob / "MEMORY.md").write_text("bob secret", encoding="utf-8")
    (alice / "files" / "notes.md").write_text("hello", encoding="utf-8")
    monkeypatch.setattr("coapis.constant.WORKSPACES_DIR", ws_root)
    set_current_workspace_dir(alice)
    set_current_folder_ref(None)
    yield fi, alice, bob
    set_current_workspace_dir(None)
    set_current_folder_ref(None)


def test_relative_read_escape_denied(io_ctx):
    fi, alice, bob = io_ctx
    with pytest.raises(ValueError):
        fi._resolve_file_path("../../bob/MEMORY.md")


def test_relative_read_own_file_ok(io_ctx):
    fi, alice, bob = io_ctx
    out = fi._resolve_file_path("notes.md")
    assert out.startswith(str(alice))


async def test_relative_write_escape_denied(io_ctx):
    fi, alice, bob = io_ctx
    with pytest.raises(ValueError):
        await fi._resolve_write_path("../../bob/pwned.md")


def test_folder_ref_escape_denied(io_ctx):
    fi, alice, bob = io_ctx
    from coapis.config.context import set_current_folder_ref

    docs = alice / "files" / "docs"
    docs.mkdir()
    set_current_folder_ref(str(docs))
    with pytest.raises(ValueError):
        fi._resolve_file_path("../../../bob/MEMORY.md")


def test_symlink_escape_denied(io_ctx):
    fi, alice, bob = io_ctx
    link = alice / "files" / "sneaky"
    link.symlink_to(bob)
    with pytest.raises(ValueError):
        fi._resolve_file_path(str(link / "MEMORY.md"))


def test_context_free_stays_lenient(io_ctx):
    """No user context -> server-internal track, legacy-lenient."""
    fi, alice, bob = io_ctx
    from coapis.config.context import set_current_workspace_dir

    set_current_workspace_dir(None)
    out = fi._resolve_file_path("../../bob/MEMORY.md")
    assert out.endswith("bob/MEMORY.md")


# ------------------------------------------------------------------- P0-2 name
def test_auth_json_in_sensitive_names():
    from coapis.security.tool_guard.guardians.file_guardian import (
        _SENSITIVE_FILE_NAMES,
    )

    assert "auth.json" in _SENSITIVE_FILE_NAMES


# ------------------------------------------------------------- P1 engine layer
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


def test_home_var_expansion_blocked(eng, ws_root, monkeypatch):
    monkeypatch.setenv("HOME", str(ws_root.parent))
    r = eng.process_command(
        "execute_shell_command",
        {"command": f"cat $HOME/workspaces/bob/agent.json"},
    )
    assert r["action"] == "block"
    assert "XWORKSPACE_CROSS_USER" in _rule_ids(r)


def test_code_payload_cross_user_blocked(eng, ws_root):
    r = eng.process_command(
        "code_exec",
        {"code": f"print(open('{ws_root}/bob/MEMORY.md').read())"},
    )
    assert r["action"] == "block"
    assert "XWORKSPACE_CROSS_USER" in _rule_ids(r)


def test_code_payload_own_workspace_no_xworkspace(eng, ws_root):
    r = eng.process_command(
        "code_exec",
        {"code": f"print(open('{ws_root}/alice/notes.txt').read())"},
    )
    assert "XWORKSPACE_CROSS_USER" not in _rule_ids(r)


def test_system_dir_read_blocked_for_nonadmin(eng, ws_root, tmp_path, monkeypatch):
    sysd = tmp_path / "system"
    sysd.mkdir()
    (sysd / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("coapis.constant.SYSTEM_DIR", sysd)
    r = eng.process_command("execute_shell_command", {"command": f"cat {sysd}/auth.json"})
    assert r["action"] == "block"
    assert r["level"] == "L4"
    assert "SYSDIR_PROTECTED" in _rule_ids(r)
    assert "system_dir" in str(r.get("reason", ""))


def test_system_dir_read_confirm_for_admin(eng, ws_root, tmp_path, monkeypatch):
    sysd = tmp_path / "system"
    sysd.mkdir()
    (sysd / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr("coapis.constant.SYSTEM_DIR", sysd)
    monkeypatch.setattr("coapis.config.context.get_current_user_role", lambda: "admin")
    r = eng.process_command("execute_shell_command", {"command": f"cat {sysd}/auth.json"})
    assert r["action"] == "confirm"
    assert "SYSDIR_PROTECTED" in _rule_ids(r)


def test_system_write_via_redirection_blocked(eng, ws_root):
    r = eng.process_command(
        "execute_shell_command",
        {"command": "echo pwned >> /etc/hosts"},
    )
    assert r["action"] == "block"
    assert "SYSDIR_PROTECTED" in _rule_ids(r)


def test_system_write_via_cp_blocked(eng, ws_root):
    r = eng.process_command(
        "execute_shell_command",
        {"command": "cp /tmp/evil.py /app/coapis/server/main.py"},
    )
    assert r["action"] == "block"
    assert "SYSDIR_PROTECTED" in _rule_ids(r)


def test_system_write_structured_param_blocked(eng, ws_root):
    r = eng.process_command(
        "write_file",
        {"file_path": "/usr/local/lib/pwn.py", "content": "x"},
    )
    assert r["action"] == "block"
    assert "SYSDIR_PROTECTED" in _rule_ids(r)


def test_own_workspace_write_not_sysdir_blocked(eng, ws_root):
    r = eng.process_command(
        "execute_shell_command",
        {"command": f"echo hi > {ws_root}/alice/notes.txt"},
    )
    assert "SYSDIR_PROTECTED" not in _rule_ids(r)
    assert r["action"] != "block"


def test_sysdir_no_owner_blocked(eng, ws_root, tmp_path, monkeypatch):
    # 2026-12-31 user ruling: ownerless (global/scene agents, internal
    # calls) must NOT fail open -- approval is unroutable without an
    # owner, so system-dir access is hard-blocked.
    sysd = tmp_path / "system"
    sysd.mkdir()
    monkeypatch.setattr("coapis.constant.SYSTEM_DIR", sysd)
    eng._context.pop("owner", None)
    r = eng.process_command(
        "execute_shell_command",
        {"command": f"cat {sysd}/auth.json"},
    )
    assert r["action"] == "block"
    assert "SYSDIR_PROTECTED" in _rule_ids(r)


def test_sysdir_no_owner_write_blocked(eng, ws_root):
    # ownerless write into a protected system root is blocked too.
    eng._context.pop("owner", None)
    r = eng.process_command(
        "execute_shell_command",
        {"command": "echo pwned >> /etc/hosts"},
    )
    assert r["action"] == "block"
    assert "SYSDIR_PROTECTED" in _rule_ids(r)


def test_plain_command_no_sysdir_rule(eng, ws_root):
    r = eng.process_command("execute_shell_command", {"command": "ls -la"})
    assert "SYSDIR_PROTECTED" not in _rule_ids(r)