# -*- coding: utf-8 -*-
# Copyright 2026 蜜蜂 & CoApis Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Chats router - Chat session management with strict user isolation.

Delegates to ChatManager for persistence, ensuring chat history survives
server restarts and stays in sync with the runner's session state.

IMPORTANT: All endpoints enforce strict user isolation. Non-admin users can
only access their own chat sessions. Admin users can access all chats.
"""

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Query, Path, Body, Response
from fastapi.requests import Request
from pydantic import BaseModel, ConfigDict

from ...constant import is_user_agent_id
from ..permissions.decorators import require_permission
from ..runner.utils import agentscope_msg_to_message, is_guard_hint_content
from ..runner.models import ChatUpdate

logger = logging.getLogger(__name__)

router = APIRouter(tags=["chats"])


# ── Pydantic models matching CoApis frontend types ──────────────────────

class ChatSpec(BaseModel):
    """Chat specification model."""
    model_config = ConfigDict(extra="allow")
    
    id: str
    session_id: str = "default"
    user_id: str = "default"
    channel: str = "default"
    name: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    meta: Optional[Dict[str, Any]] = None
    status: str = "idle"
    pinned: bool = False
    # Scene-related fields
    scene_id: Optional[str] = None
    composed_agent_id: Optional[str] = None


class Message(BaseModel):
    """Message model."""
    model_config = ConfigDict(extra="allow")
    
    role: str
    content: Any


class ChatHistory(BaseModel):
    """Chat history with messages."""
    messages: List[Message]
    status: str = "idle"
    session_missing: bool = False


class ChatUpdateRequest(BaseModel):
    """Chat update request."""
    name: Optional[str] = None
    pinned: Optional[bool] = None


class ChatDeleteResponse(BaseModel):
    """Chat delete response."""
    success: bool
    chat_id: str


# ── Helper: get current user info ─────────────────────────────────────────

def _get_current_user(request: Request) -> tuple[str, bool]:
    """Get current username and admin status from request.
    
    Returns:
        (username, is_admin) tuple
    """
    username = getattr(request.state, "username", None)
    if not username:
        user_info = getattr(request.state, "user_info", None)
        if user_info and isinstance(user_info, dict):
            username = user_info.get("username")
    
    if not username:
        raise HTTPException(status_code=401, detail="Authentication required")
    
    # Check admin status
    user_role = getattr(request.state, "role", "user")
    is_admin = (user_role in ("admin", "superadmin"))
    
    return (username, is_admin)


# ── Helper: get ChatManager from request ──────────────────────────────────

def _find_workspace_for_agent(request: Request, agent_id: str, username: str):
    """Find the workspace matching agent_id and username."""
    manager = getattr(request.app.state, "multi_agent_manager", None)
    if not manager:
        return None
    
    # Try composite key first
    for key_format in [f"{username}:{agent_id}", f"global:{agent_id}"]:
        ws = getattr(manager, '_workspaces', {}).get(key_format)
        if ws:
            return ws
    
    # Fallback: search all workspaces
    for key, ws in getattr(manager, '_workspaces', {}).items():
        ws_agent_id = getattr(ws, 'agent_id', None) or ""
        ws_username = getattr(ws, 'username', None) or ""
        if ws_agent_id == agent_id and ws_username == username:
            return ws
    
    return None


async def _get_chat_manager(request: Request, agent_id: str = None):
    """Get the ChatManager for the appropriate agent workspace.

    Uses get_agent() to trigger lazy-start for unstarted workspaces.
    When agent_id is None, falls back to user's default.
    """
    manager = getattr(request.app.state, "multi_agent_manager", None)
    if not manager:
        raise HTTPException(
            status_code=503,
            detail="Agent manager not initialized",
        )

    username, _ = _get_current_user(request)

    # Strict mode: use get_agent() which triggers lazy-start
    if agent_id:
        try:
            ws = await manager.get_agent(agent_id, username=username)
        except Exception as exc:
            logger.warning("_get_chat_manager: get_agent(%s) failed: %s", agent_id, exc)
            ws = None
        if ws and hasattr(ws, 'chat_manager') and ws.chat_manager:
            return ws.chat_manager
        raise HTTPException(
            status_code=404,
            detail=f"Agent '{agent_id}' not found for user '{username}'",
        )

    # No agent_id — find user's default workspace (prefer user:xxx agent)
    # Try to find and lazy-start a workspace for this user
    fallback_agent = None
    for key, ws in getattr(manager, '_workspaces', {}).items():
        ws_username = getattr(ws, 'username', None) or ""
        if ws_username != username:
            continue
        ws_agent_id = getattr(ws, 'agent_id', None) or ""
        if ws_agent_id.startswith("user:"):
            fallback_agent = ws_agent_id
            break
        if fallback_agent is None:
            fallback_agent = ws_agent_id

    if fallback_agent:
        try:
            ws = await manager.get_agent(fallback_agent, username=username)
            if ws and hasattr(ws, 'chat_manager') and ws.chat_manager:
                return ws.chat_manager
        except Exception as exc:
            logger.warning("_get_chat_manager: fallback get_agent(%s) failed: %s", fallback_agent, exc)

    raise HTTPException(
        status_code=503,
        detail="Chat manager not available",
    )


async def _find_chat_across_managers(request: Request, chat_id: str, username: str):
    """Search for a chat across ALL of the user's ChatManagers.

    Searches in order:
    1. User-level ChatManager (workspaces/{user}/chat/)
    2. All agent-level ChatManagers (workspaces/{user}/agents/{id}/chat/)

    Returns:
        (ChatSpec, ChatManager) tuple, or (None, None) if not found.
    """
    manager = getattr(request.app.state, "multi_agent_manager", None)
    if not manager:
        return None, None

    # 1. User-level ChatManager
    user_cm = manager.get_user_chat_manager(username)
    if user_cm:
        spec = await user_cm.get_chat(chat_id)
        if spec:
            return spec, user_cm

    # 2. All agent-level ChatManagers for this user
    for key, ws in getattr(manager, '_workspaces', {}).items():
        ws_username = getattr(ws, 'username', None) or ""
        if ws_username != username:
            continue
        ws_cm = getattr(ws, 'chat_manager', None)
        if not ws_cm or ws_cm is user_cm:
            continue
        spec = await ws_cm.get_chat(chat_id)
        if spec:
            return spec, ws_cm

    return None, None


# ── Helper: get session for a user (aligned with CoApis pattern) ───────

def _get_session_for_user(user_id: str, request: Request = None):
    """Get SafeJSONSession for a user's workspace.

    Returns the session object that manages sessions/{user_id}*.json files.
    """
    if request is None:
        return None
    manager = getattr(request.app.state, "multi_agent_manager", None)
    if manager is None:
        return None
    # Look for workspace with matching user_id
    for key, ws in getattr(manager, '_workspaces', {}).items():
        if hasattr(ws, 'username') and ws.username == user_id:
            runner = getattr(ws, 'runner', None)
            return getattr(runner, 'session', None) if runner else None
    return None


def _get_session_for_chat(chat_spec, request: Request = None):
    """Get SafeJSONSession for a specific chat's agent workspace.

    Finds the workspace matching the chat's agent_id.
    Uses the authenticated username (not chat.user_id) for workspace lookup,
    because external channels (wecom, dingtalk) store sender_id as user_id
    in ChatSpec, which differs from the workspace owner username.
    """
    if request is None:
        return None
    manager = getattr(request.app.state, "multi_agent_manager", None)
    if manager is None:
        return None

    agent_id = getattr(chat_spec, "agent_id", None) or ""
    # Use authenticated username for workspace lookup, not chat.user_id
    # (chat.user_id may be an external sender ID like wecom open ID)
    username, _ = _get_current_user(request)

    # Try to find workspace matching agent_id + authenticated username
    for key, ws in getattr(manager, '_workspaces', {}).items():
        ws_agent_id = getattr(ws, 'agent_id', None) or ""
        ws_username = getattr(ws, 'username', None) or ""
        agent_match = ws_agent_id == agent_id or (not agent_id and ws_agent_id in ("", "default"))
        if agent_match and ws_username == username:
            runner = getattr(ws, 'runner', None)
            if runner:
                logger.debug(f"_get_session_for_chat: found workspace for agent_id={agent_id or 'default'}, username={username}")
                return getattr(runner, 'session', None)

    # Fallback: find user's root workspace (default agent)
    logger.debug(f"_get_session_for_chat: falling back to user workspace for username={username}")
    return _get_session_for_user(username, request)


# ── Helper: openability of a chat (index/session drift guard) ──────────────

# A chat index entry is written when the chat is created; the session
# snapshot is written when the turn finishes.  So a freshly created chat is
# legitimately file-less for a few minutes.  Anything older than this grace
# window without a snapshot is an orphan: clicking it can only ever return
# an empty shell, so it must not be listed.
_CHAT_FILE_GRACE = timedelta(minutes=30)


def _session_file_exists(
    session_obj,
    session_id: str,
    user_id: str,
) -> Optional[bool]:
    """True/False = 判定结果；None = 无从判定。

    Uses the exact path the session writer uses
    (``SafeJSONSession._get_save_path``), so the guard can never disagree
    with the writer about where a session lives.

    ``None`` is the load-bearing case: when the session store is
    unavailable (no session object, no id, path resolution blows up) we
    have no evidence the snapshot is gone.  Treating that as "gone" would
    blank the whole sidebar the moment the session path is misconfigured —
    a far worse failure than listing a chat that opens empty.  Callers
    must drop an entry only on an explicit ``False``.  The list's caller is
    _chat_snapshot_present, and it asks about *both* chat_id and session_id
    because that is the set of keys the history reader opens.
    """
    if session_obj is None or not session_id:
        return None
    try:
        path = session_obj._get_save_path(session_id, user_id=user_id)
    except Exception:  # pragma: no cover - defensive
        return None
    return os.path.exists(path)


def _entry_age_too_old(entry: Dict[str, Any]) -> bool:
    """True when an entry's last activity is past the file grace window."""
    stamp = entry.get("updated_at") or entry.get("created_at")
    if not stamp:
        return True
    try:
        when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - when > _CHAT_FILE_GRACE


# ``agent_id`` values that mean "this row belongs to the user's own root
# agent", i.e. the agent the UI calls ``user:{username}``.  Rows written
# before the per-agent split carry these (or nothing at all) and sit in
# ``workspaces/{username}/chat/chats.json``, and the history reader opens
# them through that user's root session store — they are real history.
_LEGACY_ROOT_AGENT_IDS = ("", "default", "global_default")


def _agent_scope_match(entry_agent: str, agent_id: str) -> bool:
    """Which rows belong in the sidebar for the requested agent.

    ``GET /chats?agent_id=X`` used to return *every* chat in the user's
    workspace, so a user's list mixed in chats owned by scene agents, the
    legacy ``default`` agent and empty agent ids.  Those chats open against
    a different agent than the one the UI is talking to, which is how the
    "session does not exist" shells show up.

    The legacy rows are the load-bearing exception, and dropping them is a
    regression: rows with an empty/legacy ``agent_id`` are that workspace's
    own root chats, opening through the root session store of the very
    workspace the list request reads (``_get_chat_manager`` picks the
    workspace **from the requested agent id**).  Matching only the literal
    requested id hid 10 perfectly openable chats on the community dev
    (measured 2026-11-05: 13 chats open with messages, 4 listed) — a user
    reading "my history is gone".  So a legacy row is listed in a root
    agent's list (``user:{username}``, ``default``, or no agent scope at
    all) and never in a scene agent's list.
    """
    if not agent_id:
        return True
    if entry_agent == agent_id:
        return True
    if entry_agent in _LEGACY_ROOT_AGENT_IDS:
        return True if is_user_agent_id(agent_id) else agent_id in _LEGACY_ROOT_AGENT_IDS
    return False


def _chat_is_openable(
    spec,
    request: Request,
    username: str,
    generating_ids: set,
) -> bool:
    """False only when the chat can be proven to open as an empty shell.

    An index entry survives a session-snapshot wipe, a workspace move, a
    channel rename; opening it fetches zero messages, so listing it is a
    promise the app cannot keep.  Three conditions have to hold before a row
    is dropped, and each one kills a class of false positives:

    * **every key the reader would open is missing** — see
      _chat_snapshot_present, which is the whole point of this helper;
    * the chat is not generating — a reply in flight has no snapshot yet;
    * the grace window has passed — a chat created seconds ago has had no
      chance to write its first snapshot.

    Used by the list builder *before* it slices a page, so a page is a window
    into the openable set and not a window into rows that then evaporate.
    """
    if _chat_snapshot_present(spec, request, username):
        return True
    if spec.id in generating_ids:
        return True
    return not _entry_age_too_old(_normalize_chat_spec(spec))


def _chat_snapshot_present(spec, request: Request, username: str) -> bool:
    """Does a snapshot exist for **any** key the history reader would try?

    ``GET /api/chats/{id}`` reads the conversation by **chat_id** first
    (``get_session_state_dict(spec.id, …)``, then ``{username}_{chat_id}.json``
    on disk), and only then falls back to the legacy session key.  Chats
    created before chat_id became the session key carry a *shared* session_id
    — on the enterprise dev every admin chat says ``session_id="console:admin"``
    — so their snapshots live at ``admin_<chat_id>.json``: 30 openable chats
    against 1 match by session_id.  A guard that stats only ``session_id``
    therefore reports "no snapshot" for chats the reader opens perfectly
    well, and the sidebar drops a user's entire history (that is exactly what
    the 2026-11-05 "左栏历史聊天列表没了" report was).

    So the guard asks the reader's question, not its own guess: try chat_id,
    try session_id, and an openable row is one hit.  An unknown verdict
    (``None``: no session store, path resolution raised) also keeps the row —
    guessing "missing" there would empty the sidebar over a misconfiguration.
    """
    session_obj = _get_session_for_chat(spec, request)
    user = getattr(session_obj, "user_id", "") or username
    keys = [spec.id, spec.session_id]
    verdicts = [
        _session_file_exists(session_obj, key, user) for key in keys if key
    ]
    if not verdicts:
        return True  # 没有任何可查的键 = 拿不准，保留
    return True in verdicts or None in verdicts


# ── Helper: normalize ChatSpec for frontend ────────────────────────────────

def _short_title(name: Optional[str]) -> str:
    """One-line, length-capped title for the sidebar.

    ``ChatSpec.name`` is the whole first prompt, which for real usage is a
    multi-paragraph instruction; the sidebar row is 20px tall so the row
    reads as noise.  The title keeps the first non-empty line and caps it,
    with an ellipsis when it was cut.
    """
    text = (name or "").strip()
    if not text:
        return ""
    for line in text.splitlines():
        line = line.strip()
        if line:
            text = line
            break
    if len(text) <= 40:
        return text
    return text[:40].rstrip() + "…"


def _normalize_chat_spec(spec) -> Dict[str, Any]:
    """Convert ChatSpec (from runner/models.py) to frontend-compatible dict.
    
    The runner's ChatSpec uses datetime objects, but frontend expects ISO strings.
    """
    result = {
        "id": spec.id,
        "session_id": spec.session_id,
        "user_id": spec.user_id,
        "channel": spec.channel,
        "name": spec.name,
        "title": _short_title(spec.name),
        "status": spec.status,
        "pinned": spec.pinned,
        "agent_id": getattr(spec, "agent_id", "") or "",
        "meta": spec.meta if hasattr(spec, "meta") else {},
    }
    
    # Convert datetime to ISO string
    if hasattr(spec, "created_at") and spec.created_at is not None:
        if hasattr(spec.created_at, "isoformat"):
            result["created_at"] = spec.created_at.isoformat()
        else:
            result["created_at"] = str(spec.created_at)
    else:
        result["created_at"] = None
    
    if hasattr(spec, "updated_at") and spec.updated_at is not None:
        if hasattr(spec.updated_at, "isoformat"):
            result["updated_at"] = spec.updated_at.isoformat()
        else:
            result["updated_at"] = str(spec.updated_at)
    else:
        result["updated_at"] = None
    
    return result


def _release_chat_refs(chat_id: str, session_id: str = "") -> None:
    """R2 hook: release every resource ref owned by a deleted chat.

    Fire-and-forget by design — a ledger failure must never break the delete
    path (same rule as the file ledger hooks). Resources left with zero refs
    move to ``orphan`` inside the ledger, not here.

    Both identifiers are released: refs are keyed by the chat **UUID** when the
    frontend created the chat, and by the **session_id** when the chat came
    from a channel session (console/wecom) with no UUID at write time.
    Releasing only the UUID would leave channel-session refs dangling.
    """
    try:
        from ...foundation.resource_ledger import get_resource_ledger

        rl = get_resource_ledger()
        n = 0
        for kind_id in (chat_id, session_id):
            if kind_id:
                n += rl.detach_refs_by_referrer("chat", kind_id)
        if n:
            logger.info("chat %s deleted: released %d resource refs", chat_id[:16], n)
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("resource ref release skipped for chat %s: %s", chat_id[:16], exc)


# ── Endpoints ────────────────────────────────────────────────────────────

async def _build_chat_entries(
    request: Request,
    agent_id: str,
    channel: str,
    offset: int = 0,
    limit: Optional[int] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """Build one window of the frontend chat list for an agent+channel scope.

    Shared by ``GET /chats`` (full list, ``limit=None``) and ``GET /chats/page``
    (B5 paged) so the two can never drift in shape, in the ``generating`` flag,
    or in the stale-status self-healing.

    Returns ``(entries, total)``: ``entries`` is the requested window of
    normalized dicts — the exact shape the frontend consumes — and ``total``
    is the number of **openable** chats in the scope, which is what the
    sidebar needs to know when to stop asking for more pages.

    Openability is decided in pass 1, *before* the slice, and ``total`` is
    counted *after* it.  Both halves of that sentence are load-bearing: when
    the drop ran in pass 2 (window only), every row the window picked out that
    had no session snapshot vanished after the slice, and a first page whose
    ten candidates were all stale came back as an empty list with
    ``total=70`` — a sidebar with no rows and a footer claiming 70 chats.
    Counting the candidate set (openability included) is what made the footer
    lie about a list the user could never open.

    Pass 2 keeps the per-entry work that must not run on a workspace-wide
    scope (self-healing writes), so a 10-row first paint still touches ten
    rows; openability adds one ``stat`` per candidate, which is the price of a
    window that cannot come back empty.
    """
    cm = await _get_chat_manager(request, agent_id=agent_id)
    chats = await cm.list_chats(channel=channel)
    # 心跳隔离会话（session_id="heartbeat:<agent>:<ts>"）是系统内部运行产物，
    # 不是用户对话——在 openability 逐条 stat 之前就过滤掉，列表既干净、探测也省。
    chats = [
        c for c in chats
        if not str(getattr(c, "session_id", "") or "").startswith("heartbeat:")
    ]

    # Get generating chat IDs from stream tracking
    generating_chat_ids = set()
    try:
        mgr = getattr(request.app.state, "multi_agent_manager", None)
        if mgr:
            for ws in mgr.get_workspaces():
                generating_chat_ids.update(ws.get_generating_chat_ids())
    except Exception:
        pass

    # ── pass 1: scope → openability → sort → window ───────────────
    username, _ = _get_current_user(request)
    candidates = [
        c
        for c in chats
        if _agent_scope_match(getattr(c, "agent_id", "") or "", agent_id)
    ]
    scope_dropped = len(chats) - len(candidates)
    openable = [
        c
        for c in candidates
        if _chat_is_openable(c, request, username, generating_chat_ids)
    ]
    dropped = len(candidates) - len(openable)
    ordered = _sort_chat_specs(openable)
    total = len(ordered)
    window = ordered[offset:] if limit is None else ordered[offset : offset + limit]

    # ── pass 2: per-entry work, window only ───────────────────────
    result: List[Dict[str, Any]] = []
    for c in window:
        entry = _normalize_chat_spec(c)
        is_generating = c.id in generating_chat_ids
        entry["generating"] = is_generating
        # Pass 1 already established openability for every row it kept.
        entry["session_exists"] = True

        # Self-healing: clear stale "running" status when not generating
        if not is_generating and c.status == "running":
            entry["status"] = "idle"
            try:
                await cm.update_chat(c.id, ChatUpdate(status="idle"))
            except Exception as exc:
                logger.debug(
                    "Self-healing failed for chat %s: %s",
                    c.id[:8],
                    exc,
                )

        result.append(entry)
    if dropped or scope_dropped:
        logger.info(
            "Chat list for agent=%s: %d openable entries, %d dropped "
            "(%d agent scope / %d missing session snapshot).",
            agent_id or "-",
            len(result),
            dropped + scope_dropped,
            scope_dropped,
            dropped,
        )
    return result, total


def _spec_epoch(spec) -> float:
    """Sortable activity stamp for a ChatSpec (missing stamps sort last).

    ``updated_at`` is the activity time, so the paging order matches what the
    sidebar displays.  Sorting on **epoch seconds** and not on the ISO strings:
    stamps written by different code paths are not guaranteed to share a
    format (offset, microseconds), and lexicographic order on strings that
    differ in length puts a shorter timestamp after a longer one.  Naive
    stamps are read as UTC so aware and naive never meet in a sort.
    """
    for attr in ("updated_at", "created_at"):
        value = getattr(spec, attr, None)
        if value is None:
            continue
        if isinstance(value, datetime):
            return (
                value.timestamp()
                if value.tzinfo
                else value.replace(tzinfo=timezone.utc).timestamp()
            )
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            continue
        return (
            parsed.timestamp()
            if parsed.tzinfo
            else parsed.replace(tzinfo=timezone.utc).timestamp()
        )
    return 0.0


def _sort_chat_specs(specs: List[Any]) -> List[Any]:
    """Pinned first, then most-recently-active first.

    The sidebar paginates server-side (B5), so the order has to be decided
    *before* the slice — sorting only what the browser already holds would
    let a pinned chat sit on page 5 forever.  Sorting the specs (and not the
    normalized dicts) is what lets the paged endpoint slice before paying the
    per-entry filesystem work.
    """
    return sorted(
        specs,
        key=lambda s: (
            1 if getattr(s, "pinned", False) else 0,
            _spec_epoch(s),
        ),
        reverse=True,
    )


@router.get("/chats")
@require_permission("chat:history")
async def list_chats(
    request: Request,
    response: Response,
    channel: Optional[str] = Query(None, description="Filter by channel"),
    agent_id: Optional[str] = Query(
        None,
        description="Filter by agent ID for multi-agent isolation",
    ),
) -> List[Dict[str, Any]]:
    """List chats for the current user, scoped to a specific agent.

    Query Parameters:
        channel: "console"/omitted → all channels (default view); any other
            value filters by that channel.
        agent_id: required (query param, else the X-Agent-Id header).

    Full list. The sidebar switched to ``GET /chats/page`` (B5); this endpoint
    stays for the admin pages and every caller that needs everything at once.
    """
    username, is_admin = _get_current_user(request)

    # channel="console" means "default view" → return all channels.
    # (HEAD semantics — the sidebar depends on it; do not force a single
    # channel, that is what hides every wecom/discord session.)
    effective_channel = "" if (channel == "console" or not channel) else channel

    # Resolve agent_id: query param > X-Agent-Id header.
    # (HEAD semantics. There is no ``resolve_user_default_agent`` in this
    # tree — inventing it here crashed both /chats and /chats/page.)
    resolved_agent_id = agent_id or request.headers.get("X-Agent-Id", "")
    if not resolved_agent_id:
        raise HTTPException(
            status_code=400,
            detail="agent_id is required (query param or X-Agent-Id header)",
        )

    try:
        result, _total = await _build_chat_entries(
            request,
            agent_id=resolved_agent_id,
            channel=effective_channel,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception(
            "Failed to list chats for agent=%s user=%s",
            resolved_agent_id,
            username,
        )
        raise HTTPException(
            status_code=404,
            detail=f"Chat manager not found for agent '{resolved_agent_id}'",
        ) from exc

    # Prevent browser from caching the chat list
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response.headers["Pragma"] = "no-cache"

    return result


@router.get("/chats/page")
@require_permission("chat:history")
async def list_chats_page(
    request: Request,
    response: Response,
    offset: int = Query(0, ge=0),
    limit: int = Query(10, ge=1, le=100),
    channel: Optional[str] = Query(None),
    agent_id: Optional[str] = Query(None),
) -> Dict[str, Any]:
    """Paged chat list for the sidebar (B5) — first paint loads 10, not 100.

    ``total`` is the size of the whole filtered list, so the caller knows when
    to stop asking for pages. Order is pinned-first then updated_at desc,
    applied before slicing.

    Registered **before** ``GET /chats/{chat_id}``: FastAPI matches routes in
    registration order, so this literal path placed after the parameterised
    route would be swallowed by it (``page`` → chat_id → 404).
    """
    username, is_admin = _get_current_user(request)

    # Same channel/agent semantics as ``GET /chats`` (see notes there):
    # channel="console"/omitted → all channels; agent from param or header.
    effective_channel = "" if (channel == "console" or not channel) else channel
    resolved_agent_id = agent_id or request.headers.get("X-Agent-Id", "")
    if not resolved_agent_id:
        raise HTTPException(
            status_code=400,
            detail="agent_id is required (query param or X-Agent-Id header)",
        )

    try:
        # Sorting and slicing happen inside the shared builder, on the specs,
        # so the per-entry filesystem work is paid for ``limit`` rows and not
        # for the whole workspace.
        items, total = await _build_chat_entries(
            request,
            agent_id=resolved_agent_id,
            channel=effective_channel,
            offset=offset,
            limit=limit,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception(
            "Failed to list chats (page) for agent=%s user=%s",
            resolved_agent_id,
            username,
        )
        raise HTTPException(
            status_code=404,
            detail=f"Chat manager not found for agent '{resolved_agent_id}'",
        ) from exc

    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response.headers["Pragma"] = "no-cache"

    return {
        "items": items,
        "total": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(items) < total,
    }


@router.post("/chats")
@require_permission("chat:send")
async def create_chat(
    request: Request,
    payload: Dict[str, Any] = Body(...),
) -> Dict[str, Any]:
    """Create a new chat session.
    
    ENFORCES USER ISOLATION: The user_id is set to the authenticated user's
    username, ignoring any user_id in the payload.
    """
    username, is_admin = _get_current_user(request)
    cm = await _get_chat_manager(request, agent_id=request.headers.get("X-Agent-Id", ""))
    
    from ..runner.models import ChatSpec as RunnerChatSpec
    
    chat_id = payload.get("id")
    if not chat_id:
        import uuid
        chat_id = str(uuid.uuid4())
    
    # Force user_id to current user (prevent impersonation)
    # Admin can specify user_id for creating chats on behalf of others
    if is_admin:
        forced_user_id = payload.get("user_id", username)
    else:
        forced_user_id = username
    
    spec = RunnerChatSpec(
        id=chat_id,
        session_id=payload.get("session_id", chat_id),
        user_id=forced_user_id,
        channel=payload.get("channel", "console"),
        name=payload.get("name", "New Chat"),
        agent_id=payload.get("agent_id", ""),
    )
    
    result = await cm.create_chat(spec)
    return _normalize_chat_spec(result)


def _paginate_history(
    messages: list,
    before: Optional[str],
    limit: int,
) -> tuple[list, bool, Optional[int]]:
    """Slice ``messages`` (chronological order) into a page.

    Cursor contract (2026-12-29 audit P1-0 rebuild):
      * ``before`` is a **stable ordinal** — the ``next_cursor`` value returned
        by a previous page (index of the oldest message in the current window).
        It survives request boundaries, unlike message ids.
      * Legacy clients still send message ids.  ``messages`` holds pydantic
        ``Message`` models (id regenerated per request by
        ``agentscope_msg_to_message``), so id matching MUST use attribute
        access — ``dict.get`` on a model raises AttributeError (the old
        code's 500-on-load-more bug).  An id cursor therefore only matches
        within the very page that produced it; that is inherent, not a bug.
      * Unparseable / unmatched cursor falls back to the newest page.

    Returns ``(page, has_more, next_cursor)`` where ``next_cursor`` is the
    ordinal to send back for the older page, or ``None`` when the window
    already reaches the start of history.  ``has_more`` is exactly
    ``next_cursor is not None``.
    """
    total = len(messages)
    before_idx: Optional[int] = None
    if before is not None and before != "":
        try:
            before_idx = max(0, min(int(before), total))
        except (TypeError, ValueError):
            before_idx = None
        if before_idx is None:
            # Legacy id cursor: attribute access, never dict access.
            before_idx = next(
                (i for i, m in enumerate(messages)
                 if getattr(m, "id", None) == before),
                None,
            )
    if before_idx is None:
        window_start = max(0, total - limit)
    else:
        window_start = max(0, before_idx - limit)
    page = messages[window_start:before_idx] if before_idx is not None \
        else messages[window_start:]
    next_cursor = window_start if window_start > 0 else None
    return page, next_cursor is not None, next_cursor


@router.get("/chats/{chat_id}")
@require_permission("chat:history")
async def get_chat(
    request: Request,
    response: Response,
    chat_id: str = Path(...),
    limit: int = Query(default=50, ge=1, le=1000),
    before: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    """Get chat history with pagination.

    Returns only the most recent `limit` messages by default (hot data).
    Older messages are archived to SQLite — use /chats/{chat_id}/archived to retrieve.

    Query Parameters:
        limit: Max messages to return (default 50, max 1000)
        before: Stable ordinal cursor returned as ``next_cursor`` by a
            previous page (legacy message-id values are still accepted).
    """
    username, is_admin = _get_current_user(request)
    resolved_agent_id = request.headers.get("X-Agent-Id", "") or ""

    # Try to get the agent's ChatManager; fall back to cross-manager search
    cm = None
    try:
        cm = await _get_chat_manager(request, agent_id=resolved_agent_id or None)
    except HTTPException:
        pass

    # Get chat spec
    spec = None
    if cm:
        logger.info(f"get_chat: requested chat_id={chat_id}, repo_path={cm._repo.path}")
        spec = await cm.get_chat(chat_id)
    if not spec:
        # Fallback: search across all user's ChatManagers
        spec, cm = await _find_chat_across_managers(request, chat_id, username)
    logger.info(f"get_chat: found spec={spec.id if spec else None}, requested={chat_id}, match={spec.id == chat_id if spec else False}")
    if not spec:
        logger.warning(f"get_chat: chat_id={chat_id} not found in any ChatManager")
        raise HTTPException(status_code=404, detail="Chat not found")
    
    # CRITICAL: Verify UUID matches (catch routing bugs)
    if spec.id != chat_id:
        logger.error(f"get_chat: UUID MISMATCH! requested={chat_id}, returned={spec.id} from {cm._repo.path}")
        # Try to find the correct chat by scanning all chats
        all_chats = await cm.list_chats()
        for c in all_chats:
            if c.id == chat_id:
                logger.info(f"get_chat: found correct chat in list_chats, using it")
                spec = c
                break
        else:
            logger.error(f"get_chat: requested chat_id={chat_id} not found in list_chats either")
            raise HTTPException(status_code=404, detail=f"Chat not found: {chat_id}")

    # ENFORCE USER ISOLATION: Non-admin can only access their own chats
    if not is_admin and spec.user_id != username:
        raise HTTPException(status_code=403, detail="Access denied: this chat belongs to another user")

    # Load messages from session state (aligned with CoApis pattern)
    # Use chat.id (UUID) as session key for per-chat isolation.
    # Messages are stored at workspaces/{username}/sessions/{chat_id}.json
    messages = []
    session_found = False
    try:
        # Use workspace owner username for session lookup, not spec.user_id
        # (spec.user_id may be an external sender ID like wecom open ID)
        session_user_id = username  # from _get_current_user() above
        session_obj = _get_session_for_chat(spec, request)
        state = None
        if session_obj:
            state = await session_obj.get_session_state_dict(
                spec.id, session_user_id, allow_not_exist=True,
            )
            session_found = bool(state)
        # Fallback: when session_obj is None (workspace not registered in
        # multi_agent_manager), load session file directly from disk.
        if not state:
            import json as _json
            from ...constant import WORKSPACES_DIR as _WS_DIR
            _session_file = _WS_DIR / session_user_id / "sessions" / f"{session_user_id}_{spec.id}.json"
            if _session_file.exists():
                state = _json.loads(_session_file.read_text(encoding="utf-8"))
                logger.info(f"get_chat: loaded session from disk fallback: {_session_file}")
            # Legacy fallback: messages may still be in the old session_id format
            # (e.g. "admin_console--admin.json") because _persist_chat_messages
            # only migrates when a NEW message is sent.  If the new-format file
            # is empty or missing, try the legacy key so refresh always works.
            if not state and spec.session_id:
                _legacy_key = f"{session_user_id}--{spec.session_id}".replace(":", "--")
                _legacy_file = _WS_DIR / session_user_id / "sessions" / f"{_legacy_key}.json"
                if _legacy_file.exists():
                    state = _json.loads(_legacy_file.read_text(encoding="utf-8"))
                    logger.info(f"get_chat: loaded legacy session fallback: {_legacy_file}")
        memory_state = (state or {}).get("agent", {}).get("memory", {})
        if memory_state:
            from coapis.compat import InMemoryMemory
            from coapis.compat import Msg as ASMsg, TextBlock
            mem = InMemoryMemory()
            mem.load_state_dict(memory_state, strict=False)
            memories = await mem.get_memory(prepend_summary=False)
            messages = agentscope_msg_to_message(memories, include_tool_results=True)
    except Exception as e:
        logger.warning(f"Failed to load messages from session: {e}", exc_info=True)

    total_count = len(messages)

    # Apply pagination with a STABLE ordinal cursor (see _paginate_history).
    messages, has_more, next_cursor = _paginate_history(
        messages, before, limit,
    )

    # Ensure browsers never cache chat history responses
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    response.headers["Pragma"] = "no-cache"

    # ── Self-healing: verify status against TaskTracker ──────────────────
    # If ChatSpec.status says "running" but TaskTracker has no active task,
    # the task was lost (backend restart / crash / OOM). Fix the persisted
    # status so the frontend doesn't get stuck on a phantom "generating"
    # spinner (same logic as list_chats, applied to single-chat reads).
    effective_status = spec.status
    if effective_status == "running" and resolved_agent_id:
        try:
            ws = _find_workspace_for_agent(request, resolved_agent_id, username)
            tracker = getattr(ws, "task_tracker", None) if ws else None
            if tracker:
                tracker_status = await tracker.get_status(chat_id)
                if tracker_status == "idle":
                    effective_status = "idle"
                    from ..runner.models import ChatUpdate
                    await cm.patch_chat(chat_id, ChatUpdate(status="idle"))
                    logger.info(
                        "get_chat: self-healed stale 'running' status for chat %s",
                        chat_id[:16],
                    )
        except Exception as e:
            logger.debug(
                "get_chat: TaskTracker status check skipped for chat %s: %s",
                chat_id[:16], e,
            )

    # Explicit empty state: the UI used to render a chat with no messages as
    # a blank page, which reads as "the product is broken".  Tell the caller
    # the snapshot is gone so it can say so.
    session_missing = not session_found
    if session_missing and not messages:
        logger.info(
            "get_chat: chat %s has an index entry but no session snapshot "
            "under any known name (session_id=%s).",
            chat_id[:8], spec.session_id,
        )

    return {
        "spec": _normalize_chat_spec(spec),
        "messages": messages,
        "status": effective_status,
        "session_missing": session_missing,
        "total_count": total_count,
        "has_more": has_more,
        "next_cursor": next_cursor,
    }


async def _chat_session_peers(request: Request, chat_id: str) -> tuple[str, list[str]]:
    """返回 (session_id, 同一会话下的所有 chat_id)。

    v17 · F7：会话作用域清单需要知道"这个聊天属于哪个会话、会话里还有哪些
    聊天"。取不到就返回空 —— 调用方按空清单出空页，不抛错、不影响聊天页。
    与聊天列表接口同一份数据源（ChatManager），避免另起一套会话索引。
    """
    cm = await _get_chat_manager(request)
    spec = await cm.get_chat(chat_id)
    session_id = (getattr(spec, "session_id", "") or "").strip() if spec else ""
    if not session_id:
        return "", []
    user_id, _ = _get_current_user(request)
    # 旧版 ChatManager 可能没有 list_chats：拿不到同伴聊天就只按 session 引用算，
    # 不让右侧栏上半区因为管理器形状变化而整块空掉。
    list_chats = getattr(cm, "list_chats", None)
    if not callable(list_chats):
        return session_id, []
    try:
        chats = await list_chats(user_id=user_id)
    except Exception:  # pragma: no cover - defensive
        return session_id, []
    peers = [
        c.id
        for c in chats
        if (getattr(c, "session_id", "") or "") == session_id and getattr(c, "id", "")
    ]
    return session_id, peers


@router.get("/chats/{chat_id}/resources")
@require_permission("chat:history")
async def list_chat_resources(
    request: Request,
    chat_id: str,
    limit: int = Query(200, ge=1, le=200),
    offset: int = Query(0, ge=0),
    scope: str = Query(
        "chat",
        description="作用域：chat=本聊天（默认）；session=本会话（跨聊天，v17 · F7）",
    ),
    sort_by: str = Query(
        "",
        description="表头排序列：updated_at|last_seen_at|name|size|version；空=最近引用在前",
    ),
    view: str = Query(
        "chat",
        description=(
            "v20 · W5 抽屉视图：chat=本聊天引用（默认，与老行为一字不差）；"
            "other=**只有**会话/智能体引用、本会话任何聊天都没引用过的行；"
            "all=全部引用（每行带 ref_kinds）"
        ),
    ),
    role: str = Query(
        "",
        description=(
            "v25 · P3 抽屉「引用 / 产出」筛选：produced=只出产出（role 为 "
            "producer/export 的行）；reference=只出引用；空=全部。"
            "过滤在合并之后、分页之前，总数与清单同源"
        ),
    ),
) -> Dict[str, Any]:
    """会话资源清单（B2）：本会话引用/产出的文件与网页。

    ``scope="session"``（v17 · F7，右侧栏上半区「当前会话」）：把
    session 级引用与**该会话下所有聊天**的引用合并成一份清单，走同一个
    合并/排序函数 —— 不另开第二条读路径，杜绝「两条路两把尺子」。

    权威源是资源台账（``resource_refs`` 按 chat 过滤），所以刷新页面、
    会话压缩、台账清扫之后清单都能还原——这正是「资源条」刷新后不丢的
    依据。实时那一轮走 completed 事件上的 ``resources``，历史轮走这里。

    返回：``{items, total, offset, limit}``；``items`` 里
      - ``kind``  file | web | kb | mcp | db
      - ``path``  file → 工作区相对路径；web → URL
      - ``title`` 显示标题（文件名 / 网页标题）
      - ``role``  producer（本会话产出）| reference（本会话引用）
      - ``ref_count`` / ``updated_at`` / ``size``（file 侧现 stat）
    """
    username, is_admin = _get_current_user(request)

    # 归属校验：非管理员只能读自己会话的资源。
    cm = await _get_chat_manager(request, agent_id=request.headers.get("X-Agent-Id", ""))
    spec = await cm.get_chat(chat_id) if cm is not None else None
    owner = str(getattr(spec, "user_id", "") or "") if spec is not None else ""
    if spec is not None and not is_admin and owner and owner != username:
        raise HTTPException(status_code=404, detail="Chat not found")

    try:
        from ...foundation.resource_ledger import get_resource_ledger

        rl = get_resource_ledger()
        # 视图取值归一（v20 · W5）：非法值当 chat，永不因为参数把清单变空。
        view = (view or "chat").strip().lower()
        if view not in ("chat", "other", "all"):
            view = "chat"
        # v25 · P3：角色分组归一（非法值当「全部」，绝不因参数把清单变空）。
        role_group = (role or "").strip().lower()
        if role_group not in ("produced", "reference"):
            role_group = ""

        # v24（小蜜蜂 2026-11-09 第 4 条）：聊天侧**不显示已删除的资源**。
        # 台账的 delete 是软删（只打 deleted_at，磁盘文件原地不动）。此前
        # 下面 6 处全部 include_deleted=True，于是「已删除」的行照样进左栏
        # 下拉和答案条：行是灰的、点不开、下载 404，用户读成「东西坏了」。
        # 软删行此后只在「我的空间 · 资源台账」管理面可见（那条路走
        # resource_ledger 的独立读面 + 状态筛选，不受本处影响）。
        if scope == "session":
            # v17 · F7 会话作用域：session 级引用 + 会话内各聊天的引用，一次
            # 合并算完（同一个 _chat_resource_rows，两把尺子的老毛病防住）。
            session_id, peers = await _chat_session_peers(request, chat_id)
            if not session_id and not peers:
                return {"items": [], "total": 0, "limit": limit, "offset": offset}
            rows = rl.list_session_resources(
                owner_scope="user",
                owner_id=owner or username,
                session_id=session_id,
                chat_ids=peers,
                limit=limit,
                offset=offset,
                include_deleted=False,
                sort_by=sort_by,
                role_group=role_group,
            )
            total = rl.count_session_resources(
                owner_scope="user",
                owner_id=owner or username,
                session_id=session_id,
                chat_ids=peers,
                include_deleted=False,
                role_group=role_group,
            )
        elif view in ("other", "all"):
            # v20 · W5（拍板 D4）：「其他来源」= 会话级 + 智能体级引用里，
            # 本会话任何聊天都没引用过的资源。读面仍走台账同一条合并路径
            # （_chat_resource_rows），不另开第二条读路径；每行带 ref_kinds。
            session_id, peers = await _chat_session_peers(request, chat_id)
            rows = rl.list_chat_view_resources(
                owner_scope="user",
                owner_id=owner,
                chat_id=chat_id,
                view=view,
                session_id=session_id,
                peer_ids=peers,
                agent_ids=[f"user:{username}"],
                limit=limit,
                offset=offset,
                include_deleted=False,
                sort_by=sort_by,
                role_group=role_group,
            )
            total = rl.count_chat_view_resources(
                owner_scope="user",
                owner_id=owner,
                chat_id=chat_id,
                view=view,
                session_id=session_id,
                peer_ids=peers,
                agent_ids=[f"user:{username}"],
                include_deleted=False,
                role_group=role_group,
            )
        else:
            rows = rl.list_resources_for_chat(
                owner_scope="user",
                owner_id=owner or username,
                chat_id=chat_id,
                limit=limit,
                offset=offset,
                include_deleted=False,
                # v17 · F7（拍板 D4-A）：排序在台账侧、分页之前完成，非法值
                # 自动回落「最近引用在前」。端点只透传，不自创尺子。
                sort_by=sort_by,
                # v25 · P3：「引用 / 产出」筛选在台账侧、分页之前完成，
                # 总数与清单走同一个 role_group（分页与筛选不会错位）。
                role_group=role_group,
            )
            # 总数与清单同一份合并口径（`count_resources_for_chat` 走同一个
            # `_chat_resource_rows`）；排序不改变条数，故计数不传 sort_by。
            total = rl.count_resources_for_chat(
                owner_scope="user",
                owner_id=owner or username,
                chat_id=chat_id,
                include_deleted=False,
                role_group=role_group,
            )
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("chat %s resources skipped: %s", chat_id[:16], exc)
        rows, total = [], 0

    from ...foundation.resource_ledger import epoch_ms  # v17 · F5
    from ...foundation.resource_category import resolve_category  # v20 · W1

    # 角色按 ref 归属：本会话是 producer 就是产出，否则是引用。
    items: List[Dict[str, Any]] = []
    for row in rows:
        kind = str(row.get("kind") or "")
        path = str(row.get("path") or "")
        role = str(row.get("role") or "reference")
        item = {
            "resource_key": row.get("resource_key"),
            "kind": kind,
            # v20 · W1：类别（图标/筛选的唯一尺子）。迁移 0024 未跑到的
            # 存量行 category 为空，现场换算兜底。
            "category": row.get("category")
            or resolve_category(kind, path),
            "path": path,
            "title": row.get("title") or (path.rsplit("/", 1)[-1] if kind == "file" else path),
            "role": role,
            "ref_count": row.get("ref_count", 0),
            "status": row.get("status"),
            "version": int(row.get("version") or 1),
            "deleted": bool(row.get("deleted_at")),
            # v17 · F5：出参统一 **epoch 毫秒**。台账列存 Float 秒，下面按
            # 磁盘 stat 补齐那一路也给秒 —— 同一接口两把尺子，前端只能猜着
            # 乘 1000（猜错就显示成 5 万年后）。这一版两条路一起定死成毫秒，
            # 前端 `resourceFormat.toEpochMs` 秒/毫秒都认，历史行与老缓存不崩。
            #
            # v17 · F5（拍板 D5-A）：**只读台账的 updated_at**（= 文件真实
            # mtime，登记时写死），不再被「本次请求现场 stat」改写——那一路
            # 把时间口径变成「用户查看的时间」。取序 updated_at →
            # last_seen_at → first_seen_at，兼容 F5 之前的历史行。
            "updated_at": epoch_ms(
                row.get("updated_at")
                or row.get("last_seen_at")
                or row.get("first_seen_at")
            ),
            # 「最后出现」：台账里这条资源最近一次被引用的时刻。前端资源条
            # 副行要显示它，台账本来就有这一列，别让它变成"未知"。
            "last_seen_at": epoch_ms(row.get("last_seen_at")),
            # v20 · W5：这一行被哪些口径引用过（chat/session/agent）。
            "ref_kinds": list(row.get("ref_kinds") or []),
            "size": None,
            "exists": True,
        }
        if kind == "file":
            try:
                from ...constant import WORKSPACES_DIR
                from ...foundation.resource_ledger import workspace_relative_path
                from pathlib import Path

                # 台账存工作区相对路径；存量裸路径（files 根相对的历史行）在这里
                # 兜底补 ``files/`` 前缀——前端按首段分桶，裸路径会被当成 media。
                owner_dir = Path(WORKSPACES_DIR) / (owner or username)
                item["path"] = workspace_relative_path(path, owner_dir)
                # 存在性/大小与台账同一口径解析，避免真实文件显示成「已删除」。
                abs_p = rl.resolve_file_path(owner or username, path)
                st = abs_p.stat() if abs_p is not None else None
                if st is not None:
                    item["size"] = int(st.st_size)
                    # v17 · F5（拍板 D5-A）：**这里不再用磁盘 mtime 改写
                    # updated_at**。旧实现每刷新一次列表，「更新时间」就被刷
                    # 成「用户看它的时间」——台账 21 行里 18 行的 updated_at
                    # 恰好等于登记时刻，时间列全是假数。mtime 的落库口径在
                    # resource_ledger.register()（登记时写死），列表只读台账。
                item["exists"] = st is not None
            except Exception:  # pragma: no cover - defensive
                pass
        items.append(item)

    return {"items": items, "total": total, "offset": offset, "limit": limit}


@router.get("/chats/{chat_id}/archived")
@require_permission("chat:history")
async def get_archived_messages(
    request: Request,
    chat_id: str = Path(...),
    before: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
) -> Dict[str, Any]:
    """Get archived (cold) messages for a chat from SQLite.

    Returns older messages that have been rotated out of the hot JSON store.
    """
    username, is_admin = _get_current_user(request)
    cm = await _get_chat_manager(request, agent_id=request.headers.get("X-Agent-Id", ""))

    # Verify chat exists and user has access
    spec = await cm.get_chat(chat_id)
    if not spec:
        raise HTTPException(status_code=404, detail="Chat not found")
    if not is_admin and spec.user_id != username:
        raise HTTPException(status_code=403, detail="Access denied")

    # Query archived messages from cleanup engine
    from ..cleanup import get_cleanup_engine
    from ...constant import WORKSPACES_DIR

    ws_dir = WORKSPACES_DIR / username
    engine = get_cleanup_engine(ws_dir)
    try:
        messages = engine.get_archived_messages(
            chat_id=chat_id,
            before=before,
            limit=limit,
        )
    finally:
        engine.close()

    # Loop-guard nudges persisted before the 2026-12-18 serializer fix can
    # still sit in cold storage; apply the same filter on read.
    messages = [
        m for m in messages if not is_guard_hint_content(m.get("content"))
    ]

    return {
        "messages": messages,
        "count": len(messages),
        "has_more": len(messages) >= limit,
    }


@router.put("/chats/{chat_id}")
@require_permission("chat:write")
async def update_chat(
    request: Request,
    chat_id: str = Path(...),
    payload: ChatUpdateRequest = Body(...),
) -> Dict[str, Any]:
    """Update chat metadata (name, pinned).
    
    ENFORCES USER ISOLATION: Non-admin users can only update their own chats.
    """
    username, is_admin = _get_current_user(request)
    cm = await _get_chat_manager(request, agent_id=request.headers.get("X-Agent-Id", ""))
    
    # Verify ownership first
    spec = await cm.get_chat(chat_id)
    if not spec:
        raise HTTPException(status_code=404, detail="Chat not found")
    
    # ENFORCE USER ISOLATION: Non-admin can only update their own chats
    if not is_admin and spec.user_id != username:
        raise HTTPException(status_code=403, detail="Access denied: this chat belongs to another user")
    
    from ..runner.models import ChatUpdate
    
    patch = ChatUpdate(
        name=payload.name,
        pinned=payload.pinned,
    )
    
    result = await cm.patch_chat(chat_id, patch)
    if not result:
        raise HTTPException(status_code=404, detail="Chat not found")
    
    return _normalize_chat_spec(result)


@router.delete("/chats/{chat_id}")
@require_permission("chat:delete")
async def delete_chat(
    request: Request,
    chat_id: str = Path(...),
) -> ChatDeleteResponse:
    """Delete a chat session.
    
    ENFORCES USER ISOLATION: Non-admin users can only delete their own chats.
    Searches across all of the user's ChatManagers (user-level + agent-level).
    """
    username, is_admin = _get_current_user(request)
    cm = await _get_chat_manager(request, agent_id=request.headers.get("X-Agent-Id", ""))
    
    # Try primary ChatManager first
    spec = await cm.get_chat(chat_id)
    if not spec:
        # Fallback: search across all user's ChatManagers
        spec, cm = await _find_chat_across_managers(request, chat_id, username)
    if not spec:
        raise HTTPException(status_code=404, detail="Chat not found")
    
    # ENFORCE USER ISOLATION: Non-admin can only delete their own chats
    if not is_admin and spec.user_id != username:
        raise HTTPException(status_code=403, detail="Access denied: this chat belongs to another user")
    
    deleted = await cm.delete_chats([chat_id])
    if not deleted:
        raise HTTPException(status_code=404, detail="Chat not found")

    # R2: 会话删除 → 解除该会话的全部资源引用；refs 清空的资源流转为 orphan。
    _release_chat_refs(chat_id, getattr(spec, "session_id", "") or "")

    return ChatDeleteResponse(success=True, chat_id=chat_id)


@router.post("/chats/batch-delete")
@require_permission("chat:delete")
async def batch_delete_chats(
    request: Request,
    chat_ids: List[str] = Body(...),
) -> Dict[str, Any]:
    """Delete multiple chat sessions.
    
    ENFORCES USER ISOLATION: Non-admin users can only delete their own chats.
    Searches across all of the user's ChatManagers (user-level + agent-level).
    """
    username, is_admin = _get_current_user(request)
    cm = await _get_chat_manager(request, agent_id=request.headers.get("X-Agent-Id", ""))

    # For each chat_id, find the ChatManager that owns it
    # Group by ChatManager for efficient batch deletion
    cm_to_ids: Dict[Any, List[tuple]] = {}  # ChatManager -> [(chat_id, session_id)]

    for chat_id in chat_ids:
        # Try primary ChatManager first
        spec = await cm.get_chat(chat_id)
        target_cm = cm
        if not spec:
            # Fallback: search across all user's ChatManagers
            spec, target_cm = await _find_chat_across_managers(request, chat_id, username)
        if not spec:
            continue
        # ENFORCE USER ISOLATION
        if not is_admin and spec.user_id != username:
            continue
        cm_to_ids.setdefault(target_cm, []).append(
            (chat_id, getattr(spec, "session_id", "") or "")
        )

    total_deleted = 0
    for target_cm, pairs in cm_to_ids.items():
        deleted = await target_cm.delete_chats([cid for cid, _ in pairs])
        if deleted:
            total_deleted += len(pairs)
            # R2: 会话删除 → 解除该会话的全部资源引用（refs 清空 → orphan）
            for cid, sid in pairs:
                _release_chat_refs(cid, sid)

    if total_deleted == 0:
        raise HTTPException(status_code=404, detail="No chats found to delete")

    return {"success": True, "deleted_count": total_deleted}


@router.post("/chats/admin/gc-orphans")
async def gc_orphan_chats(
    request: Request,
    agent_id: Optional[str] = Query(None),
    dry_run: bool = Query(True),
):
    """批次 A1「索引 GC」：把「索引里有、会话文件不在」的条目归档。

    实测（dev 数据根 /apps/ai/coapis-dev，2026-10-27）：25 个 chats.json
    共 447 条索引，393 条（88%）的会话文件不存在；admin 一个索引 283 条
    里 257 条是空壳。列表把它们全列出来，用户点开是空白页。

    归档不是删除：条目原样写进
    ``<workspace>/.trash/chat_archive/<时间戳>.json``，一份文件即可整份
    还原。默认 dry_run，必须显式 dry_run=false 才落盘。

    判定只用 ``_session_file_exists`` 的显式 False —— 它返回 None 代表
    「无法判定」（没有 session 对象），这种情况一律保留，绝不因为探测
    不到就删用户的会话。
    """
    from pathlib import Path as FsPath

    # _get_current_user 返回 (username, is_admin) 元组，不是对象。
    current = _get_current_user(request)
    if not current or not current[1]:
        raise HTTPException(status_code=403, detail="需要管理员权限")

    manager = getattr(request.app.state, "multi_agent_manager", None)
    if manager is None:
        raise HTTPException(status_code=503, detail="多智能体管理器未就绪")
    reports = []
    for key, ws in list(manager.agents.items()):
        if agent_id:
            ws_agent = getattr(ws, "agent_id", None)
            if ws_agent and ws_agent != agent_id:
                continue
        chat_manager = getattr(ws, "chat_manager", None)
        if chat_manager is None:
            continue

        session = getattr(getattr(ws, "runner", None), "session", None)
        ws_username = getattr(ws, "username", "") or ""

        def keep(spec, _session=session, _username=ws_username):
            verdict = _session_file_exists(
                _session,
                spec.session_id,
                spec.user_id or _username,
            )
            # None = 判不了 -> 保留。只有明确 False 才归档。
            return verdict is not False

        archive_dir = FsPath(ws.workspace_dir) / ".trash" / "chat_archive"
        report = await chat_manager.archive_chats_where(
            keep,
            archive_dir,
            dry_run=dry_run,
        )
        report["workspace_key"] = key
        reports.append(report)

    total = sum(r["total"] for r in reports)
    archived = sum(r["archived"] for r in reports)
    logger.info(
        "Chat index GC (dry_run=%s): %d entries scanned, %d orphan across %d indexes",
        dry_run,
        total,
        archived,
        len(reports),
    )
    return {
        "dry_run": dry_run,
        "indexes": len(reports),
        "total_entries": total,
        "orphan_entries": archived,
        "reports": reports,
    }
