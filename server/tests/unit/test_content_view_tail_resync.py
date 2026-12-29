"""B6 孤儿源头断根锁：_ContentView 尾消息补块重同步（2026-12-23）。

病根：2.x 原生 append_context 把 tool_result 追加进**已有**尾部消息
（不新增条目），视图元素却是一次性快照 → 会话持久化丢 tool_result →
恢复后孤儿 tool_use（12 孤儿实锤）→ 旧版 sanitize 整链删光死循环。

修复：_sync_in 检测"尾消息 id 相同而内容长度不同"即重拷尾部。
"""
from __future__ import annotations

import pytest

from coapis.agents.native_runner_compat import _ContentView, _block_len


class _FakeMsg:
    """最小 Msg 替身：id + content 可变。"""

    def __init__(self, mid: str, content):
        self.id = mid
        self.content = content
        self.role = "assistant"
        self.name = "assistant"


class _FakeBridge:
    def __init__(self, ctx):
        self._ctx = ctx

    def _context_list(self):
        return self._ctx


def _sync_view(ctx_items):
    """构造 bridge+view；to_compat_msg 对本测试的纯 dict/text 内容原样透传。"""
    bridge = _FakeBridge(ctx_items)
    return _ContentView(bridge, bridge._context_list())


class TestTailBlockResync:
    def test_appended_block_visible_after_sync(self):
        """context 尾消息追加 tool_result 块 → 视图读取可见（断根主锁）。"""
        tail = _FakeMsg("m1", [{"type": "text", "text": "hi"}])
        ctx = [tail]
        view = _sync_view(ctx)
        assert len(view) == 1
        # 模拟 append_context 往同一条消息追加 tool_result
        tail.content.append({"type": "tool_result", "id": "r1"})
        # 触发任意读操作（__len__ 会 _sync_in）
        assert len(view) == 1
        # 视图尾部必须看到追加后的块（修复前：停留在 1 块的旧快照）
        view_msg = view[0][0]
        assert _block_len(view_msg) == 2

    def test_stable_context_keeps_snapshot_object(self):
        """context 无变化时不重拷（同一对象，零开销）。"""
        tail = _FakeMsg("m1", [{"type": "text", "text": "hi"}])
        ctx = [tail]
        view = _sync_view(ctx)
        first = view[0][0]
        assert len(view) == 1
        assert view[0][0] is first  # 未重拷

    def test_marks_preserved_on_resync(self):
        """重拷尾部必须保留 marks。"""
        tail = _FakeMsg("m1", [{"type": "text", "text": "a"}])
        ctx = [tail]
        view = _sync_view(ctx)
        # 人为塞 marks
        view[0] = (view[0][0], ["mark-x"])
        tail.content.append({"type": "tool_result", "id": "r1"})
        assert len(view) == 1
        assert view[0][1] == ["mark-x"]
        assert _block_len(view[0][0]) == 2

    def test_different_id_no_resync(self):
        """尾消息 id 不同（view 与 context 已错位）不误拷。"""
        old = _FakeMsg("old", [{"type": "text", "text": "a"}])
        ctx = [old]
        view = _sync_view(ctx)
        view_msg_before = view[0][0]
        # context 尾换成另一条消息但长度相同 → id 不同不触发重拷
        ctx[0] = _FakeMsg("new", [{"type": "text", "text": "bb"}])
        assert len(view) == 1
        assert view[0][0] is view_msg_before

    def test_growth_path_still_works(self):
        """context 变长走原追加路径（回归保护）。"""
        ctx = [_FakeMsg("m1", "hello")]
        view = _sync_view(ctx)
        assert len(view) == 1
        ctx.append(_FakeMsg("m2", "world"))
        assert len(view) == 2

    def test_truncate_path_still_works(self):
        """context 变短走原截尾路径（回归保护）。"""
        ctx = [_FakeMsg("m1", "a"), _FakeMsg("m2", "b")]
        view = _sync_view(ctx)
        assert len(view) == 2
        del ctx[1]
        assert len(view) == 1


class TestBlockLen:
    def test_list_str_none(self):
        assert _block_len(_FakeMsg("x", [1, 2, 3])) == 3
        assert _block_len(_FakeMsg("x", "text")) == 1
        assert _block_len(_FakeMsg("x", None)) == 0