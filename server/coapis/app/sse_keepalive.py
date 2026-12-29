"""SSE keep-alive heartbeat shared across streaming endpoints (wave-2 W2-1).

Origin: ``app/runner/agent_router._sse_with_heartbeat`` (audit #14 fix).
That fix wrapped only ``/agent/process``; wave-2 audit found the web main
chat stream (``routers/console.py`` event_generator) and the OpenAI-compatible
chat translation (``coapis_api/chat._translate_sse``) still exposed to the
nginx 300s read timeout.  This module hosts the pump once so every endpoint
can wrap its stream the same way.

Constraint (wave-2 W2-2): keep-alive frames are inserted at the SSE boundary,
i.e. OUTSIDE the wire_stream state machine (``runner/contract.py``); frames
without an id would otherwise be promoted to a new segment and reset the
in-flight accumulation (``wire_stream.py`` msg.id grouping).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any, AsyncIterator, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

__all__ = [
    "heartbeat_seconds",
    "heartbeat_payload",
    "heartbeat_sse_line",
    "aiter_with_keepalive",
]


def heartbeat_seconds() -> float:
    """Seconds between keep-alive frames while a stream is silent (0 disables)."""
    try:
        raw = os.getenv("COAPIS_SSE_HEARTBEAT_SECONDS", "15")
        value = float(raw)
    except (TypeError, ValueError):
        value = 15.0
    return value if value > 0 else 15.0


def heartbeat_payload() -> dict:
    """Frame shape the client digests with zero changes.

    Same shape ``response_parser`` already produces for cross-session filter
    frames (``client/src/AgentRuntime/responseParser.ts``), so both the SDK
    Builder and the session API mapping skip it without new client logic.
    """
    return {"object": "message", "type": "heartbeat", "status": "completed"}


def heartbeat_sse_line() -> str:
    """Pre-packed ``data:`` line for endpoints that yield raw SSE strings."""
    return f"data: {json.dumps(heartbeat_payload(), ensure_ascii=False)}\n\n"


async def aiter_with_keepalive(
    source: AsyncIterator[Any],
    keepalive_factory: Callable[[], Any],
    seconds: Optional[float] = None,
) -> AsyncIterator[Any]:
    """Yield *source* items, injecting a keep-alive item whenever the source
    stays silent for *seconds*.

    ``seconds <= 0`` disables keep-alive (source passed through).  The source
    is pumped into a queue so cancellation / early consumer break never leaks
    the task; a source exception surfaces to the consumer after the pump
    ends (same semantics as the original inline implementation).
    """
    interval = heartbeat_seconds() if seconds is None else seconds
    if interval <= 0:
        async for item in source:
            yield item
        return

    queue: asyncio.Queue = asyncio.Queue()
    _SENTINEL = object()

    async def _pump() -> None:
        try:
            async for item in source:
                await queue.put(item)
        except Exception as exc:  # noqa: BLE001 - surfaced to consumer below
            await queue.put(exc)
        finally:
            await queue.put(_SENTINEL)

    task = asyncio.create_task(_pump())
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=interval)
            except asyncio.TimeoutError:
                yield keepalive_factory()
                continue
            if item is _SENTINEL:
                return
            if isinstance(item, BaseException):
                raise item
            yield item
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - pump failure already surfaced
                pass


async def aiter_with_keepalive_maybe(
    source: AsyncIterator[Any],
    keepalive_factory: Optional[Callable[[], Awaitable[Any]]],
    seconds: Optional[float] = None,
) -> AsyncIterator[Any]:
    """Async-keepalive-factory variant kept for future callers (unused yet)."""
    if keepalive_factory is None:
        async for item in source:
            yield item
        return
    async for item in aiter_with_keepalive(source, keepalive_factory, seconds):
        yield item