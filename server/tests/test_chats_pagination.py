"""Regression locks for chat-history pagination (2026-12-29 audit P1-0).

Baseline evidence for the old bug: ``GET /chats/{id}?before=<id>`` raised
``AttributeError: 'Message' object has no attribute 'get'`` (chats.py used
dict access on pydantic Message models) — verified in the dev container on
2026-12-29.  The rebuilt cursor is a stable ordinal; ids are legacy-only and
matched via attribute access.
"""
from types import SimpleNamespace

import pytest

from coapis.app.routers.chats import _paginate_history


def _msgs(n, prefix="m"):
    return [SimpleNamespace(id=f"{prefix}{i}") for i in range(n)]


class _NoGetObj:
    """Message-like object WITHOUT .get — the old code crashed on these."""

    def __init__(self, oid):
        self.id = oid


def test_no_cursor_returns_newest_page_with_cursor():
    page, has_more, cur = _paginate_history(_msgs(12), None, 5)
    assert [m.id for m in page] == ["m7", "m8", "m9", "m10", "m11"]
    assert has_more is True
    assert cur == 7


def test_ordinal_cursor_pages_backwards():
    page, has_more, cur = _paginate_history(_msgs(12), "7", 5)
    assert [m.id for m in page] == ["m2", "m3", "m4", "m5", "m6"]
    assert has_more is True
    assert cur == 2


def test_cursor_reaching_start_clears_has_more():
    page, has_more, cur = _paginate_history(_msgs(12), "2", 5)
    assert [m.id for m in page] == ["m0", "m1"]
    assert has_more is False
    assert cur is None


def test_cursor_zero_returns_empty_page():
    page, has_more, cur = _paginate_history(_msgs(12), "0", 5)
    assert page == []
    assert has_more is False
    assert cur is None


def test_total_within_limit_has_no_more():
    page, has_more, cur = _paginate_history(_msgs(3), None, 5)
    assert [m.id for m in page] == ["m0", "m1", "m2"]
    assert has_more is False
    assert cur is None


def test_legacy_id_cursor_uses_attribute_access():
    msgs = _msgs(4)
    page, has_more, cur = _paginate_history(msgs, "m3", 5)
    # window [0, 3) -> reaches start -> no more pages
    assert [m.id for m in page] == ["m0", "m1", "m2"]
    assert has_more is False
    assert cur is None


def test_unknown_id_cursor_falls_back_to_newest_page():
    page, has_more, cur = _paginate_history(_msgs(12), "nope", 5)
    assert [m.id for m in page] == ["m7", "m8", "m9", "m10", "m11"]
    assert has_more is True
    assert cur == 7


def test_before_beyond_total_is_clamped():
    page, has_more, cur = _paginate_history(_msgs(12), "99", 5)
    assert len(page) == 5
    assert has_more is True
    assert cur == 7


def test_works_without_dict_get_on_objects():
    # Old inline code called m.get("id") -> AttributeError on these objects.
    objs = [_NoGetObj(f"x{i}") for i in range(8)]
    page, has_more, cur = _paginate_history(objs, "5", 3)
    assert [o.id for o in page] == ["x2", "x3", "x4"]
    assert has_more is True
    assert cur == 2


def test_empty_history():
    page, has_more, cur = _paginate_history([], None, 5)
    assert page == []
    assert has_more is False
    assert cur is None


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))