"""Explicit-signal locks for duplicate submission (2026-12-29 audit #9).

Baseline: a second submission during an active run was silently merged into
the old SSE stream by ``attach_or_start`` (started=False) *after* the user
message had already been pre-persisted → ghost message in session memory and
no feedback to the client.
"""
import asyncio
from pathlib import Path

import pytest

from coapis.app.runner.task_tracker import TaskTracker

CONSOLE_SRC = (
    Path(__file__).resolve().parents[1]
    / "coapis" / "app" / "routers" / "console.py"
).read_text(encoding="utf-8")


def test_reject_frame_precedes_pre_persistence():
    i_attach = CONSOLE_SRC.index("queue, started = await tracker.attach_or_start(")
    i_reject = CONSOLE_SRC.index("active_run_in_progress")
    i_persist = CONSOLE_SRC.index("Pre-persist user message AFTER the started decision")
    assert i_attach < i_persist
    assert i_attach < i_reject < i_persist


def test_misleading_dedup_comment_removed():
    assert "_persist_chat_messages has dedup logic" not in CONSOLE_SRC


def test_reject_response_shape():
    assert '"merged_into_active_run": True' in CONSOLE_SRC
    assert '"queued": False' in CONSOLE_SRC


async def test_tracker_merge_returns_not_started():
    """Console's rejection hinges on started=False; lock that contract."""
    tracker = TaskTracker()
    release = asyncio.Event()

    async def slow_stream(payload):
        yield "data: hello\n\n"
        await release.wait()
        yield "data: bye\n\n"

    q1, new1 = await tracker.attach_or_start("k1", {}, slow_stream)
    q2, new2 = await tracker.attach_or_start("k1", {}, slow_stream)
    assert new1 is True
    assert new2 is False, "merged duplicate must report not-started"
    release.set()
    await tracker.wait_all_done(timeout=5)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))