# -*- coding: utf-8 -*-
"""Tests for platform base rules (single source of truth) and identity seeding.

All symbols referenced here were verified to exist in
``coapis.agents.base_rules`` / ``coapis.agents.prompt``.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from coapis.agents import base_rules as br  # noqa: E402
from coapis.agents.prompt import _apply_base_rules  # noqa: E402


# --------------------------------------------------------------------------
# Base rules segment
# --------------------------------------------------------------------------

def test_base_rules_segment_is_non_empty_and_stamped():
    seg = br.build_base_rules_segment()
    assert seg, "base rules must produce a segment"
    assert seg.endswith("---\n\n")


def test_base_rules_covers_platform_disciplines():
    body = br.load_base_rules()
    # These four headings are the contract of what the platform guarantees.
    for heading in ("\u5b89\u5168\u4e0e\u6743\u9650", "\u5de5\u5177\u4e0e\u6267\u884c\u7eaa\u5f8b",
                    "\u8bb0\u5fc6\u4e0e\u4e0a\u4e0b\u6587\u7eaa\u5f8b", "\u573a\u666f\u4e0e\u8f93\u51fa\u7eaa\u5f8b"):
        assert heading in body, "missing discipline section: %s" % heading


def test_base_rules_load_never_raises(monkeypatch):
    # A broken TEMPLATES_DIR must fall back to the builtin text, not explode.
    import coapis.constant as const
    monkeypatch.setattr(const, "TEMPLATES_DIR", Path("/nonexistent/tpath"), raising=False)
    body = br.load_base_rules()
    assert body and "PLATFORM" not in body[:10]


# --------------------------------------------------------------------------
# Template stamp
# --------------------------------------------------------------------------

def test_stamp_roundtrip_and_single_stamp_on_bump():
    text = "# AGENTS\nuser content\n"
    v1 = br.apply_stamp(text, 1)
    assert br.read_stamp(v1) == 1
    assert v1.count("coapis:tpl:v") == 1
    v2 = br.apply_stamp(v1, 2)
    assert br.read_stamp(v2) == 2
    # Bumping must replace in place, never stack a second stamp.
    assert v2.count("coapis:tpl:v") == 1
    assert "user content" in v2


def test_read_stamp_missing_returns_none():
    assert br.read_stamp("# no stamp here\n") is None


# --------------------------------------------------------------------------
# Identity seeding
# --------------------------------------------------------------------------

@pytest.fixture()
def fake_templates(tmp_path, monkeypatch):
    tdir = tmp_path / "templates"
    for layer in ("user_level", "agent_level"):
        (tdir / layer).mkdir(parents=True)
        (tdir / layer / "AGENTS.md").write_text("# AGENTS %s\n" % layer, encoding="utf-8")
        (tdir / layer / "SOUL.md").write_text("# SOUL\n", encoding="utf-8")
        (tdir / layer / "PROFILE.md").write_text("# PROFILE\n", encoding="utf-8")
        (tdir / layer / "MEMORY.md").write_text("<!-- coapis:sediment:start -->\n", encoding="utf-8")
    # Only the user-level layer carries the optional bootstrap/heartbeat files.
    (tdir / "user_level" / "BOOTSTRAP.md").write_text("# BOOTSTRAP\n", encoding="utf-8")
    (tdir / "user_level" / "HEARTBEAT.md").write_text("# HEARTBEAT\n", encoding="utf-8")
    import coapis.constant as const
    monkeypatch.setattr(const, "TEMPLATES_DIR", tdir, raising=False)
    return tdir


def test_ensure_identity_files_seeds_and_stamps(tmp_path, fake_templates):
    ws = tmp_path / "ws"
    ws.mkdir()
    # "global_default" is not a sub-agent -> full user_level identity set.
    res = br.ensure_identity_files(ws, "global_default")
    assert res["copied"] == 6, res
    assert res["stamped"] == res["copied"]
    stamped = (ws / "AGENTS.md").read_text(encoding="utf-8")
    assert br.read_stamp(stamped) == br.BASE_RULES_VERSION
    assert "user_level" in stamped
    assert (ws / "HEARTBEAT.md").is_file()


def test_sub_agent_seeds_minimal_set_from_agent_level(tmp_path, fake_templates):
    ws = tmp_path / "ws"
    ws.mkdir()
    res = br.ensure_identity_files(ws, "worker-x")
    # Mirrors the long-standing rule: a bare agent id (incl. "default") is a
    # sub-agent and must not receive BOOTSTRAP.md / HEARTBEAT.md.
    assert res["copied"] == 4, res
    assert "agent_level" in (ws / "AGENTS.md").read_text(encoding="utf-8")
    assert not (ws / "HEARTBEAT.md").exists()
    assert (ws / "MEMORY.md").is_file()


def test_ensure_identity_files_never_overwrites_user_content(tmp_path, fake_templates):
    ws = tmp_path / "ws"
    ws.mkdir()
    mine = "# AGENTS\nmy own rules\n"
    (ws / "AGENTS.md").write_text(mine, encoding="utf-8")
    res = br.ensure_identity_files(ws, "global_default")
    assert (ws / "AGENTS.md").read_text(encoding="utf-8") == mine
    assert br.read_stamp((ws / "AGENTS.md").read_text(encoding="utf-8")) is None
    assert res["copied"] == 5  # everything except the file the user already owns


def test_sub_agent_gets_smaller_identity_set():
    sub, sub_layer = br.identity_layer(True)
    full, full_layer = br.identity_layer(False)
    assert sub_layer == "agent_level" and full_layer == "user_level"
    assert set(sub).issubset(set(full))
    assert "HEARTBEAT.md" not in sub
    assert br._is_sub_agent_id("worker-x", False) is True
    assert br._is_sub_agent_id("global_default", False) is False
    assert br._is_sub_agent_id("user:alice", False) is False
    assert br._is_sub_agent_id("worker-x", True) is False


def test_ensure_identity_files_reports_error_not_raises(tmp_path, monkeypatch):
    import coapis.constant as const
    monkeypatch.setattr(const, "TEMPLATES_DIR", tmp_path / "missing", raising=False)
    res = br.ensure_identity_files(tmp_path / "ws", "default")
    assert res["copied"] == 0
    assert res["error"]


# --------------------------------------------------------------------------
# Read-only health check
# --------------------------------------------------------------------------

def test_inspect_identity_files_flags_legacy_untracked_files(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "AGENTS.md").write_text("# legacy, no stamp\n", encoding="utf-8")
    (ws / "SOUL.md").write_text(
        br.apply_stamp("# soul\n", br.BASE_RULES_VERSION), encoding="utf-8",
    )
    rep = br.inspect_identity_files(ws, "default")
    assert rep["base_rules_version"] == br.BASE_RULES_VERSION
    assert rep["untracked"] == ["AGENTS.md"]
    assert rep["outdated"] == []
    by_name = {f["name"]: f for f in rep["files"]}
    assert by_name["AGENTS.md"]["exists"] is True
    assert by_name["PROFILE.md"]["exists"] is False


def test_inspect_identity_files_flags_outdated(tmp_path, monkeypatch):
    import coapis.constant as const
    monkeypatch.setattr(const, "TEMPLATES_DIR", tmp_path / "tp", raising=False)
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "AGENTS.md").write_text(br.apply_stamp("# old\n", 0), encoding="utf-8")
    rep = br.inspect_identity_files(ws, "default")
    assert rep["outdated"] == ["AGENTS.md"]
    assert rep["untracked"] == []


# --------------------------------------------------------------------------
# Assembly contract: base rules must outrank workspace structural files
# --------------------------------------------------------------------------

def test_apply_base_rules_prepends_above_structural_files():
    seg = br.build_base_rules_segment()
    prompt = "ZZENVHEAD\nnow\n\nZZWSHEAD\nworkspace rule\n"
    merged = _apply_base_rules(prompt, seg)
    # Base rules must outrank the workspace structural files.
    assert merged.startswith(seg)
    assert merged.index(seg[:8]) < merged.index("ZZWSHEAD")


def test_apply_base_rules_empty_is_identity():
    assert _apply_base_rules("P", "") == "P"


def test_build_base_rules_segment_survives_bad_templates(monkeypatch):
    import coapis.constant as const
    monkeypatch.setattr(const, "TEMPLATES_DIR", Path("/nonexistent/tpath"), raising=False)
    # Must fall back to builtin instead of returning empty.
    assert br.build_base_rules_segment()
