"""Shared tool path-scope ruler (2026-12-29 wave-2 audit W2-3).

Origin: ``doc_reader._allowed_roots`` (2026-12-29 audit phase-2 #6 fix).
That fix scoped doc_reader only; wave-2 audit found the same absolute-path
pass-through in 10 sibling tools (archive_ops, batch_ops, data_ops,
data_processor, file_diff, file_io, code_exec, crypto_ops, security_ops,
browser_control).  This module extracts the ruler so every tool-layer path
resolution shares one yardstick:

* whitelist roots = own folder reference + current workspace tree + global
  media dir;
* the gate is enforced only inside a real user request context (folder ref or
  workspace dir present) — context-free calls are server-internal / unit-test
  tracks that do not cross a user boundary and stay legacy-lenient;
* an absolute path outside the roots is a cross-boundary access and is
  refused by the caller (``None`` / structured error / ValueError, per the
  caller's existing error contract).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)

__all__ = [
    "allowed_roots",
    "user_context_present",
    "within_roots",
    "path_denied",
    "denied_after_resolve",
]


def allowed_roots() -> List[Path]:
    """Whitelist roots for tool path resolution.

    Own folder reference, current workspace tree and the global media dir.
    Resolving outside these roots is a cross-boundary access.
    """
    roots: List[Path] = []
    try:
        from ...config.context import (
            get_current_folder_ref,
            get_current_workspace_dir,
        )

        folder_ref = get_current_folder_ref()
        if folder_ref:
            roots.append(Path(folder_ref))
        ws = get_current_workspace_dir()
        if ws:
            roots.append(Path(ws))
    except Exception:
        pass
    try:
        from ...constant import DEFAULT_MEDIA_DIR

        roots.append(Path(DEFAULT_MEDIA_DIR))
    except Exception:
        pass
    out: List[Path] = []
    for r in roots:
        try:
            rp = r.resolve()
        except OSError:
            continue
        if rp.is_dir() and rp not in out:
            out.append(rp)
    return out


def user_context_present() -> bool:
    """True inside a real user request context (folder ref or workspace dir).

    The whitelist gate is enforced only when user context is present;
    context-free calls are server-internal / unit-test tracks (they do not
    cross a user boundary) and stay legacy-lenient.
    """
    try:
        from ...config.context import (
            get_current_folder_ref,
            get_current_workspace_dir,
        )

        return bool(get_current_folder_ref() or get_current_workspace_dir())
    except Exception:
        return False


def within_roots(p: Path) -> bool:
    try:
        rp = p.resolve()
    except OSError:
        return False
    return any(rp == r or r in rp.parents for r in allowed_roots())


def path_denied(raw: str) -> bool:
    """True when *raw* is an absolute path outside the whitelist roots.

    Returns False for relative paths (the caller resolves them against its
    own base) and whenever no user context is present (legacy-lenient).
    """
    if not user_context_present():
        return False
    text = (raw or "").strip()
    if not text or not os.path.isabs(text):
        return False
    return not within_roots(Path(text))


def denied_after_resolve(raw: str) -> bool:
    """True when the *resolved* target escapes the whitelist roots.

    ``path_denied`` only judges absolute-path *inputs*; this is the
    post-resolution chokepoint for callers that join user input onto a
    base directory (relative paths with ``..`` segments, folder-ref
    joins, session-dir layouts).  Resolution follows symlinks, so a link
    inside the workspace pointing outside is caught here too.

    Roots = :func:`allowed_roots` plus the caller's *user-level*
    workspace root (``workspaces/{username}``), mirroring the engine's
    cross-workspace layer so a sub-agent workspace does not break
    legitimate same-user cross-agent access.  Legacy-lenient (False)
    when no user context or no roots are configured, same as
    ``path_denied``.
    """
    if not user_context_present():
        return False
    text = (raw or "").strip()
    if not text:
        return False
    try:
        rp = Path(text).expanduser().resolve()
    except (OSError, ValueError):
        return False  # unresolvable -> let the caller's own open() fail
    roots: List[Path] = list(allowed_roots())
    try:
        username = None
        try:
            from ...config.session_context import get_current_username

            username = get_current_username()
        except Exception:
            username = None
        if not username:
            from ...config.context import get_current_username as _gcu

            username = _gcu()
        if username:
            from ...config.config import derive_workspace_dir

            roots.append(Path(derive_workspace_dir(f"user:{username}")))
    except Exception:
        pass
    if not roots:
        return False
    resolved_roots: List[Path] = []
    for r in roots:
        try:
            resolved_roots.append(Path(r).resolve())
        except OSError:
            resolved_roots.append(Path(r))
    return not any(rp == r or r in rp.parents for r in resolved_roots)