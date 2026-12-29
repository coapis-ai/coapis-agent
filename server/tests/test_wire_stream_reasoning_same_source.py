"""Same-source reasoning memory locks (2026-12-29 audit phase-2 #10h / P3-16).

Baseline: ``local_truncate_reasoning_memory`` stored only
``element["thinking"]`` while the delta read fell back to ``thinking or
text``.  A cumulative snapshot carried in ``text`` saved "" → removeprefix
no-op → every snapshot re-emitted in full → frontend append-merge doubled the
reasoning text per snapshot.

Frames go through the Msg track with a stable message id (cumulative upstream
snapshots of ONE reasoning segment), matching real pump behaviour.
"""
import pytest

from coapis.app.runner.wire_stream import adapt_stream_to_wire_events
from coapis.compat import Msg


async def _content_texts(snaps, field):
    async def src():
        for s in snaps:
            yield Msg(
                name="assistant",
                role="assistant",
                id="r1",
                content=[{"type": "thinking", field: s}],
            )

    events = [e async for e in adapt_stream_to_wire_events(src())]
    return [
        e.text for e in events
        if e.object == "content" and getattr(e, "text", None)
    ]


async def test_text_carried_reasoning_deltas_not_repeated():
    texts = await _content_texts(["AB", "ABCD"], "text")
    assert texts, "reasoning 块不得 0 帧"
    assert "ABCD" not in texts, "累积快照不得整体重发（旧 no-op 症状）"
    assert "".join(texts) == "ABCD"


async def test_thinking_field_still_incremental():
    texts = await _content_texts(["AB", "ABCD"], "thinking")
    assert "".join(texts) == "ABCD"
    assert "ABCD" not in texts


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))