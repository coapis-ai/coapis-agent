# -*- coding: utf-8 -*-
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

"""Utility functions for app routers."""

import asyncio
import logging
from typing import Any, Dict, List, TYPE_CHECKING

if TYPE_CHECKING:
    from fastapi import Request
    from .multi_agent_manager import MultiAgentManager

logger = logging.getLogger(__name__)


INPUT_MSGS_ERROR = "invalid_input: 'input' must be a list of message objects"


def extract_input_msgs(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Normalize the request body's ``input`` field into a list of message dicts.

    The contract is ``[{"role": "user", "content": [...], "session": {...}}]``,
    but chat endpoints accept a free-form dict (``Body(default=None)``, no
    schema). When a client puts a plain string in ``input``, the previous code
    did ``input[-1].get("session")`` -- indexing a string yields a single
    character, so ``.get()`` raised ``AttributeError`` and the endpoint
    answered HTTP 500 with an unlocatable server-side traceback.

    Valid shapes pass through unchanged. Invalid shapes raise ``ValueError``
    with an actionable message so the caller can answer HTTP 400 instead.
    Blank values (``None`` / ``""`` / ``[]``) mean "no input given" and return
    an empty list, letting the caller fall back to the ``message`` / ``text``
    fields.

    Example:
        >>> extract_input_msgs({"input": [{"role": "user"}]})
        [{'role': 'user'}]
        >>> extract_input_msgs({"input": "你好"})
        Traceback (most recent call last):
            ...
        ValueError: invalid_input: ...
    """
    raw = payload.get("input", [])
    if raw is None or raw == "" or raw == []:
        return []
    if isinstance(raw, str):
        raise ValueError(INPUT_MSGS_ERROR + f" (got str {raw[:40]!r})")
    if isinstance(raw, dict):
        return [raw]
    if not isinstance(raw, list):
        raise ValueError(INPUT_MSGS_ERROR + f" (got {type(raw).__name__})")
    bad = next((i for i, m in enumerate(raw) if not isinstance(m, dict)), None)
    if bad is not None:
        raise ValueError(
            INPUT_MSGS_ERROR + f" (element #{bad} is {type(raw[bad]).__name__})",
        )
    return list(raw)


def session_from_last_msg(msgs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Safely read ``msgs[-1]['session']`` from untrusted client payloads.

    ``session`` is client-supplied and may be ``null`` or a non-dict; returning
    ``{}`` keeps callers from dereferencing a string.
    """
    if not msgs:
        return {}
    session = msgs[-1].get("session") or {}
    return session if isinstance(session, dict) else {}


def schedule_agent_reload(request: "Request", agent_id: str) -> None:
    """Schedule an agent reload in background (non-blocking).

    This is a common pattern used across multiple endpoints to reload
    agent configuration after making changes. The reload happens
    asynchronously without blocking the API response.

    IMPORTANT: This function extracts manager and agent_id from the
    request context before creating the background task, to avoid
    accessing request/workspace objects after their lifecycle ends.

    Args:
        request: FastAPI request object (must have multi_agent_manager)
        agent_id: Agent ID to reload

    Example:
        >>> from coapis.app.utils import schedule_agent_reload
        >>> save_agent_config(workspace.agent_id, agent_config)
        >>> schedule_agent_reload(request, workspace.agent_id)
    """
    # Extract manager before creating background task (defensive)
    manager: "MultiAgentManager" = getattr(
        request.app.state,
        "multi_agent_manager",
        None,
    )

    if manager is None:
        logger.warning(
            f"Cannot schedule agent reload for '{agent_id}': "
            "MultiAgentManager not initialized in app state",
        )
        return

    async def reload_in_background():
        try:
            await manager.reload_agent(agent_id)
        except Exception as e:
            logger.warning(
                f"Background reload failed for agent '{agent_id}': {e}",
                exc_info=True,
            )

    asyncio.create_task(reload_in_background())
