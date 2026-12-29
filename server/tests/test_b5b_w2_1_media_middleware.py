"""W2.1b: MediaGuardMiddleware 行为测试（on_reasoning 两层媒体语义）.

用假 agent（录制调用）+ 假事件流驱动，锁死与老 ``_reasoning`` 覆写同构的
语义：主动层（formatter 开关 / 破坏性剥除）、被动层（媒体错误→剥除→重试
一次→缓存回写）、非媒体错误直通、重试再失败外抛、finally 复位开关。
asyncio_mode=auto（pyproject），async 测试无需标记。
"""
from types import SimpleNamespace

import pytest

from coapis.agents import native_agent
from coapis.agents.media_layer import CoApisMediaMixin
from coapis.agents.native_agent import MediaGuardMiddleware


class _MediaErr(Exception):
    """带 status_code=400 的媒体类错误（分类器判 True）."""

    def __init__(self, msg="bad request: image not supported"):
        super().__init__(msg)
        self.status_code = 400


class _FakeAgent:
    """镜像 CoApisMediaMixin 方法名的录制假件（分类器用真实现）."""

    _is_bad_request_or_media_error = staticmethod(
        CoApisMediaMixin._is_bad_request_or_media_error,
    )

    def __init__(self, rejects=False, has_formatter=True, strip_n=2,
                 model_key="mk1"):
        self._rejects = rejects
        self.formatter = object() if has_formatter else None
        self.strip_n = strip_n
        self._model_key = model_key
        self.toggles = []
        self.proactive_calls = 0
        self.strip_calls = 0

    def _model_rejects_media(self):
        return self._rejects

    def _uses_request_time_media_normalization(self):
        return self.formatter is not None

    def _set_formatter_media_strip(self, enabled):
        self.toggles.append(bool(enabled))

    def _proactive_strip_media_blocks(self):
        self.proactive_calls += 1
        return self.strip_n

    def _strip_media_blocks_from_memory(self):
        self.strip_calls += 1
        return self.strip_n

    def _get_model_key(self):
        return self._model_key


class _BareAgent:
    """未挂媒体 mixin 的 agent（守卫应直通，不假定能力）."""


class _StreamFactory:
    """next_handler 假件：每次调用返回一条新事件流（可注入失败）."""

    def __init__(self, *plans):
        # plan: (events, exc) — exc 非 None 则在产出 fail_after 个事件后抛
        self.plans = list(plans)
        self.calls = 0

    def __call__(self):
        idx = min(self.calls, len(self.plans) - 1)
        self.calls += 1
        events, exc = self.plans[idx]

        async def gen():
            for ev in events:
                yield ev
            if exc is not None:
                raise exc

        return gen()


@pytest.fixture(autouse=True)
def _patch_globals(monkeypatch):
    """默认：多模态支持 + 缓存假件（录制 learn）."""
    state = SimpleNamespace(supports_mm=True, learned=[])

    monkeypatch.setattr(
        native_agent, "get_active_model_supports_multimodal",
        lambda: state.supports_mm,
    )

    def _fake_cache():
        class _C:
            def learn(_self, key, cap, value):
                state.learned.append((key, cap, value))
        return _C()

    monkeypatch.setattr(native_agent, "get_capability_cache", _fake_cache)
    return state


async def _collect(agen):
    return [ev async for ev in agen]


# ----------------------------------------------------------------------
# 直通与主动层
# ----------------------------------------------------------------------

class TestProactive:
    async def test_passthrough_when_model_supports_media(self, _patch_globals):
        agent = _FakeAgent(rejects=False)
        nh = _StreamFactory(([ "e1", "e2" ], None))
        out = await _collect(
            MediaGuardMiddleware().on_reasoning(agent, {}, nh),
        )
        assert out == ["e1", "e2"]
        assert nh.calls == 1
        assert agent.toggles == []
        assert agent.proactive_calls == 0
        assert agent.strip_calls == 0

    async def test_formatter_path_toggles_around_call(self, _patch_globals):
        _patch_globals.supports_mm = False
        agent = _FakeAgent(has_formatter=True)
        nh = _StreamFactory((["e1"], None))
        out = await _collect(
            MediaGuardMiddleware().on_reasoning(agent, {}, nh),
        )
        assert out == ["e1"]
        assert agent.toggles == [True, False]  # 置位 + finally 复位
        assert agent.proactive_calls == 0
        assert agent.strip_calls == 0

    async def test_destructive_path_when_no_formatter(self, _patch_globals):
        _patch_globals.supports_mm = False
        agent = _FakeAgent(has_formatter=False, strip_n=3)
        nh = _StreamFactory((["e1"], None))
        out = await _collect(
            MediaGuardMiddleware().on_reasoning(agent, {}, nh),
        )
        assert out == ["e1"]
        assert agent.proactive_calls == 1
        assert agent.toggles == []

    async def test_rejects_media_cache_flag_triggers_strip(
        self, _patch_globals,
    ):
        # 能力标支持多模态，但缓存学过 rejects_media → 仍主动剥
        agent = _FakeAgent(rejects=True, has_formatter=True)
        nh = _StreamFactory((["e1"], None))
        await _collect(MediaGuardMiddleware().on_reasoning(agent, {}, nh))
        assert agent.toggles == [True, False]

    async def test_bare_agent_passthrough(self, _patch_globals):
        nh = _StreamFactory((["e1"], None))
        out = await _collect(
            MediaGuardMiddleware().on_reasoning(_BareAgent(), {}, nh),
        )
        assert out == ["e1"]
        assert nh.calls == 1


# ----------------------------------------------------------------------
# 被动层：错误分类 → 剥除 → 重试一次 → 缓存回写
# ----------------------------------------------------------------------

class TestPassive:
    async def test_non_media_error_propagates_without_retry(
        self, _patch_globals,
    ):
        agent = _FakeAgent(has_formatter=False)
        nh = _StreamFactory((["e1"], ValueError("boom")))
        with pytest.raises(ValueError):
            await _collect(MediaGuardMiddleware().on_reasoning(agent, {}, nh))
        assert nh.calls == 1
        assert agent.strip_calls == 0
        assert _patch_globals.learned == []

    async def test_formatter_path_retries_and_learns(self, _patch_globals):
        agent = _FakeAgent(has_formatter=True, model_key="mk1")
        nh = _StreamFactory(
            (["e1"], _MediaErr()),   # 第一次：产出后抛媒体错误
            (["e2"], None),          # 重试：成功
        )
        out = await _collect(MediaGuardMiddleware().on_reasoning(agent, {}, nh))
        assert out == ["e1", "e2"]  # 老路径同构：整体重跑，事件重发
        assert nh.calls == 2
        assert _patch_globals.learned == [("mk1", "rejects_media", True)]
        assert agent.toggles[-1] is False  # finally 复位
        assert agent.strip_calls == 0  # formatter 路径不做破坏性剥除

    async def test_destructive_path_strips_then_retries(self, _patch_globals):
        agent = _FakeAgent(has_formatter=False, strip_n=2, model_key="mk2")
        nh = _StreamFactory(([], _MediaErr()), (["e2"], None))
        out = await _collect(MediaGuardMiddleware().on_reasoning(agent, {}, nh))
        assert out == ["e2"]
        assert nh.calls == 2
        assert agent.strip_calls == 1
        assert _patch_globals.learned == [("mk2", "rejects_media", True)]

    async def test_destructive_path_nothing_stripped_reraises(
        self, _patch_globals,
    ):
        agent = _FakeAgent(has_formatter=False, strip_n=0)
        nh = _StreamFactory(([], _MediaErr()), (["e2"], None))
        with pytest.raises(_MediaErr):
            await _collect(MediaGuardMiddleware().on_reasoning(agent, {}, nh))
        assert nh.calls == 1  # 不重试
        assert _patch_globals.learned == []

    async def test_retry_failure_propagates(self, _patch_globals):
        agent = _FakeAgent(has_formatter=False, strip_n=1)
        nh = _StreamFactory(([], _MediaErr()), ([], _MediaErr("video bad")))
        with pytest.raises(_MediaErr):
            await _collect(MediaGuardMiddleware().on_reasoning(agent, {}, nh))
        assert nh.calls == 2  # 只重试一次

    async def test_no_model_key_no_learn(self, _patch_globals):
        agent = _FakeAgent(has_formatter=False, strip_n=1, model_key=None)
        nh = _StreamFactory(([], _MediaErr()), (["e2"], None))
        out = await _collect(MediaGuardMiddleware().on_reasoning(agent, {}, nh))
        assert out == ["e2"]
        assert _patch_globals.learned == []

    async def test_keyword_media_error_detected_without_status(
        self, _patch_globals,
    ):
        # 无 status_code，仅关键字（image）也要走被动层
        agent = _FakeAgent(has_formatter=False, strip_n=1, model_key=None)
        nh = _StreamFactory(
            ([], Exception("payload contains image block")),
            (["e2"], None),
        )
        out = await _collect(MediaGuardMiddleware().on_reasoning(agent, {}, nh))
        assert out == ["e2"]
        assert nh.calls == 2


class TestWiring:
    def test_middleware_claims_reasoning_hook_only(self):
        mw = MediaGuardMiddleware()
        assert mw.is_implemented("on_reasoning") is True
        assert mw.is_implemented("on_model_call") is False

    def test_native_class_wires_middleware(self):
        import inspect as _inspect

        from coapis.agents.native_agent import CoApisAgentNative
        src = _inspect.getsource(CoApisAgentNative.__init__)
        assert "MediaGuardMiddleware()" in src
        # 挂接次序：媒体守卫在块归一之后 append → 推理链最外层
        assert src.index("_BlockNormalizeMiddleware()]") < src.index(
            "MediaGuardMiddleware()",
        )
        # formatter 暴露为实例属性（request-time strip 路径依赖）
        assert "self.formatter = formatter" in src