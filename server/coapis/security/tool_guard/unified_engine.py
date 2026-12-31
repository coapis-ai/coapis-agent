# -*- coding: utf-8 -*-
"""Unified Tool Guard Engine.

Single entry point for all tool-call security checks.
Loads from ``system/tool_guard.yaml`` and implements a three-layer pipeline:

  Layer 1: Access Control — guarded / denied tools
  Layer 2: Command Classification — L0-L4 levels, L0 skips rule matching
  Layer 3: Pattern Rules — regex matching (command-specific + cross-command)
  Layer 4: Evasion Detection — obfuscation / quote-state analysis

Usage::

    from coapis.security.tool_guard.unified_engine import get_unified_engine

    engine = get_unified_engine()
    result = engine.process_command("execute_shell_command", {"command": "rm -rf /"})
    if result["action"] == "block":
        logger.warning("Blocked: %s", result["reason"])
"""
from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Any

import yaml

from .unified_models import (
    AccessControlConfig,
    CommandEntry,
    CommandRule,
    PatternRule,
    ToolGuardConfig,
)
from .config_store import resolve_yaml_path
from .content_guard import (
    ContentWriteDecision,
    evaluate_shell_content,
)
from .models import GuardFinding, GuardSeverity, GuardThreatCategory

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config loader
# ---------------------------------------------------------------------------

#: Single source of truth (C2): the runtime YAML in ``SYSTEM_DIR``, seeded
#: from the shipped defaults.  Console routes resolve the *same* path.
_CONFIG_PATH = resolve_yaml_path()


def config_path() -> Path:
    """The YAML file this engine reads (identical to the console's target)."""
    return _CONFIG_PATH


def _load_config() -> ToolGuardConfig:
    """Load and parse ``system/tool_guard.yaml``."""
    try:
        with open(_CONFIG_PATH, encoding="utf-8") as f:
            data = yaml.safe_load(f)
        return ToolGuardConfig(**(data or {}))
    except FileNotFoundError:
        logger.warning("tool_guard.yaml not found at %s, using defaults", _CONFIG_PATH)
        return ToolGuardConfig()
    except Exception as exc:
        logger.error("Failed to load tool_guard.yaml: %s", exc)
        return ToolGuardConfig()


# ---------------------------------------------------------------------------
# Action helpers
# ---------------------------------------------------------------------------

# Escalation order for the final decision: the strictest contributor wins.
_ACTION_ORDER: dict[str, int] = {
    "allow": 0,
    "audit": 1,
    "confirm": 2,
    "block": 3,
}

# Minimum action implied by a finding's severity.  Keeps the unified engine
# at least as strict as the legacy severity-driven approval model
# (CRITICAL → block, HIGH → user approval).
_SEV_MIN_ACTION: dict[str, str] = {
    "CRITICAL": "block",
    "HIGH": "confirm",
    "MEDIUM": "audit",
    "LOW": "audit",
    "INFO": "allow",
}


# Severity -> risk level for path-layer findings on file tools.  Shell commands
# get their level from PatternRule.level; file tools (read_file/write_file ...)
# have no PatternRule, so the level was left None and the approval gate
# (level in L3/L4 + non-empty rules) never fired -> sensitive-file reads via
# file tools shadow-passed.  HIGH/CRITICAL -> L4 keeps parity with
# `cat /etc/shadow` (TOOL_CMD_CREDENTIAL_FILES -> L4).  (2026-12-30 re-audit.)
_SEV_TO_LEVEL: dict[str, str] = {
    "CRITICAL": "L4",
    "HIGH": "L4",
    "MEDIUM": "L3",
    "LOW": "L2",
    "INFO": "L1",
    "SAFE": "L0",
}


def _sev_to_level(severity: Any) -> str:
    """Map a finding severity (enum or string) to its risk level."""
    name = getattr(severity, "value", severity)
    return _SEV_TO_LEVEL.get(str(name).upper(), "L3")


def _sev_min_action(severity: Any) -> str:
    """Map a severity (enum or string) to its minimum implied action."""
    name = getattr(severity, "value", severity)
    return _SEV_MIN_ACTION.get(str(name).upper(), "audit")


def _max_action(*actions: str) -> str:
    """Return the strictest action among *actions* (default ``allow``)."""
    best = "allow"
    for a in actions:
        if _ACTION_ORDER.get(str(a).lower(), 0) > _ACTION_ORDER.get(best, 0):
            best = str(a).lower()
    return best


def _effective_rule_action(rule: PatternRule) -> str:
    """Authored action raised to the floor implied by the rule's severity."""
    authored = str(rule.action or "audit").lower()
    floor = _sev_min_action(rule.severity)
    return _max_action(authored, floor)


# ---------------------------------------------------------------------------
# Severity helpers
# ---------------------------------------------------------------------------

_SEVERITY_ORDER = {
    "CRITICAL": 4,
    "HIGH": 3,
    "MEDIUM": 2,
    "LOW": 1,
    "INFO": 0,
}

_SEVERITY_MAP = {
    "CRITICAL": GuardSeverity.CRITICAL,
    "HIGH": GuardSeverity.HIGH,
    "MEDIUM": GuardSeverity.MEDIUM,
    "LOW": GuardSeverity.LOW,
    "INFO": GuardSeverity.INFO,
}

_CATEGORY_MAP = {
    "command_injection": GuardThreatCategory.COMMAND_INJECTION,
    "code_execution": GuardThreatCategory.CODE_EXECUTION,
    "network_abuse": GuardThreatCategory.NETWORK_ABUSE,
    "privilege_escalation": GuardThreatCategory.PRIVILEGE_ESCALATION,
    "sensitive_file_access": GuardThreatCategory.SENSITIVE_FILE_ACCESS,
    "data_exfiltration": GuardThreatCategory.DATA_EXFILTRATION,
    "resource_abuse": GuardThreatCategory.RESOURCE_ABUSE,
    "prompt_injection": GuardThreatCategory.PROMPT_INJECTION,
    "path_traversal": GuardThreatCategory.PATH_TRAVERSAL,
    "credential_exposure": GuardThreatCategory.CREDENTIAL_EXPOSURE,
    "package_management": GuardThreatCategory.RESOURCE_ABUSE,
    "container_management": GuardThreatCategory.RESOURCE_ABUSE,
}


def _max_severity(findings: list[GuardFinding]) -> GuardSeverity:
    """Return the highest severity from findings, or SAFE."""
    if not findings:
        return GuardSeverity.SAFE
    best = -1
    result = GuardSeverity.SAFE
    for f in findings:
        val = _SEVERITY_ORDER.get(f.severity.value, -1)
        if val > best:
            best = val
            result = f.severity
    return result


# ---------------------------------------------------------------------------
# Command parser
# ---------------------------------------------------------------------------

def _extract_command_name(command_str: str) -> str | None:
    """Extract the first command name from a shell command string.

    Handles: ``sudo rm ...`` → ``rm``, ``env VAR=val cmd ...`` → ``cmd``,
    ``bash -c "..."`` → ``bash``.
    """
    import shlex
    try:
        tokens = shlex.split(command_str, posix=True)
    except ValueError:
        tokens = command_str.split()

    skip_prefixes = {"sudo", "doas", "pkexec", "time", "nice", "nohup"}
    skip_env_prefixes = {"env", "export"}

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in skip_prefixes:
            i += 1
            continue
        if tok in skip_env_prefixes:
            # skip `env VAR=val` pairs
            i += 1
            while i < len(tokens) and "=" in tokens[i] and not tokens[i].startswith("-"):
                i += 1
            continue
        # skip env assignments like `FOO=bar cmd`
        if "=" in tok and not tok.startswith("-") and tok[0].isalpha():
            i += 1
            continue
        return tok
    return None


def _extract_sub_command(command_str: str, cmd_name: str | None) -> str | None:
    """Extract the sub-command from a shell command string.

    For ``git status`` → ``status``, ``npm install --save`` → ``install``.
    Skips flags (``-v``, ``--help``) to find the first positional arg
    after the command name.
    """
    if not cmd_name:
        return None
    import shlex
    try:
        tokens = shlex.split(command_str, posix=True)
    except ValueError:
        tokens = command_str.split()

    skip_prefixes = {"sudo", "doas", "pkexec", "time", "nice", "nohup"}
    skip_env_prefixes = {"env", "export"}

    found_cmd = False
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in skip_prefixes:
            i += 1
            continue
        if tok in skip_env_prefixes:
            i += 1
            while i < len(tokens) and "=" in tokens[i] and not tokens[i].startswith("-"):
                i += 1
            continue
        if "=" in tok and not tok.startswith("-") and tok[0].isalpha():
            i += 1
            continue
        if not found_cmd:
            # This should be cmd_name
            if tok == cmd_name:
                found_cmd = True
            i += 1
            continue
        # After cmd_name, skip flags to find sub-command
        if tok.startswith("-"):
            # Flags with values: -X POST, --data '...'
            if tok in ("-X", "-d", "-F", "-T", "-o", "-O", "-L", "-e", "-A", "-H"):
                i += 2  # skip flag + value
                continue
            i += 1
            continue
        # First non-flag token after cmd_name = sub-command
        return tok
    return None


#: URLs are not filesystem targets — strip them before scanning for paths.
_URL_RE = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"|;&)]*")
#: Absolute path-like tokens *anywhere* in the command string, including
#: inside a quoted payload (``python3 -c "open('/root/x','w')"``).
_ABS_PATH_RE = re.compile(r"(?<![\w./~-])/(?:[\w.@\-]+/)*[\w.@\-]+")
#: Benign device redirects — not filesystem targets.
_BENIGN_DEVICE_PATHS = frozenset(
    {
        "/dev/null",
        "/dev/stdout",
        "/dev/stderr",
        "/dev/stdin",
        "/dev/tty",
        "/dev/zero",
        "/dev/random",
        "/dev/urandom",
    }
)


def _extract_abs_paths_from_text(command_str: str) -> list[str]:
    """Absolute paths anywhere in *command_str*, quoted payloads included.

    ``_extract_paths_from_command`` works on shlex tokens, so an inline
    payload comes back as one opaque token that does not start with ``/`` and
    is dropped.  ``scope: workspace`` / ``safe_paths`` then see *no* paths and
    happily demote.  Measured on dev 2026-10-19 with the batch-5B rules
    active: ``python3 -c "open('/root/x','wb')"`` — and the same for another
    agent's directory or a foreign mount path — rated **L2**, i.e. auto-
    allowed in admin smart mode.  Scope has to see the payload to mean
    anything.
    """
    scrubbed = _URL_RE.sub(" ", command_str)
    out: list[str] = []
    for match in _ABS_PATH_RE.finditer(scrubbed):
        path = match.group()
        if path in _BENIGN_DEVICE_PATHS:
            continue
        out.append(path)
    return out


def _extract_paths_from_command(command_str: str) -> list[str]:
    """Extract file/directory paths from a command string.

    Returns paths that look like absolute or relative file references.
    """
    import shlex
    try:
        tokens = shlex.split(command_str, posix=True)
    except ValueError:
        tokens = command_str.split()

    paths = []
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        # Skip flags
        if tok.startswith("-"):
            # flags that take a value argument
            if tok in ("-X", "-d", "-F", "-T", "-o", "-O", "-e", "-A", "-H", "--output",
                        "--data", "--data-raw", "--data-binary", "--data-urlencode",
                        "--form", "--upload-file", "--post-data", "--post-file", "--body-file"):
                skip_next = True
            continue
        # Skip env assignments
        if "=" in tok and not tok.startswith("-") and tok[0].isalpha():
            continue
        # Skip URLs (http://, https://, ftp://)
        if "://" in tok:
            continue
        # Skip command names (single word, no slashes or dots)
        if "/" not in tok and "." not in tok and not tok.startswith("."):
            continue
        paths.append(tok)

    # Device redirects are not filesystem targets (``> /dev/null``).
    paths = [p for p in paths if p not in _BENIGN_DEVICE_PATHS]

    # Absolute paths hidden inside quoted payloads count as filesystem
    # targets too — shlex hands a `-c "..."` payload back as one opaque
    # token, so the token loop above cannot see them.
    for p in _extract_abs_paths_from_text(command_str):
        if p not in paths:
            paths.append(p)
    return paths


def _scrub_benign_device_paths(command_str: str) -> str:
    """Neutralise ``> /dev/null``-style redirects before pattern matching.

    The inline hardening list excludes ``/(…|dev|…)``; a bare redirect to a
    null device is not a filesystem target, so it must not cancel a workspace
    demotion.  Real device paths (``/dev/sda``) are untouched.
    """
    out = command_str
    for dev in sorted(_BENIGN_DEVICE_PATHS, key=len, reverse=True):
        out = out.replace(dev, "__benign_device__")
    return out


def _match_rule(
    command_str: str,
    paths: list[str],
    rule: CommandRule,
    workspace_dir: str | None,
) -> bool:
    """Check if a single CommandRule matches the command.

    Conditions are AND logic:
      1. scope=workspace → all absolute paths must be within workspace
      2. safe_paths → all absolute paths must match at least one prefix
      3. patterns → command must match at least one regex (OR)
      4. exclude_patterns → command must NOT match any regex (OR)
    """
    # 1. scope: workspace
    if rule.scope == "workspace":
        if not workspace_dir:
            return False
        for p in paths:
            if p.startswith("/") and not p.startswith(workspace_dir):
                return False
        # If no paths found, still match (relative commands are in-workspace)

    # 2. safe_paths — must have at least one absolute path that matches
    if rule.safe_paths:
        abs_paths = [p for p in paths if p.startswith("/")]
        if not abs_paths:
            return False  # No absolute paths → can't verify safety → don't match
        for p in abs_paths:
            if not any(p.startswith(sp) for sp in rule.safe_paths):
                return False

    # 3. patterns (OR: at least one must match)
    probe = _scrub_benign_device_paths(command_str)
    if rule.patterns:
        pat_matched = False
        for pat in rule.patterns:
            try:
                if re.search(pat, probe, re.IGNORECASE):
                    pat_matched = True
                    break
            except re.error:
                continue
        if not pat_matched:
            return False

    # 4. exclude_patterns (OR: none must match)
    if rule.exclude_patterns:
        for ep in rule.exclude_patterns:
            try:
                if re.search(ep, probe, re.IGNORECASE):
                    return False
            except re.error:
                continue

    return True


def _apply_command_rules(
    command_str: str,
    cmd_name: str | None,
    current_level: str,
    current_action: str,
    command_rules: list[CommandRule],
    workspace_dir: str | None = None,
) -> tuple[str, str, str]:
    """Apply command rules (exceptions or demotion_rules) with first-match-wins semantics.

    Returns (new_level, new_action, reason).
    """
    if not command_rules:
        return current_level, current_action, ""

    paths = _extract_paths_from_command(command_str)

    for rule in command_rules:
        if _match_rule(command_str, paths, rule, workspace_dir):
            return rule.level, rule.action, f"rule:{rule.id} — {rule.desc}"

    return current_level, current_action, ""


def _apply_demotion_rules(
    command_str: str,
    cmd_name: str | None,
    current_level: str,
    current_action: str,
    demotion_rules: dict[str, Any],
) -> tuple[str, str, str]:
    """Apply demotion rules to potentially lower the risk level.

    Returns (new_level, new_action, reason).
    """
    if not demotion_rules:
        return current_level, current_action, ""

    paths = _extract_paths_from_command(command_str)

    # Level priority: L0 < L1 < L2 < L3 < L4
    _LEVEL_ORDER = {"L0": 0, "L1": 1, "L2": 2, "L3": 3, "L4": 4}

    best_match: tuple[str, str, str] | None = None
    best_level_val = _LEVEL_ORDER.get(current_level, 99)

    for rule_name, rule in demotion_rules.items():
        matched = False

        # ── Check safe_paths condition ──
        if rule.safe_paths and paths:
            # All paths must fall under at least one safe prefix.
            # Relative paths (not starting with '/') are considered in-workspace.
            all_safe = True
            for p in paths:
                if not p.startswith("/"):
                    continue  # relative → in-workspace → safe
                if not any(p.startswith(prefix) for prefix in rule.safe_paths):
                    all_safe = False
                    break
            if all_safe:
                matched = True

        else:
            # ── patterns + exclude_patterns are AND logic ──
            # Step 1: if patterns defined, command MUST match at least one
            if rule.patterns:
                pat_matched = False
                for p in rule.patterns:
                    try:
                        if re.search(p, command_str, re.IGNORECASE):
                            pat_matched = True
                            break
                    except re.error:
                        continue
                if not pat_matched:
                    # patterns defined but none matched → skip this rule
                    pass
                else:
                    # Step 2: if exclude_patterns also defined, command must NOT match any
                    if rule.exclude_patterns:
                        excluded = False
                        for ep in rule.exclude_patterns:
                            try:
                                if re.search(ep, command_str, re.IGNORECASE):
                                    excluded = True
                                    break
                            except re.error:
                                continue
                        if not excluded:
                            matched = True
                    else:
                        matched = True

            elif rule.exclude_patterns:
                # Only exclude_patterns (no patterns) → demote unless excluded
                excluded = False
                for ep in rule.exclude_patterns:
                    try:
                        if re.search(ep, command_str, re.IGNORECASE):
                            excluded = True
                            break
                    except re.error:
                        continue
                if not excluded:
                    matched = True

            elif not rule.safe_paths and not rule.patterns and not rule.exclude_patterns:
                # No conditions → unconditional demotion
                matched = True

        if matched:
            rule_level_val = _LEVEL_ORDER.get(rule.level, 99)
            if rule_level_val < best_level_val:
                best_level_val = rule_level_val
                best_match = (rule.level, rule.action, f"demotion:{rule_name} — {rule.desc}")

    if best_match:
        return best_match
    return current_level, current_action, ""


# ---------------------------------------------------------------------------
# Result dict
# ---------------------------------------------------------------------------

def _make_result(
    *,
    action: str,
    level: str | None = None,
    command: str | None = None,
    matched_rules: list[dict[str, Any]] | None = None,
    evasion_flags: list[str] | None = None,
    reason: str = "",
    duration_ms: float = 0,
) -> dict[str, Any]:
    return {
        "action": action,  # "allow" / "block" / "audit"
        "level": level,    # L0/L1/L2/L3/L4 or None
        "command": command,
        "matched_rules": matched_rules or [],
        "evasion_flags": evasion_flags or [],
        "reason": reason,
        "duration_ms": round(duration_ms, 2),
    }


# ===================================================================
# Unified Tool Guard Engine
# ===================================================================


class UnifiedToolGuardEngine:
    """Three-layer tool-call security engine.

    Layers executed in order:
      1. Access Control  — is the tool guarded / denied?
      2. Command Level   — L0→allow immediately, L1+→continue
      3. Pattern Rules   — regex matching (command-specific + cross-command)
      4. Evasion Check   — obfuscation / quote-state detection

    Configuration is loaded from ``system/tool_guard.yaml``.
    """

    def __init__(self, config: ToolGuardConfig | None = None) -> None:
        self._config = config or _load_config()
        self._context: dict[str, Any] = {}  # Runtime context (owner, etc.)
        self._compiled_rules: list[tuple[PatternRule, list[re.Pattern], list[re.Pattern]]] = []
        self._compile_rules()
        self._load_evasion_guardian()
        self._load_path_guardian()
        logger.info(
            "UnifiedToolGuardEngine loaded: %d commands, %d global_rules, %d evasion checks, path layer=%s",
            len(self._config.commands),
            len(self._config.global_rules),
            len(self._config.evasion_checks),
            "on" if getattr(self, "_path_guardian", None) else "off",
        )

    # ------------------------------------------------------------------
    # Config management
    # ------------------------------------------------------------------

    @property
    def config(self) -> ToolGuardConfig:
        return self._config

    @property
    def enabled(self) -> bool:
        """Master switch — ``access_control.enabled`` of the single source."""
        return bool(self._config.access_control.enabled)

    def reload(self) -> None:
        """Reload config from YAML and recompile rules."""
        self._config = _load_config()
        self._compile_rules()
        self._load_evasion_guardian()
        self._load_path_guardian()
        logger.info("UnifiedToolGuardEngine reloaded")

    def _compile_rules(self) -> None:
        """Pre-compile all regex patterns for fast matching."""
        self._compiled_rules = []
        for rule in self._config.global_rules:
            compiled_includes = []
            compiled_excludes = []
            for p in rule.patterns:
                try:
                    compiled_includes.append(re.compile(p, re.IGNORECASE))
                except re.error as exc:
                    logger.warning("Bad pattern in rule %s: %s — %s", rule.id, p, exc)
            for p in rule.exclude_patterns:
                try:
                    compiled_excludes.append(re.compile(p, re.IGNORECASE))
                except re.error as exc:
                    logger.warning("Bad exclude pattern in rule %s: %s — %s", rule.id, p, exc)
            self._compiled_rules.append((rule, compiled_includes, compiled_excludes))

    def _load_evasion_guardian(self) -> None:
        """Load the shell evasion guardian if available."""
        self._evasion_guardian = None
        try:
            from .guardians.shell_evasion_guardian import ShellEvasionGuardian
            self._evasion_guardian = ShellEvasionGuardian()
        except Exception as exc:
            logger.warning("Failed to load ShellEvasionGuardian: %s", exc)

    def _load_path_guardian(self) -> None:
        """Load the file-path guardian (``security.file_guard`` backed).

        Disabled by ``path_guard.enabled: false``.  Failures degrade to
        ``None`` (path layer skipped) — never to a crash.
        """
        self._path_guardian = None
        cfg = getattr(self._config, "path_guard", None)
        if cfg is not None and not cfg.enabled:
            logger.info("UnifiedToolGuardEngine: path layer disabled by config")
            return
        try:
            from .guardians.file_guardian import FilePathToolGuardian
            self._path_guardian = FilePathToolGuardian()
        except Exception as exc:
            logger.warning("Failed to load FilePathToolGuardian: %s", exc)

    def _path_findings(
        self,
        tool_name: str,
        params: dict[str, Any],
    ) -> list[GuardFinding]:
        """Run the file-path layer over a tool call."""
        guardian = getattr(self, "_path_guardian", None)
        if guardian is None:
            return []
        try:
            return guardian.guard(tool_name, params) or []
        except Exception as exc:
            logger.warning("Path guardian failed (tool=%s): %s", tool_name, exc)
            return []

    def _path_action(self, findings: list[GuardFinding]) -> str:
        """Strictest action implied by path findings."""
        return _max_action(*(_sev_min_action(f.severity) for f in findings))

    @staticmethod
    def _finding_to_dict(finding: GuardFinding, action: str) -> dict[str, Any]:
        """Normalise a :class:`GuardFinding` into the ``matched_rules`` shape."""
        return {
            "id": finding.rule_id or finding.id,
            "severity": str(getattr(finding.severity, "value", finding.severity)),
            "category": str(getattr(finding.category, "value", finding.category)),
            "description": finding.description,
            "action": action,
            "matched_text": (finding.matched_value or "")[:200],
        }



    # ------------------------------------------------------------------
    # Layer 1: Access Control
    # ------------------------------------------------------------------

    def is_denied(self, tool_name: str) -> bool:
        ac = self._config.access_control
        return tool_name in ac.denied_tools

    def is_guarded(self, tool_name: str) -> bool:
        ac = self._config.access_control
        if not ac.guarded_tools:
            return True  # None/empty = guard all
        return tool_name in ac.guarded_tools

    # ------------------------------------------------------------------
    # Layer 2: Command Classification
    # ------------------------------------------------------------------

    def get_command_level(self, command_str: str) -> tuple[str | None, str | None]:
        """Return (level, cmd_name) for the command string."""
        cmd_name = _extract_command_name(command_str)
        if cmd_name is None:
            return None, None
        entry = self._config.commands.get(cmd_name)
        if entry:
            return entry.level, cmd_name
        return None, cmd_name

    # ------------------------------------------------------------------
    # Layer 3: Pattern Rules
    # ------------------------------------------------------------------

    def match_rules(
        self,
        command_str: str,
        cmd_name: str | None,
    ) -> list[tuple[PatternRule, re.Match]]:
        """Match rules against the command string.

        Returns only rules that actually match.

        .. note:: An earlier "L0 optimization" skipped rule matching for
           safe commands.  It was removed: global rules detect content
           patterns (``$IFS``, control chars, ``jq system()``, ``env``
           dumps, base64→shell …) that are independent of the leading
           command, so skipping L0 silently disabled 10+ rules.  Running
           30 rules per call costs microseconds.
        """
        # Also skip if command is disabled
        disabled = set(self._config.access_control.disabled_rules)

        matches = []
        for rule, compiled_in, compiled_ex in self._compiled_rules:
            if rule.id in disabled:
                continue

            # Global rules apply to all commands (no command-specific filter)

            # Try each include pattern
            for pat in compiled_in:
                m = pat.search(command_str)
                if m is None:
                    continue
                # Check exclude patterns
                excluded = False
                for ex_pat in compiled_ex:
                    if ex_pat.search(command_str):
                        excluded = True
                        break
                if not excluded:
                    matches.append((rule, m))
                    break  # one match per rule is enough

        return matches

    # ------------------------------------------------------------------
    # Layer 4: Evasion Detection
    # ------------------------------------------------------------------

    def check_evasion(self, command_str: str) -> list[GuardFinding]:
        """Run evasion detection if the guardian is loaded."""
        if self._evasion_guardian is None:
            return []
        try:
            return self._evasion_guardian.guard(
                "execute_shell_command",
                {"command": command_str},
            )
        except Exception as exc:
            logger.warning("Evasion guardian failed: %s", exc)
            return []

    # ------------------------------------------------------------------
    # Audit helper
    # ------------------------------------------------------------------

    def _audit_log_safely(
        self,
        action: str,
        cmd_name: str | None,
        command_str: str,
        level: str,
        reason: str,
        matched_rules: list[dict[str, Any]],
        evasion_flags: list[dict[str, Any]],
    ) -> None:
        """Write audit log for audit/confirm/block actions."""
        if action not in ("audit", "confirm", "block"):
            return
        try:
            from coapis.security.audit_logger import SecurityAuditLogger
            audit = SecurityAuditLogger.get_instance()
            if audit:
                audit.log_command_block(
                    user="system",
                    command=cmd_name or command_str,
                    level=level,
                    action=action,
                    reason=reason,
                    matched_rules=matched_rules,
                )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Core: process_command
    # ------------------------------------------------------------------

    def process_command(self, tool_name: str, params: dict[str, Any]) -> dict[str, Any]:
        """Public entry: full pipeline + cross-workspace escalation (P1-1a).

        2026-12-30 security audit: any call referencing an absolute path
        inside another user's workspace (under WORKSPACES_DIR) is escalated
        — non-admin owner -> block, admin -> confirm (approval flow decides).
        The original three-layer pipeline is preserved verbatim in
        ``_process_command_impl``; this wrapper only ever tightens.
        """
        result = self._process_command_impl(tool_name, params)
        try:
            violations = self._cross_workspace_violations(tool_name, params)
        except Exception:  # defensive: never wedge a tool call on the wrapper
            violations = []
        if violations:
            current = str(result.get("action", "allow"))
            new_action = _max_action(current, self._cross_workspace_action())
            if new_action != current:
                result["action"] = new_action
                if new_action == "block":
                    result["level"] = "L4"
                elif (
                    new_action == "confirm"
                    and str(result.get("level") or "") in ("", "L0", "L1", "L2")
                ):
                    result["level"] = "L3"
                rules = result.setdefault("matched_rules", [])
                if not any(
                    isinstance(r, dict) and str(r.get("id")) == "XWORKSPACE_CROSS_USER"
                    for r in rules
                ):
                    rules.append({
                        "id": "XWORKSPACE_CROSS_USER",
                        "severity": "HIGH",
                        "description": "path references another user's workspace",
                        "matched_text": "; ".join(violations[:3])[:200],
                    })
                reason = str(result.get("reason") or "")
                xw_reason = "cross_workspace: " + ", ".join(violations[:3])[:160]
                result["reason"] = f"{reason}; {xw_reason}" if reason else xw_reason
                try:
                    self._audit_log_safely(
                        new_action,
                        None,
                        f"{tool_name} xw: {'; '.join(violations[:3])[:200]}",
                        str(result.get("level") or "L3"),
                        "cross_workspace",
                        [],
                        [],
                    )
                except Exception:
                    pass
        # 2026-12-30 audit P0-2 / P1: protected system paths (second net).
        try:
            sysviol = self._system_dir_violations(tool_name, params)
        except Exception:  # defensive: never wedge a tool call on the wrapper
            sysviol = []
        if sysviol:
            current = str(result.get("action", "allow"))
            new_action = _max_action(current, self._cross_workspace_action())
            if new_action != current:
                result["action"] = new_action
                if new_action == "block":
                    result["level"] = "L4"
                elif (
                    new_action == "confirm"
                    and str(result.get("level") or "") in ("", "L0", "L1", "L2")
                ):
                    result["level"] = "L3"
            # Attribute the finding even when the pipeline already sits at
            # or above the target action (e.g. the sensitive-path layer
            # confirmed first) — provenance must not depend on who fires.
            rules = result.setdefault("matched_rules", [])
            if not any(
                isinstance(r, dict) and str(r.get("id")) == "SYSDIR_PROTECTED"
                for r in rules
            ):
                rules.append({
                    "id": "SYSDIR_PROTECTED",
                    "severity": "HIGH",
                    "description": "path touches a protected system location",
                    "matched_text": "; ".join(sysviol[:3])[:200],
                })
            reason = str(result.get("reason") or "")
            sd_reason = "system_dir: " + ", ".join(sysviol[:3])[:160]
            result["reason"] = f"{reason}; {sd_reason}" if reason else sd_reason
            try:
                self._audit_log_safely(
                    new_action,
                    None,
                    f"{tool_name} sysdir: {'; '.join(sysviol[:3])[:200]}",
                    str(result.get("level") or "L3"),
                    "system_dir",
                    [],
                    [],
                )
            except Exception:
                pass
        return result

    def _cross_workspace_violations(self, tool_name: str, params: dict[str, Any]) -> list[str]:
        """Absolute paths under WORKSPACES_DIR belonging to another user.

        Scans the shell command string (shlex path extraction) plus every
        top-level string parameter starting with ``/``.  Nested structures
        (e.g. MCP argument bags) are intentionally not scanned here — the
        file-path guardian layer still covers its known tool schemas.
        Fail-open: missing owner or any resolver error yields ``[]``.
        """
        owner = ""
        try:
            owner = str((getattr(self, "_context", None) or {}).get("owner") or "")
        except Exception:
            owner = ""
        if not owner:
            return []
        try:
            import os as _os

            from coapis.constant import WORKSPACES_DIR
            from coapis.config.config import derive_workspace_dir

            ws_root = _os.path.realpath(str(WORKSPACES_DIR))
            own_root = _os.path.realpath(str(derive_workspace_dir(f"user:{owner}")))

            candidates: list[str] = []
            cmd = params.get("command")
            if isinstance(cmd, str) and cmd.strip():
                try:
                    # 2026-12-30 audit P1-2: expand $VAR/${VAR} *before*
                    # shlex extraction — ``$HOME/../../workspaces/bob/x``
                    # used to hide from the absolute-path collector.
                    candidates.extend(
                        _extract_paths_from_command(_os.path.expandvars(cmd)),
                    )
                except Exception:
                    pass
            # 2026-12-30 audit P1: scan executable code payloads for
            # embedded absolute paths — code_exec's ``code`` argument never
            # passes through path_denied (the tool only checks file_path).
            # Free text in documents/content is deliberately NOT scanned.
            if tool_name in ("code_exec", "code_runner"):
                code_val = params.get("code")
                if isinstance(code_val, str) and code_val:
                    for _m in re.finditer(
                        r"(?<![\w.~/-])(/[A-Za-z0-9_][A-Za-z0-9_./@+-]*)",
                        code_val,
                    ):
                        candidates.append(_m.group(1))
            for val in params.values():
                if isinstance(val, str) and val.startswith("/"):
                    candidates.append(val)

            violations: list[str] = []
            seen: set[str] = set()
            for cand in candidates:
                if not cand.startswith("/"):
                    continue
                try:
                    rp = _os.path.realpath(_os.path.expanduser(cand))
                except OSError:
                    continue
                under_root = rp == ws_root or rp.startswith(ws_root + _os.sep)
                in_own = rp == own_root or rp.startswith(own_root + _os.sep)
                if under_root and not in_own and rp not in seen:
                    seen.add(rp)
                    violations.append(cand)
            return violations
        except Exception as exc:
            logger.debug("cross-workspace check skipped: %s", exc)
            return []

    # ── 2026-12-30 security audit P0-2 / P1: protected system paths ──────

    # Tools whose named parameters denote a *write* destination.
    _WRITE_PATH_PARAMS = {
        "write_file": ("file_path",),
        "edit_file": ("file_path",),
        "append_file": ("file_path",),
        "code_exec": ("file_path",),
    }
    # Roots where a *write* by a non-admin agent is a persistent backdoor
    # (host repo mounts, interpreter, auth material).  Reads of most of
    # these stay legal; the sensitive-name guardian covers credential
    # files such as /etc/shadow.
    _SYSTEM_WRITE_ROOTS = (
        "/app", "/etc", "/usr", "/root", "/bin", "/sbin", "/lib", "/lib64",
        "/opt", "/boot",
    )

    def _system_dir_violations(
        self, tool_name: str, params: dict[str, Any],
    ) -> list[str]:
        """References to SYSTEM_DIR and writes to system roots.

        Two families. Ownerless context is NOT exempt (2026-12-31 user
        ruling) -- a violation here is hard-blocked, not confirmed:

        * any reference to SYSTEM_DIR (JWT master key ``auth.json``, token
          revocation list, server config) — a user's agent must not reach
          the platform's crown jewels through a blind approval;
        * *writes* whose destination is under a system root — ``>>
          /app/coapis/...`` used to sit behind a single blind confirm,
          and the mount is the host repo (persistent code backdoor).
        """
        try:
            import os as _os

            from coapis.constant import SYSTEM_DIR

            sys_root = _os.path.realpath(str(SYSTEM_DIR))
            violations: list[str] = []
            seen: set[str] = set()

            candidates: list[str] = []
            cmd = params.get("command")
            if isinstance(cmd, str) and cmd.strip():
                try:
                    candidates.extend(
                        _extract_paths_from_command(_os.path.expandvars(cmd)),
                    )
                except Exception:
                    pass
            if tool_name in ("code_exec", "code_runner"):
                code_val = params.get("code")
                if isinstance(code_val, str) and code_val:
                    for _m in re.finditer(
                        r"(?<![\w.~/-])(/[A-Za-z0-9_][A-Za-z0-9_./@+-]*)",
                        code_val,
                    ):
                        candidates.append(_m.group(1))
            for val in params.values():
                if isinstance(val, str) and val.startswith("/"):
                    candidates.append(val)

            def _under(rp: str, roots) -> bool:
                return any(
                    rp == root or rp.startswith(root + _os.sep) for root in roots
                )

            # Family 1: any reference under SYSTEM_DIR (read or write).
            for cand in candidates:
                if not cand.startswith("/"):
                    continue
                try:
                    rp = _os.path.realpath(_os.path.expanduser(cand))
                except OSError:
                    continue
                if _under(rp, (sys_root,)) and rp not in seen:
                    seen.add(rp)
                    violations.append(cand)

            # Family 2: write destinations under protected system roots.
            write_roots = tuple(
                _os.path.realpath(r) for r in self._SYSTEM_WRITE_ROOTS
            )
            for wt in self._shell_write_targets(
                cmd if isinstance(cmd, str) else "",
            ):
                try:
                    rp = _os.path.realpath(_os.path.expanduser(wt))
                except OSError:
                    continue
                if _under(rp, write_roots) and rp not in seen:
                    seen.add(rp)
                    violations.append(f"write:{wt}")
            for pname in self._WRITE_PATH_PARAMS.get(tool_name, ()):
                val = params.get(pname)
                if isinstance(val, str) and val.startswith("/"):
                    try:
                        rp = _os.path.realpath(_os.path.expanduser(val))
                    except OSError:
                        continue
                    if _under(rp, write_roots) and rp not in seen:
                        seen.add(rp)
                        violations.append(f"write:{val}")
            return violations
        except Exception as exc:
            logger.debug("system-dir check skipped: %s", exc)
            return []

    def _shell_write_targets(self, cmd: str) -> list[str]:
        """Destination paths of shell writes: redirections, cp/mv/tee/dd.

        Heuristic by design — the engine layer is a safety net, not a
        parser; the file-tool layer keeps its own per-schema checks.
        Fail-open on anything unparseable.
        """
        if not cmd:
            return []
        try:
            import os as _os

            expanded = _os.path.expandvars(cmd)
            targets: list[str] = []
            # redirections: > >> (quoted or bare), skip fds like 2>&1
            for m in re.finditer(r">{1,2}\s*(\"[^\"]*\"|'[^']*'|\S+)", expanded):
                t = m.group(1).strip("\"'")
                if t.startswith("/"):
                    targets.append(t)
            # cp/mv/install/rsync: last absolute token = destination
            for m in re.finditer(r"\b(?:cp|mv|install|rsync)\b([^|;&]*)", expanded):
                abs_toks = [
                    t.strip("\"'") for t in m.group(1).split() if t.startswith("/")
                ]
                if abs_toks:
                    targets.append(abs_toks[-1])
            # tee: every absolute argument
            for m in re.finditer(r"\btee\b([^|;&]*)", expanded):
                for t in m.group(1).split():
                    if t.startswith("/"):
                        targets.append(t.strip("\"'"))
            # dd of=
            for m in re.finditer(r"\bof=(/[^\s]+)", expanded):
                targets.append(m.group(1))
            return targets
        except Exception:
            return []

    def _cross_workspace_action(self) -> str:
        """``confirm`` for admin/superadmin, ``block`` for everyone else.

        Ownerless context (global/scene agents, internal calls) ->
        block: the approval pump routes an approval to an owner, and
        with no owner there is nobody to approve, so confirm is a dead
        end. Fail closed. (2026-12-31 user ruling: ownerless must not pass.)
        """
        _own = ""
        try:
            _own = str((getattr(self, "_context", None) or {}).get("owner") or "")
        except Exception:
            _own = ""
        if not _own:
            return "block"

        role = ""
        try:
            role = str((getattr(self, "_context", None) or {}).get("role") or "")
        except Exception:
            role = ""
        if not role:
            try:
                from coapis.config.context import get_current_user_role

                role = str(get_current_user_role() or "")
            except Exception:
                role = ""
        return "confirm" if role in ("admin", "superadmin") else "block"

    def _process_command_impl(
        self,
        tool_name: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Run the full three-layer pipeline on a tool call.

        Parameters
        ----------
        tool_name:
            Name of the tool (e.g. ``execute_shell_command``).
        params:
            Tool call parameters.

        Returns
        -------
        dict with keys: action, level, command, matched_rules,
        evasion_flags, reason, duration_ms.
        """
        t0 = time.monotonic()

        # ── Path layer: file-target protection for EVERY tool call ──
        # (secret dirs, .env, SSH keys, /etc/shadow, sudoers … from
        #  security.file_guard).  Shell commands get path extraction,
        #  file tools get their path params, others get a path-token scan.
        path_findings = self._path_findings(tool_name, params)
        path_action = self._path_action(path_findings)

        # Extract command string from params
        command_str = params.get("command", "")
        if not command_str:
            # Non-shell tool — access control + path layer apply.
            if self.is_denied(tool_name):
                return _make_result(
                    action="block",
                    reason=f"Tool '{tool_name}' is denied",
                    duration_ms=(time.monotonic() - t0) * 1000,
                )
            if path_action != "allow":
                matched = [
                    self._finding_to_dict(f, path_action) for f in path_findings
                ]
                # Derive risk level from the strictest finding severity so the
                # approval gate (level in L3/L4 + rules) fires.  Previously
                # level stayed None -> sensitive-file reads via file tools
                # (read_file /etc/shadow, .env, ssh keys) shadow-passed while
                # the shell path enforced L4.  (2026-12-30 re-audit, hole 1.)
                level = _sev_to_level(_max_severity(path_findings))
                self._audit_log_safely(
                    path_action, None, f"{tool_name} {params.get('file_path', '')}",
                    level, "path_layer", matched, [],
                )
                return _make_result(
                    action=path_action,
                    level=level,
                    matched_rules=matched,
                    reason="path_layer: sensitive file target",
                    duration_ms=(time.monotonic() - t0) * 1000,
                )
            return _make_result(action="allow", duration_ms=(time.monotonic() - t0) * 1000)

        content = evaluate_shell_content(command_str)
        content_action = content.action

        def _apply_content(result: dict[str, Any]) -> dict[str, Any]:
            if content_action == "allow" or result.get("action") == "allow":
                return result
            rules = result.setdefault("matched_rules", [])
            existing_ids = {item.get("id") for item in rules}
            for finding in content.findings:
                if finding.get("id") not in existing_ids:
                    rules.append(finding)
            reason = result.get("reason") or ""
            if content.reason and content.reason not in reason:
                parts = [part for part in (reason, content.reason) if part]
                result["reason"] = "; ".join(dict.fromkeys(parts))
            if result.get("action") == "confirm" and result.get("level") == "L0":
                result["level"] = "L2"
            return result

        # ── Layer 1: Access Control ──
        if self.is_denied(tool_name):
            return _make_result(
                action="block",
                command=command_str,
                reason=f"Tool '{tool_name}' is denied",
                duration_ms=(time.monotonic() - t0) * 1000,
            )

        # Guarded scope: tools outside ``access_control.guarded_tools`` get the
        # path layer only (parity with the legacy ``only_always_run`` path).
        if not self.is_guarded(tool_name):
            if path_action != "allow":
                matched = [self._finding_to_dict(f, path_action) for f in path_findings]
                self._audit_log_safely(
                    path_action, None, command_str, "L0", "path_layer", matched, [],
                )
                return _apply_content(_make_result(
                    action=path_action,
                    command=command_str,
                    matched_rules=matched,
                    reason="path_layer: sensitive file target",
                    duration_ms=(time.monotonic() - t0) * 1000,
                ))
            return _make_result(
                action="allow",
                command=command_str,
                reason="tool not in guarded_tools",
                duration_ms=(time.monotonic() - t0) * 1000,
            )

        # ── Layer 2: Command Classification ──
        level, cmd_name = self.get_command_level(command_str)
        demotion_reason = ""
        # effective_action: the action that will actually be used (may be overridden by sub-command/demotion)
        effective_action: str | None = None

        # ── Layer 2.5: Sub-command Lookup + Rules/Demotion ──
        # Command rules (new) take PRIORITY over demotion (deprecated).
        # Both take PRIORITY over sub-command lookup because they
        # match on specific parameters (e.g. `git branch -D` vs `git branch`).
        if cmd_name and cmd_name in self._config.commands:
            entry = self._config.commands[cmd_name]

            # ── Build workspace_dir once for scope:workspace rules ──
            ws_dir = None
            owner = self._context.get("owner") if hasattr(self, "_context") else None
            if owner:
                from coapis.config.config import derive_workspace_dir
                ws_dir = str(derive_workspace_dir(f"user:{owner}"))

            # ── Merge all rule sources into one list (priority: exceptions > demotion_rules > deprecated) ──
            # New fields take precedence; fall back to deprecated 'rules' for backward compat.
            all_exceptions = entry.exceptions if entry.exceptions else []
            all_demotion = entry.demotion_rules if entry.demotion_rules else []
            if not all_exceptions and not all_demotion and entry.rules:
                # Backward compat: old 'rules' field treated as exceptions (strict-first)
                all_exceptions = entry.rules

            # Step 1: Try demotion_rules first (↓ more lenient)
            if all_demotion:
                logger.info(
                    "[ToolGuard] Checking demotion_rules for %s: %d rules, workspace_dir=%s",
                    cmd_name, len(all_demotion), ws_dir,
                )
                new_level, new_action, reason = _apply_command_rules(
                    command_str, cmd_name, level or "L0", entry.action,
                    all_demotion, workspace_dir=ws_dir,
                )
                if reason:
                    logger.info(
                        "[ToolGuard] Demotion matched: %s → %s/%s",
                        cmd_name, new_level, new_action,
                    )
                    level = new_level
                    effective_action = new_action
                    demotion_reason = reason

            # Step 2: Try exceptions (↑ stricter) — overrides demotion
            if all_exceptions:
                new_level, new_action, reason = _apply_command_rules(
                    command_str, cmd_name, level or "L0", entry.action,
                    all_exceptions, workspace_dir=ws_dir,
                )
                if reason:
                    level = new_level
                    effective_action = new_action
                    demotion_reason = reason

            # Step 3: Sub-command override (only if no exceptions/demotion matched)
            if not demotion_reason:
                sub_cmd = _extract_sub_command(command_str, cmd_name)
                if sub_cmd and sub_cmd in entry.sub_commands:
                    sc = entry.sub_commands[sub_cmd]
                    level = sc.level
                    effective_action = sc.action if sc.action else entry.action
                    demotion_reason = f"sub_command:{sub_cmd}"

        # ── Layer 2.6: Sub-command / demotion fast-path ──
        # If Layer 2.5 produced a result, still run global_rules (Layer 3)
        # before returning — dangerous patterns like curl|bash must not be
        # skipped by demotion.
        if demotion_reason:
            # Always check global_rules first — dangerous patterns like
            # curl|bash must not be skipped by demotion, even L0.
            # Non-L0 demotion: check global rules first
            rule_matches = self.match_rules(command_str, cmd_name)
            if rule_matches:
                # Global rule matched → override demotion
                matched_rules = []
                findings = []
                for rule, match in rule_matches:
                    r_action = _effective_rule_action(rule)
                    matched_rules.append({"rule_id": rule.id, "match": match.group(),
                                          "id": rule.id, "severity": rule.severity,
                                          "category": rule.category,
                                          "description": rule.description,
                                          "action": r_action,
                                          "matched_text": match.group(0)[:200]})
                    findings.append(GuardFinding(
                        id=rule.id,
                        rule_id=rule.id,
                        category=_CATEGORY_MAP.get(rule.category, GuardThreatCategory.SENSITIVE_FILE_ACCESS),
                        severity=_SEVERITY_MAP.get(rule.severity.upper(), GuardSeverity.MEDIUM),
                        title=rule.description,
                        description=rule.description,
                        tool_name="execute_shell_command",
                        param_name="command",
                        matched_value=command_str[:200],
                        matched_pattern=match.group(),
                        remediation=rule.remediation,
                        guardian="global_rule",
                    ))
                final_action = _max_action(
                    *(_effective_rule_action(rule) for rule, _ in rule_matches),
                    path_action,
                    content_action,
                )
                if final_action == "allow":
                    final_action = "audit"
                self._audit_log_safely(
                    final_action, cmd_name, command_str, level or "L0",
                    "global_rule_override", matched_rules, findings,
                )
                return _apply_content(_make_result(
                    action=final_action,
                    level=level,
                    command=cmd_name or command_str,
                    reason="global_rule_override",
                    matched_rules=matched_rules,
                    duration_ms=(time.monotonic() - t0) * 1000,
                ))

            # Path layer must not be bypassed by demotion either.
            if path_action != "allow":
                matched = [self._finding_to_dict(f, path_action) for f in path_findings]
                self._audit_log_safely(
                    path_action, cmd_name, command_str, level or "L0",
                    "path_layer", matched, [],
                )
                return _apply_content(_make_result(
                    action=path_action,
                    level=level,
                    command=cmd_name or command_str,
                    matched_rules=matched,
                    reason="path_layer: sensitive file target",
                    duration_ms=(time.monotonic() - t0) * 1000,
                ))

            # No global rule matched → safe to return demoted result
            final_action = _max_action(
                effective_action or "allow",
                content_action,
            )
            if final_action in ("audit", "confirm"):
                self._audit_log_safely(
                    final_action, cmd_name, command_str, level or "L0",
                    demotion_reason, [], [],
                )
            return _apply_content(_make_result(
                action=final_action,
                level=level,
                command=cmd_name or command_str,
                reason=demotion_reason,
                duration_ms=(time.monotonic() - t0) * 1000,
            ))

        # ── Layer 3: Pattern Rules (only for non-demoted commands) ──
        rule_matches = self.match_rules(command_str, cmd_name)
        matched_rules = []
        for rule, match in rule_matches:
            matched_rules.append({
                "id": rule.id,
                "severity": rule.severity,
                "category": rule.category,
                "description": rule.description,
                "action": _effective_rule_action(rule),
                "matched_text": match.group(0)[:200],
            })

        # ── Layer 4: Evasion Detection ──
        evasion_findings = self.check_evasion(command_str)
        evasion_flags = []
        for ef in evasion_findings:
            evasion_flags.append({
                "id": ef.rule_id,
                "severity": ef.severity.value,
                "description": ef.description,
            })

        # ── Decision: strictest contributor wins ──
        # Severity floors keep parity with the legacy severity-driven
        # approval model: CRITICAL → block, HIGH → confirm (user approval).
        rule_action = _max_action(*[mr["action"] for mr in matched_rules])
        evasion_action = _max_action(
            *(_sev_min_action(ef.severity) for ef in evasion_findings),
        )
        cmd_entry = self._config.commands.get(cmd_name) if cmd_name else None
        default_action = (cmd_entry.action if cmd_entry else "allow") or "allow"

        final_action = _max_action(
            rule_action, evasion_action, path_action, default_action,
            content_action,
        )

        if final_action == "allow":
            return _make_result(
                action="allow",
                level=level,
                command=cmd_name or command_str,
                reason="No findings",
                duration_ms=(time.monotonic() - t0) * 1000,
            )

        reasons = []
        if rule_action == final_action and matched_rules:
            top = next(mr for mr in matched_rules if mr["action"] == final_action)
            reasons.append(f"Rule {top['id']}: {top['description']}")
        if evasion_action == final_action and evasion_flags:
            reasons.append("evasion pattern detected")
        if path_action == final_action and path_findings:
            reasons.append("path_layer: sensitive file target")
        if default_action == final_action:
            reasons.append(f"command-level default: {default_action}")

        reason = "; ".join(reasons) or "findings detected"
        self._audit_log_safely(
            final_action, cmd_name, command_str, level or "L0",
            reason, matched_rules, evasion_flags,
        )
        return _apply_content(_make_result(
            action=final_action,
            level=level,
            command=cmd_name or command_str,
            matched_rules=matched_rules,
            evasion_flags=evasion_flags,
            reason=reason,
            duration_ms=(time.monotonic() - t0) * 1000,
        ))

    # ------------------------------------------------------------------
    # Compatibility: old guard() interface
    # ------------------------------------------------------------------

    def guard(
        self,
        tool_name: str,
        params: dict[str, Any],
        *,
        only_always_run: bool = False,
    ) -> "ToolGuardCompatResult":
        """Compatibility wrapper that returns a ToolGuardResult-like object."""
        result_dict = self.process_command(tool_name, params)
        return self.result_from_check(tool_name, params, result_dict)

    def result_from_check(
        self,
        tool_name: str,
        params: dict[str, Any],
        result_dict: dict[str, Any],
    ) -> "ToolGuardCompatResult":
        """Build the compat result from an already-computed ``process_command`` result.

        The mixin runs the engine once per tool call and needs the findings
        view (severities) for its execution-level policy; re-running
        ``process_command`` here would evaluate the same command twice.
        """
        findings: list[GuardFinding] = []
        for mr in result_dict.get("matched_rules", []):
            findings.append(GuardFinding(
                id=f"rule-{mr['id']}-{int(time.time()*1000)}",
                rule_id=mr["id"],
                category=_CATEGORY_MAP.get(mr.get("category", ""), GuardThreatCategory.COMMAND_INJECTION),
                severity=_SEVERITY_MAP.get(mr.get("severity", "HIGH"), GuardSeverity.HIGH),
                title=mr["id"],
                description=mr.get("description", ""),
                tool_name=tool_name,
                param_name="command",
                matched_value=result_dict.get("command", ""),
                matched_pattern=mr.get("matched_text", ""),
            ))
        for ef in result_dict.get("evasion_flags", []):
            findings.append(GuardFinding(
                id=f"evasion-{ef['id']}-{int(time.time()*1000)}",
                rule_id=ef["id"],
                category=GuardThreatCategory.CODE_EXECUTION,
                severity=_SEVERITY_MAP.get(ef.get("severity", "HIGH"), GuardSeverity.HIGH),
                title=ef["id"],
                description=ef.get("description", ""),
                tool_name=tool_name,
                param_name="command",
                matched_value=result_dict.get("command", ""),
            ))

        # Path-layer findings (sensitive file targets) are reported as
        # matched_rules by process_command; surface them to callers too.
        for mr in result_dict.get("matched_rules", []):
            if mr.get("category") == "sensitive_file_access" and mr.get("id") in (
                "SENSITIVE_FILE_BLOCK", "SENSITIVE_FILE_OUT_OF_WORKSPACE",
            ):
                findings.append(GuardFinding(
                    id=f"path-{mr['id']}-{int(time.time()*1000)}",
                    rule_id=mr["id"],
                    category=GuardThreatCategory.SENSITIVE_FILE_ACCESS,
                    severity=_SEVERITY_MAP.get(mr.get("severity", "HIGH"), GuardSeverity.HIGH),
                    title=mr.get("description", ""),
                    description=mr.get("description", ""),
                    tool_name=tool_name,
                    param_name="file_path",
                    matched_value=mr.get("matched_text", ""),
                    guardian="file_path_tool_guardian",
                ))

        return ToolGuardCompatResult(
            tool_name=tool_name,
            params=params,
            findings=findings,
            action=result_dict["action"],
            level=result_dict.get("level"),
            duration_ms=result_dict.get("duration_ms", 0),
        )


class ToolGuardCompatResult:
    """Compatibility result that quacks like ToolGuardResult."""

    def __init__(
        self,
        tool_name: str,
        params: dict[str, Any],
        findings: list[GuardFinding],
        action: str,
        level: str | None,
        duration_ms: float,
    ) -> None:
        self.tool_name = tool_name
        self.params = params
        self.findings = findings
        self.action = action
        self.level = level
        self.guard_duration_seconds = duration_ms / 1000
        self.guardians_used = ["unified_engine"]
        self.guardians_failed: list[dict[str, str]] = []
        self.timestamp = None

    @property
    def is_safe(self) -> bool:
        return self.action == "allow"

    @property
    def max_severity(self) -> GuardSeverity:
        if not self.findings:
            return GuardSeverity.SAFE
        return _max_severity(self.findings)

    @property
    def findings_count(self) -> int:
        return len(self.findings)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "is_safe": self.is_safe,
            "action": self.action,
            "level": self.level,
            "max_severity": self.max_severity.value,
            "findings_count": self.findings_count,
            "guard_duration_seconds": self.guard_duration_seconds,
            "findings": [f.to_dict() for f in self.findings],
        }


# ---------------------------------------------------------------------------
# Singleton
# ---------------------------------------------------------------------------

_engine_instance: UnifiedToolGuardEngine | None = None


def get_unified_engine() -> UnifiedToolGuardEngine:
    """Return a lazily-initialised :class:`UnifiedToolGuardEngine` singleton."""
    global _engine_instance
    if _engine_instance is None:
        _engine_instance = UnifiedToolGuardEngine()
    return _engine_instance


def reset_engine() -> None:
    """Reset the singleton (useful for testing / reload)."""
    global _engine_instance
    _engine_instance = None
