#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Merge the tool-guard config into the single source (C2 migration).

Why this exists
~~~~~~~~~~~~~~~
C2 made ``{WORKING_DIR}/system/tool_guard.yaml`` the *only* tool-guard config
source.  Two situations have to be folded into it:

1. An **old runtime copy** (written by the pre-C2 console) that is stale: it
   predates the C1 rule build-out, so it lacks the new rules and the
   ``path_guard`` section.
2. **Legacy ``config.json`` keys** (``security.tool_guard.*``,
   ``security.file_guard.*``) that the pre-C2 console wrote and that the
   engine never read.

Merge policy (conservative — operator edits win):

* the shipped YAML is the *baseline* (new rules, path_guard, evasion list);
* the runtime copy's operator edits are overlaid on top:
  ``access_control.{enabled,guarded_tools,denied_tools,custom_rules,disabled_rules}``,
  ``path_guard.{enabled,sensitive_files}``, ``evasion_checks``, per-command
  ``level``/``action`` overrides, per-rule ``action``/``severity``/``enabled``
  overrides, plus any rule/command the baseline does not have;
* legacy ``config.json`` values are overlaid last (they are the newest
  operator intent for the master switch and the path list).

Usage::

    python scripts/migrate_tool_guard_single_source.py --dry-run   # default
    python scripts/migrate_tool_guard_single_source.py --apply     # writes
    python scripts/migrate_tool_guard_single_source.py --config-json /path/config.json

A timestamped backup of the previous runtime file is written next to it.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[1]
SERVER = REPO / "server"
sys.path.insert(0, str(SERVER))

from coapis.security.tool_guard.config_store import (  # noqa: E402
    SHIPPED_YAML,
    _sha256,
    runtime_yaml_path,
)

_AC_KEYS = (
    "enabled",
    "guarded_tools",
    "denied_tools",
    "custom_rules",
    "disabled_rules",
)


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8")) or {}
    except json.JSONDecodeError:
        return {}


def merge(
    base: dict[str, Any],
    runtime: dict[str, Any],
    legacy_cfg: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Return (merged, notes)."""
    notes: list[str] = []
    out: dict[str, Any] = dict(base)

    # ── access_control ────────────────────────────────────────────────
    ac_out = dict(base.get("access_control") or {})
    ac_rt = runtime.get("access_control") or {}
    for key in _AC_KEYS:
        if key in ac_rt and ac_rt[key] not in (None,):
            if ac_out.get(key) != ac_rt[key]:
                notes.append(f"access_control.{key}: runtime wins")
            ac_out[key] = ac_rt[key]
    sec = (legacy_cfg.get("security") or {})
    tg_json = sec.get("tool_guard") or {}
    for key in _AC_KEYS:
        if key in tg_json and tg_json[key] is not None:
            notes.append(f"access_control.{key}: from config.json")
            ac_out[key] = tg_json[key]
    out["access_control"] = ac_out

    # ── path_guard (new in C1; seed from legacy file_guard if present) ──
    pg_out = dict(base.get("path_guard") or {})
    pg_rt = runtime.get("path_guard") or {}
    for key in ("enabled", "sensitive_files"):
        if key in pg_rt:
            pg_out[key] = pg_rt[key]
            notes.append(f"path_guard.{key}: runtime wins")
    fg_json = sec.get("file_guard") or {}
    if "enabled" in fg_json:
        pg_out["enabled"] = fg_json["enabled"]
        notes.append("path_guard.enabled: from config.json security.file_guard")
    if fg_json.get("sensitive_files"):
        pg_out["sensitive_files"] = fg_json["sensitive_files"]
        notes.append(
            "path_guard.sensitive_files: from config.json security.file_guard",
        )
    out["path_guard"] = pg_out

    # ── evasion_checks ────────────────────────────────────────────────
    ev_out = dict(base.get("evasion_checks") or {})
    ev_rt = runtime.get("evasion_checks") or {}
    ev_out.update(ev_rt)
    if "shell_evasion_checks" in tg_json:
        ev_out.update(tg_json["shell_evasion_checks"] or {})
        notes.append("evasion_checks: from config.json")
    out["evasion_checks"] = ev_out

    # ── commands: baseline + operator overrides ───────────────────────
    cmd_out = dict(base.get("commands") or {})
    for name, entry in (runtime.get("commands") or {}).items():
        if name not in cmd_out:
            cmd_out[name] = entry
            notes.append(f"commands.{name}: runtime-only entry kept")
            continue
        if not isinstance(entry, dict):
            continue
        for field in ("level", "action", "desc"):
            if field in entry and entry[field] != cmd_out[name].get(field):
                notes.append(f"commands.{name}.{field}: runtime wins")
                cmd_out[name][field] = entry[field]
        for field in ("demotion_rules", "exceptions", "cross_rules"):
            if field in entry:
                cmd_out[name][field] = entry[field]
    out["commands"] = cmd_out

    # ── global_rules: baseline + operator overrides by id ─────────────
    rules_out = list(base.get("global_rules") or [])
    by_id = {r.get("id"): r for r in rules_out if isinstance(r, dict)}
    for rule in runtime.get("global_rules") or []:
        if not isinstance(rule, dict):
            continue
        rid = rule.get("id")
        if rid in by_id:
            for field in ("action", "severity", "enabled", "description"):
                if field in rule and rule[field] != by_id[rid].get(field):
                    notes.append(f"global_rules.{rid}.{field}: runtime wins")
                    by_id[rid][field] = rule[field]
        else:
            rules_out.append(rule)
            notes.append(f"global_rules.{rid}: runtime-only rule kept")
    out["global_rules"] = rules_out

    # ── anything else the runtime has and the baseline lacks ──────────
    for key, value in runtime.items():
        if key not in out:
            out[key] = value
            notes.append(f"{key}: runtime-only section kept")

    return out, notes


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="write the merged file")
    ap.add_argument(
        "--runtime",
        default=None,
        help="runtime YAML to merge (default: SYSTEM_DIR/tool_guard.yaml)",
    )
    ap.add_argument(
        "--config-json",
        default=None,
        help="legacy config.json to fold in (default: SYSTEM_DIR/config.json)",
    )
    ap.add_argument(
        "--shipped",
        default=None,
        help="shipped baseline (default: package system/tool_guard.yaml)",
    )
    args = ap.parse_args()

    runtime_path = Path(args.runtime) if args.runtime else runtime_yaml_path()
    shipped_path = Path(args.shipped) if args.shipped else SHIPPED_YAML
    cfg_path = (
        Path(args.config_json)
        if args.config_json
        else runtime_path.parent / "config.json"
    )

    base = _load_yaml(shipped_path)
    runtime = _load_yaml(runtime_path)
    legacy = _load_json(cfg_path)

    if not base:
        print(f"ERROR: shipped baseline not readable: {shipped_path}")
        return 2

    from coapis.security.tool_guard.config_store import is_pristine_seed

    pristine = is_pristine_seed(runtime)
    if pristine:
        # Nobody edited the runtime copy (seeded snapshot, or a pre-meta file
        # identical to the baseline): the shipped baseline wins, and only the
        # legacy config.json values are folded in as operator intent.
        notes_runtime: list[str] = []
        merged, notes_json = merge(base, {}, legacy)
        notes = [
            "runtime copy is a pristine seed (no console edit recorded) → "
            "adopting the shipped baseline",
        ] + notes_json
    else:
        merged, notes = merge(base, runtime, legacy)

    # Record that the merged file's baseline is *this* shipped version, so the
    # engine's pristine-refresh check (config_store.refresh_pristine_runtime)
    # treats the result as up to date instead of warning on every start.
    merged_meta = merged.get("meta")
    if not isinstance(merged_meta, dict):
        merged_meta = {}
        merged["meta"] = merged_meta
    merged_meta["seeded_from"] = _sha256(shipped_path)

    print(f"shipped : {shipped_path}  (global_rules={len(base.get('global_rules') or [])})")
    print(f"runtime : {runtime_path}  exists={runtime_path.exists()} "
          f"(global_rules={len(runtime.get('global_rules') or [])})")
    print(f"json    : {cfg_path}  exists={cfg_path.exists()} "
          f"tool_guard_keys={sorted((legacy.get('security') or {}).get('tool_guard') or {})}")
    print(f"merged  : global_rules={len(merged.get('global_rules') or [])} "
          f"commands={len(merged.get('commands') or [])} "
          f"path_guard={'yes' if merged.get('path_guard') else 'no'}")
    print("\noperator edits preserved:")
    for n in notes:
        print(f"  - {n}")
    if not notes:
        print("  (none — runtime had no edits beyond the baseline)")

    if not args.apply:
        print("\nDRY-RUN: nothing written.  Re-run with --apply.")
        return 0

    if runtime_path.exists():
        stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = runtime_path.with_suffix(f".yaml.bak-{stamp}")
        shutil.copyfile(runtime_path, backup)
        print(f"backup  : {backup}")

    runtime_path.parent.mkdir(parents=True, exist_ok=True)
    with open(runtime_path, "w", encoding="utf-8") as fh:
        yaml.dump(
            merged,
            fh,
            allow_unicode=True,
            default_flow_style=False,
            sort_keys=False,
            width=120,
        )
    print(f"applied : {runtime_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
