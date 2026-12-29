"""用量计量流包装的协议兼容性回归测试。

背景：providers 兼容层（coapis/providers/openai_chat_model_compat.py 的
_SanitizedStream）以 ``async with stream as it:`` 拿到流后再用 ``it.__anext__()``
驱动。而 token_usage 的计量包装 _MeteredStream 早先只实现了 ``__aiter__``，
导致所有走计量的流式调用直接抛

    '_MeteredStream' object has no attribute '__aenter__'

知识条目抽取正是被它挡住的（表现为"抽取永远返回 0 条"）。
本测试锁死这条协议，防止再次退化。
"""
import sys
from pathlib import Path

import pytest

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from coapis.token_usage import recorder  # noqa: E402
from coapis.token_usage.recorder import _MeteredStream  # noqa: E402


class _FakeChunk:
    def __init__(self, text):
        self.text = text


class _FakeStream:
    """模拟 openai AsyncStream：支持 __anext__ 与 __aexit__。"""

    def __init__(self, chunks):
        self._chunks = list(chunks)
        self._pos = 0
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._pos >= len(self._chunks):
            raise StopAsyncIteration
        chunk = self._chunks[self._pos]
        self._pos += 1
        return chunk

    async def __aexit__(self, exc_type, exc, tb):
        self.closed = True
        return False


def _meta():
    # _MeteredStream 收的是「返回 dict 的可调用对象」
    return lambda: {"model": "test-model", "source": "unit"}


def _wrap(chunks, monkeypatch, sink=None):
    """构造被计量的流；默认把记账打桩成 no-op，避免碰数据库。"""
    if sink is None:
        monkeypatch.setattr(recorder, "record_llm_usage", lambda **kw: None)
    inner = _FakeStream(chunks)
    return inner, _MeteredStream(inner, _meta(), "test-model")


async def test_metered_stream_supports_async_with(monkeypatch):
    """兼容层用 async with 取迭代器；缺 __aenter__ 会直接报错。"""
    inner, wrapped = _wrap([_FakeChunk("a"), _FakeChunk("b")], monkeypatch)
    assert hasattr(wrapped, "__aenter__"), "计量包装必须支持 async with"

    got = []
    async with wrapped as it:  # 照 _SanitizedStream 的用法驱动
        assert hasattr(it, "__anext__"), "__aenter__ 必须返回可 __anext__ 的对象"
        while True:
            try:
                chunk = await it.__anext__()
            except StopAsyncIteration:
                break
            got.append(chunk.text)

    assert got == ["a", "b"], "块必须原样按序透传"


async def test_usage_recorded_exactly_once(monkeypatch):
    """``_iterate`` 的 finally 与 ``__aexit__`` 都会收尾，``_finish`` 必须幂等。"""
    calls = []
    monkeypatch.setattr(recorder, "record_llm_usage", lambda **kw: calls.append(kw))
    inner, wrapped = _wrap([_FakeChunk("x")], monkeypatch, sink=calls)

    async with wrapped as it:
        while True:
            try:
                await it.__anext__()
            except StopAsyncIteration:
                break

    assert len(calls) == 1, f"用量应只记一次，实际 {len(calls)} 次"


async def test_aexit_closes_inner_stream(monkeypatch):
    """退出时必须关闭底层流，否则连接泄漏。"""
    inner, wrapped = _wrap([_FakeChunk("x")], monkeypatch)
    async with wrapped:
        pass
    assert inner.closed is True


async def test_interrupted_stream_still_records(monkeypatch):
    """中途异常也要记账（下游可能只读了半截就抛错）。"""
    calls = []
    monkeypatch.setattr(recorder, "record_llm_usage", lambda **kw: calls.append(kw))
    inner, wrapped = _wrap([_FakeChunk("x")], monkeypatch, sink=calls)

    with pytest.raises(RuntimeError):
        async with wrapped as it:
            await it.__anext__()
            raise RuntimeError("下游炸了")

    assert len(calls) == 1
