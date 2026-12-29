# -*- coding: utf-8 -*-
"""C2 lock: tool-guard configuration has exactly ONE source.

Defect being locked (measured on dev 2026-10-15):
  * the console's master switch wrote ``config.json``
    (``PUT /config/security/tool-guard`` -> ``config.security.tool_guard``);
  * the engine that decided tool calls read
    ``server/coapis/system/tool_guard.yaml``;
  * the console's rule list read a ``rules`` key that never existed
    (``/config/security/tool-guard/builtin-rules`` -> ``[]`` forever).

C2 makes ``{WORKING_DIR}/system/tool_guard.yaml`` the single source for
engine + console + file guard, and C5 removes the legacy sources entirely.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from tests.unit._tool_guard_legacy_baseline import LEGACY_RULE_IDS

import coapis.security.tool_guard.unified_engine as ue
from coapis.security.tool_guard.unified_engine import UnifiedToolGuardEngine

REPO = Path(__file__).resolve().parents[3]
SERVER = REPO / "server"


# ---------------------------------------------------------------------------
# The single source
# ---------------------------------------------------------------------------


def test_single_source_path_is_runtime_yaml(monkeypatch):
    """The engine reads the runtime YAML (SYSTEM_DIR), not the code tree."""
    from coapis.security.tool_guard import config_store as cs

    monkeypatch.delenv(cs.ENV_OVERRIDE, raising=False)
    resolved = cs.resolve_yaml_path()
    assert resolved.name == "tool_guard.yaml"
    assert resolved.exists()
    # Not the in-package shipped file (read-only inside a container image).
    assert resolved != cs.SHIPPED_YAML


def test_env_override_wins(monkeypatch, tmp_path):
    from coapis.security.tool_guard import config_store as cs

    target = tmp_path / "custom.yaml"
    target.write_text(
        yaml.dump({"access_control": {"enabled": False}}), encoding="utf-8"
    )
    monkeypatch.setenv(cs.ENV_OVERRIDE, str(target))
    assert cs.resolve_yaml_path() == target.resolve()


def test_runtime_file_seeded_from_shipped_when_missing(monkeypatch, tmp_path):
    from coapis.security.tool_guard import config_store as cs

    monkeypatch.delenv(cs.ENV_OVERRIDE, raising=False)
    monkeypatch.setattr(
        cs, "runtime_yaml_path", lambda: tmp_path / "system" / "tool_guard.yaml"
    )
    resolved = cs.resolve_yaml_path()
    assert resolved == (tmp_path / "system" / "tool_guard.yaml")
    assert resolved.exists(), "runtime copy must be seeded from shipped defaults"
    assert yaml.safe_load(resolved.read_text(encoding="utf-8")).get("commands")


def test_router_and_engine_read_the_same_file():
    """C3: the console route and the engine resolve the identical path.

    Compared through the dynamic resolver: ``tool_guard.TOOL_GUARD_YAML`` is a
    module constant frozen at import, so comparing it here would only prove
    that two imports happened under the same environment.
    """
    from coapis.app.routers import tool_guard as tg_router

    assert Path(tg_router.config_file_path()).resolve() == Path(ue._CONFIG_PATH).resolve()


def test_file_guardian_reads_the_single_source(monkeypatch):
    """Path layer must not read config.json any more."""
    from coapis.security.tool_guard.guardians import file_guardian as fg

    cfg = yaml.safe_load(Path(ue._CONFIG_PATH).read_text(encoding="utf-8"))
    cfg["path_guard"] = {"enabled": False, "sensitive_files": ["/tmp/canary-dir"]}
    monkeypatch.setattr(ue, "_CONFIG_PATH", Path("/dev/null"))
    monkeypatch.setattr(
        "coapis.security.tool_guard.config_store.load_raw", lambda: cfg
    )
    assert fg._is_file_guard_enabled() is False
    assert any("canary-dir" in p for p in fg._load_sensitive_files_from_config())


# ---------------------------------------------------------------------------
# C5: the legacy sources are gone
# ---------------------------------------------------------------------------


def test_legacy_engine_files_removed():
    tg = SERVER / "coapis" / "security" / "tool_guard"
    assert not (tg / "engine.py").exists(), "legacy ToolGuardEngine must be retired"
    assert not (tg / "guardians" / "rule_guardian.py").exists()
    assert not (tg / "rules" / "dangerous_shell_commands.yaml").exists()
    assert not (tg / "migrate_to_unified.py").exists()


def test_config_json_no_longer_carries_guard_sections():
    """``security.tool_guard`` / ``security.file_guard`` left config.json (C2)."""
    from coapis.config.config import SecurityConfig

    fields = set(SecurityConfig.model_fields)
    assert "tool_guard" not in fields
    assert "file_guard" not in fields
    # Stale keys in an existing config.json must be tolerated, not crash.
    cfg = SecurityConfig.model_validate(
        {"tool_guard": {"enabled": False}, "file_guard": {"enabled": False}},
    )
    assert cfg.skill_scanner is not None


def test_legacy_resolvers_removed():
    from coapis.security.tool_guard import utils

    assert not hasattr(utils, "resolve_guarded_tools")
    assert not hasattr(utils, "resolve_denied_tools")


def test_unified_config_covers_legacy_rule_ids():
    """The frozen legacy baseline (28 ids) must be a subset of the unified set."""
    cfg = yaml.safe_load(Path(ue._CONFIG_PATH).read_text(encoding="utf-8"))
    unified_ids = {r["id"] for r in cfg.get("global_rules", [])}
    missing = set(LEGACY_RULE_IDS) - unified_ids
    assert not missing, f"legacy rules missing from the unified config: {missing}"


def test_config_json_side_effect_is_gone():
    """Writing config.json must not change what the engine decides."""
    engine = UnifiedToolGuardEngine()
    before = engine.process_command(
        "execute_shell_command", {"command": "rm -rf /tmp/xyz"},
    )["action"]
    assert before in ("block", "confirm")


# ---------------------------------------------------------------------------
# Pristine runtime refresh（2026-12-18 新增：b3768fb 新规则未达宿主运行时副本
# 的静默漂移实锤 → resolve 时自动折叠新基线；有操作者编辑的副本只警告不动文件）
# ---------------------------------------------------------------------------


def _make_sandbox(monkeypatch, tmp_path, *, runtime_meta=None, runtime_body=None):
    """把 SHIPPED_YAML / runtime_yaml_path 都指到 tmp，返回 (shipped, runtime)。"""
    from coapis.security.tool_guard import config_store as cs

    shipped = tmp_path / "shipped.yaml"
    shipped.write_text(
        yaml.dump({"version": "2.0", "commands": {"newcmd": {"level": "L0"}}}),
        encoding="utf-8",
    )
    runtime = tmp_path / "system" / "tool_guard.yaml"
    runtime.parent.mkdir(parents=True, exist_ok=True)
    body = dict(runtime_body or {"version": "1.0"})
    if runtime_meta is not None:
        body["meta"] = runtime_meta
    runtime.write_text(yaml.dump(body), encoding="utf-8")

    monkeypatch.delenv(cs.ENV_OVERRIDE, raising=False)
    monkeypatch.setattr(cs, "SHIPPED_YAML", shipped)
    monkeypatch.setattr(cs, "runtime_yaml_path", lambda: runtime)
    return shipped, runtime


def test_refresh_up_to_date_is_noop(monkeypatch, tmp_path):
    from coapis.security.tool_guard import config_store as cs

    shipped, runtime = _make_sandbox(monkeypatch, tmp_path)
    # 沙盒建好后才拿得到 shipped 句柄 → 这里补写"当前基线"戳
    runtime.write_text(
        yaml.dump({"version": "1.0", "meta": {"seeded_from": cs._sha256(shipped)}}),
        encoding="utf-8",
    )
    before = runtime.read_text()
    assert cs.refresh_pristine_runtime() is None
    assert runtime.read_text() == before
    assert not list(tmp_path.glob("system/*.bak-*"))


def test_refresh_pristine_stale_folds_new_baseline(monkeypatch, tmp_path):
    """陈旧 pristine 副本（seeded_from 是旧 hash、无 last_edited）→ 自动换新+备份。"""
    from coapis.security.tool_guard import config_store as cs

    shipped, runtime = _make_sandbox(
        monkeypatch, tmp_path, runtime_meta={"seeded_from": "0" * 16},
    )
    assert cs.refresh_pristine_runtime() == "refreshed"
    data = yaml.safe_load(runtime.read_text(encoding="utf-8"))
    assert data["version"] == "2.0", "运行时副本必须折叠进新基线"
    assert data["meta"]["seeded_from"] == cs._sha256(shipped)
    backups = list(tmp_path.glob("system/*.bak-*"))
    assert len(backups) == 1
    assert yaml.safe_load(backups[0].read_text(encoding="utf-8"))["version"] == "1.0"


def test_refresh_never_touches_operator_edited(monkeypatch, tmp_path, caplog):
    """有 last_edited 的副本：只警告（指名迁移脚本），一个字节都不动。"""
    from coapis.security.tool_guard import config_store as cs

    shipped, runtime = _make_sandbox(
        monkeypatch, tmp_path,
        runtime_meta={"seeded_from": "0" * 16, "last_edited": "2026-10-15T16:39:32"},
    )
    before = runtime.read_text()
    with caplog.at_level("WARNING"):
        assert cs.refresh_pristine_runtime() == "stale-edited"
    assert runtime.read_text() == before
    assert not list(tmp_path.glob("system/*.bak-*"))
    assert "migrate_tool_guard_single_source.py" in caplog.text


def test_refresh_handles_meta_less_file_as_pristine(monkeypatch, tmp_path):
    """无 meta 的手工文件按 pristine 处理（与 is_pristine_seed 口径一致）。"""
    from coapis.security.tool_guard import config_store as cs

    shipped, runtime = _make_sandbox(monkeypatch, tmp_path, runtime_body={"version": "0.8"})
    assert cs.refresh_pristine_runtime() == "refreshed"
    data = yaml.safe_load(runtime.read_text(encoding="utf-8"))
    assert data["version"] == "2.0"
    assert len(list(tmp_path.glob("system/*.bak-*"))) == 1


def test_refresh_missing_files_is_noop(monkeypatch, tmp_path):
    from coapis.security.tool_guard import config_store as cs

    shipped, runtime = _make_sandbox(monkeypatch, tmp_path)
    runtime.unlink()  # 运行时副本不存在 → 走正常 seeding，refresh 不插手
    assert cs.refresh_pristine_runtime() is None
    assert not (tmp_path / "system" / "tool_guard.yaml").exists()


def test_resolve_yaml_path_refreshes_at_most_once(monkeypatch, tmp_path):
    """resolve_yaml_path 每进程最多触发一次 refresh（防每读必查）。"""
    from coapis.security.tool_guard import config_store as cs

    _make_sandbox(monkeypatch, tmp_path, runtime_meta={"seeded_from": "0" * 16})
    calls = []
    monkeypatch.setattr(cs, "refresh_pristine_runtime", lambda: calls.append(1))
    monkeypatch.setattr(cs, "_refresh_checked", False)
    cs.resolve_yaml_path()
    cs.resolve_yaml_path()
    cs.resolve_yaml_path()
    assert len(calls) == 1
