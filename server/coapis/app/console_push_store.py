# -*- coding: utf-8 -*-
# Copyright 2026 蜜蜂 & CoApis Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""Durable store for console channel push messages (e.g. cron text).

Persistence (2026-12-31): messages used to live in memory only, with a 60s
freshness window enforced on read — a cron result pushed while nobody had
the console open was silently dropped at the next poll (or on restart), and
the user never saw it. Messages are now written to an outbox file
(``SYSTEM_DIR/console_push_store.json``; override env
``COAPIS_CONSOLE_PUSH_STORE``), survive restarts, and stay pending until
consumed by ``take()``/``take_all()`` or garbage-collected after
``_RETENTION_SECONDS`` (7 days). The count cap ``_MAX_MESSAGES`` is kept.

Reads via ``take()`` remain destructive — the frontend polls, dedupes by id
and auto-dismisses bubbles; at-least-once delivery is preserved because a
message is only removed when the console actually asks for it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Single list: each item has id, text, ts, session_id and optional metadata.
_list: List[Dict[str, Any]] = []
_lock = asyncio.Lock()
_loaded = False
_MAX_MESSAGES = 500
# Pending messages are kept until taken; this is only a garbage-collection
# ceiling so an orphaned session cannot grow the file forever.
_RETENTION_SECONDS = 7 * 24 * 3600


# Per-poll delivery cap for take(): a flooded outbox drains gradually
# instead of being dumped in one destructive take (2026-12-31 review P1-1).
DELIVER_LIMIT_ENV = "COAPIS_CONSOLE_PUSH_DELIVER_LIMIT"
DELIVER_LIMIT_DEFAULT = 4  # matches the frontend MAX_VISIBLE_BUBBLES display cap


def deliver_limit() -> int:
    """How many messages one ``take()`` may deliver (oldest first).

    Invalid or non-positive values fall back to the default.
    """
    raw = os.getenv(DELIVER_LIMIT_ENV, "").strip()
    if not raw:
        return DELIVER_LIMIT_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "Invalid %s=%r; using default %d",
            DELIVER_LIMIT_ENV,
            raw,
            DELIVER_LIMIT_DEFAULT,
        )
        return DELIVER_LIMIT_DEFAULT
    if value <= 0:
        return DELIVER_LIMIT_DEFAULT
    return value


def _store_path() -> Path:
    env = os.getenv("COAPIS_CONSOLE_PUSH_STORE", "").strip()
    if env:
        return Path(env).expanduser()
    from ..constant import SYSTEM_DIR

    return SYSTEM_DIR / "console_push_store.json"


def _load_locked() -> None:
    """Read the outbox file once per process. Caller must hold _lock."""
    global _loaded
    if _loaded:
        return
    _loaded = True
    path = _store_path()
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        msgs = data.get("messages") if isinstance(data, dict) else None
        if isinstance(msgs, list):
            cutoff = time.time() - _RETENTION_SECONDS
            _list[:] = [
                m for m in msgs
                if isinstance(m, dict)
                and m.get("id")
                and m.get("session_id")
                and float(m.get("ts") or 0) >= cutoff
            ]
            logger.info(
                "console_push_store: loaded %d pending message(s) from %s",
                len(_list),
                path,
            )
    except Exception:
        logger.warning(
            "console_push_store: failed to load %s", path, exc_info=True,
        )


def _save_locked() -> None:
    """Atomically persist the current list. Caller must hold _lock."""
    path = _store_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(
            json.dumps({"version": 1, "messages": _list}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except Exception:
        logger.warning(
            "console_push_store: failed to save %s", path, exc_info=True,
        )


def _gc_locked() -> None:
    """Drop over-retention messages and enforce the count cap."""
    cutoff = time.time() - _RETENTION_SECONDS
    _list[:] = [m for m in _list if float(m.get("ts") or 0) >= cutoff]
    if len(_list) > _MAX_MESSAGES:
        _list.sort(key=lambda m: float(m.get("ts") or 0))
        del _list[: len(_list) - _MAX_MESSAGES]


async def append(session_id: str, text: str, *, sticky: bool = False) -> None:
    """Append a message (durable; bounded by count and retention)."""
    if not session_id or not text:
        return
    async with _lock:
        _load_locked()
        _list.append(
            {
                "id": str(uuid.uuid4()),
                "text": text,
                "sticky": sticky,
                "ts": time.time(),
                "session_id": session_id,
            },
        )
        _gc_locked()
        _save_locked()


async def take(
    session_id: str, limit: Optional[int] = None
) -> List[Dict[str, Any]]:
    """Return and remove pending messages for the session.

    ``limit`` caps how many messages are delivered per call (oldest
    first); the remainder stays queued for subsequent polls. ``None``
    (default) delivers everything; kept for maintenance callers.
    """
    if not session_id:
        return []
    async with _lock:
        _load_locked()
        out: List[Dict[str, Any]] = []
        remaining: List[Dict[str, Any]] = []
        taken = 0
        for msg in _list:
            if msg.get("session_id") == session_id and (
                limit is None or taken < limit
            ):
                out.append(msg)
                taken += 1
            else:
                remaining.append(msg)
        if out:
            _list[:] = remaining
            _save_locked()
        return _strip_ts(out)


async def take_all() -> List[Dict[str, Any]]:
    """Return and remove all pending messages from the store."""
    async with _lock:
        _load_locked()
        out = list(_list)
        if out:
            _list.clear()
            _save_locked()
        return _strip_ts(out)


def _strip_ts(msgs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        {
            "id": m["id"],
            "text": m["text"],
            "sticky": bool(m.get("sticky", False)),
        }
        for m in msgs
    ]


async def get_recent(
    max_age_seconds: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Return pending messages WITHOUT consuming them.

    ``max_age_seconds`` optionally restricts the result to messages newer
    than that (None = all pending). Retention GC still applies. (The old
    in-memory implementation defaulted to a 60s window and destructively
    pruned the store; that contract is gone on purpose — see module docstring.)
    """
    if max_age_seconds is not None and max_age_seconds < 0:
        raise ValueError("max_age_seconds must be non-negative")

    async with _lock:
        _load_locked()
        _gc_locked()
        msgs = _list
        if max_age_seconds is not None:
            cutoff = time.time() - max_age_seconds
            msgs = [m for m in msgs if float(m.get("ts") or 0) >= cutoff]
        return _strip_ts(list(msgs))