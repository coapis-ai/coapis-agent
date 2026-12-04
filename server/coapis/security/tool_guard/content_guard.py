"""Content-level side-effect detection for shell commands.

``tool_guard.yaml`` classifies a command by its first executable.  That is a
useful coarse filter, but it is not a semantic guarantee: ``sed`` can rewrite
files with ``-i``, ``find`` can delete files with ``-delete``, and a nominally
read-only pipeline can redirect output to a file or chain a mutating command.

This module adds a conservative second look at the full command text.  It is
intentionally narrow: it only raises approval requirements when a concrete
write/mutating side effect is visible.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Iterable


_MUTATING_COMMANDS = frozenset(
    {
        "apt",
        "apt-get",
        "aptitude",
        "chattr",
        "chmod",
        "chown",
        "cp",
        "dd",
        "dnf",
        "docker",
        "groupadd",
        "groupdel",
        "groupmod",
        "install",
        "kubectl",
        "ln",
        "mkdir",
        "mv",
        "mvn",
        "npm",
        "patch",
        "pip",
        "pip3",
        "podman",
        "rm",
        "rmdir",
        "rsync",
        "service",
        "setfacl",
        "systemctl",
        "tee",
        "touch",
        "truncate",
        "useradd",
        "userdel",
        "usermod",
        "yum",
        "zypper",
    }
)

_FIND_WRITE_ARGS = frozenset(
    {
        "-delete",
        "-exec",
        "-execdir",
        "-ok",
        "-okdir",
    }
)

_HARMLESS_TARGETS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr"})
_SEGMENT_RE = re.compile(r"&&|\|\||;|\||\n")
_REDIRECTION_RE = re.compile(r"\s\d*>{1,2}\s*(?![&\s])([^\s;&|]+)")
_SED_INPLACE_RE = re.compile(r"^(?:-i\b|-i[^\s]+|-[A-Za-z]*i[A-Za-z]*$)")
_AWK_WRITE_RE = re.compile(
    r"(?:print|printf)[^|;]*\s*>\s*(?!=)|\|\s*[\"']|system\s*\(",
    re.IGNORECASE,
)
_PY_INLINE_WRITE_RE = re.compile(
    r"""
    \b(?:
        open\s*\([^)]*,\s*[\"'][wax]
        |Path\([^)]*\)\s*\.\s*(?:write_text|write_bytes|touch|mkdir)\b
        |os\.(?:remove|unlink|rename|makedirs|mkdir|chmod|chown|truncate)\b
        |shutil\.(?:copy|copyfile|copytree|move|rmtree)\b
        |subprocess\.(?:run|call|check_call|check_output|Popen)\b
        |sys\.stdin\.(?:write|writelines)\b
        |\bwrite_text\s*\(|\bwrite_bytes\s*\(
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)


@dataclass(slots=True)
class ContentWriteDecision:
    """Result of inspecting the full command text."""

    action: str = "allow"
    reason: str = ""
    findings: list[dict] = field(default_factory=list)


def _mask_quoted(text: str) -> str:
    """Replace quoted payload with inert ``x`` characters.

    The replacement preserves command shape, so shell operators outside quotes
    remain visible while operators inside quoted arguments do not create false
    positives.
    """
    out: list[str] = []
    quote = ""
    for char in text:
        if quote:
            if char == quote:
                quote = ""
                out.append(char)
            else:
                out.append("x")
        elif char in ("'", '"'):
            quote = char
            out.append(char)
        else:
            out.append(char)
    return "".join(out)


def _basename(token: str) -> str:
    return os.path.basename(token)


def _split_shell_segments(
    command: str, masked: str
) -> list[tuple[str, str]]:
    """Return ``(original_segment, masked_segment)`` pairs."""
    pairs: list[tuple[str, str]] = []
    last = 0
    for match in _SEGMENT_RE.finditer(masked):
        pairs.append((command[last : match.start()], masked[last : match.start()]))
        last = match.end()
    pairs.append((command[last:], masked[last:]))
    return pairs


def _sed_in_place(tokens: list[str]) -> bool:
    for token in tokens[1:]:
        if token == "--":
            break
        if token.startswith("--"):
            continue
        if _SED_INPLACE_RE.match(token):
            return True
    return False


def _awk_writes(segment: str) -> bool:
    return bool(_AWK_WRITE_RE.search(segment))


def _python_inline_writes(segment: str) -> bool:
    tokens = segment.split(None, 1)
    if not tokens:
        return False
    first = _basename(tokens[0])
    if first not in {"python", "python3"}:
        return False
    # ``-c PROGRAM`` is the only case where the guard can inspect the actual
    # program without reading an arbitrary script file.
    match = re.search(
        r"(?:^|\s)-c(?:\s+|\s*[\"'])(?P<code>[\"'].*?[\"']|[^\n]+)",
        segment,
        re.IGNORECASE,
    )
    if not match:
        return False
    code = match.group("code")
    return bool(_PY_INLINE_WRITE_RE.search(code))


def _find_writes(tokens: list[str]) -> bool:
    return any(token in _FIND_WRITE_ARGS for token in tokens[1:])


def _xargs_writes(tokens: list[str]) -> bool:
    return any(_basename(token) in _MUTATING_COMMANDS for token in tokens[1:])


def _mutating_segment(
    original: str,
    masked: str,
) -> tuple[str, list[str]]:
    tokens = masked.split()
    if not tokens:
        return "", []

    first = _basename(tokens[0])
    if first in _MUTATING_COMMANDS:
        return f"chained mutating command: {first}", [first]

    detected: list[str] = []
    if first == "sed" and _sed_in_place(tokens):
        detected.append("sed-in-place")
    elif first == "find" and _find_writes(tokens):
        detected.append("find-write")
    elif first == "awk" and _awk_writes(original):
        detected.append("awk-write")
    elif first in {"python", "python3"} and _python_inline_writes(original):
        detected.append("python-inline-write")
    elif first == "xargs" and _xargs_writes(tokens):
        detected.append("xargs-write")

    if detected:
        return f"mutating shell payload: {', '.join(sorted(set(detected)))}", detected
    return "", []


def _redirection_write(masked: str) -> tuple[str, list[str]]:
    for match in _REDIRECTION_RE.finditer(masked):
        target = match.group(1).strip()
        if target and target not in _HARMLESS_TARGETS:
            return "output redirection to file", [f"redirect:{target}"]
    return "", []


def evaluate_shell_content(command: str) -> ContentWriteDecision:
    """Return ``confirm`` when a shell command visibly performs a write.

    The detector is intentionally conservative.  When in doubt, it leaves the
    original command-level decision untouched.
    """
    if os.environ.get("TOOL_GUARD_CONTENT_WRITE_CHECK", "true").lower() in {
        "0",
        "false",
        "no",
        "off",
    }:
        return ContentWriteDecision()

    command = (command or "").strip()
    if not command:
        return ContentWriteDecision()

    masked = _mask_quoted(command)
    reasons: list[str] = []
    details: list[str] = []

    redirect_reason, redirect_details = _redirection_write(masked)
    if redirect_reason:
        reasons.append(redirect_reason)
        details.extend(redirect_details)

    for original, segment_masked in _split_shell_segments(command, masked):
        reason, segment_details = _mutating_segment(original, segment_masked)
        if reason:
            reasons.append(reason)
            details.extend(segment_details)

    if not reasons:
        return ContentWriteDecision()

    unique_details = list(dict.fromkeys(details))
    unique_reasons = list(dict.fromkeys(reasons))
    return ContentWriteDecision(
        action="confirm",
        reason="content-layer: " + "; ".join(unique_reasons),
        findings=[
            {
                "id": "TOOL_CMD_CONTENT_WRITE",
                "params": {"value": command[:160]},
                "category": "command_injection",
                "severity": "HIGH",
                "description": (
                    "A nominally read-only or benign shell command "
                    "contains a visible write side effect"
                ),
                "detection_subcodes": unique_details,
                "matched_patterns": unique_details[:5],
                "evasion_detected": False,
            }
        ],
    )


__all__ = ["ContentWriteDecision", "evaluate_shell_content"]
