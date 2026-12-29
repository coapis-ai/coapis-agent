"""W2.1a/b: CoApisMediaMixin 搬移语义 + native 2.x 剥离覆写测试.

锁三件事：
1. 搬移后 v1 语义不变（剥除算法/错误分类/缓存判定/formatter 开关）；
2. 旧类经 MRO 装配（不在 ``__dict__`` 但 ``hasattr`` 为真，防回归成重复定义）；
3. ``CoApisAgentNative._strip_media_blocks_from_memory`` 覆写用真实 2.x
   pydantic 块（Msg/DataBlock/ToolResultBlock/HintBlock/TextBlock）验证，
   含嵌套剥除、占位符、dict 形态兼容。
"""
from types import SimpleNamespace

import pytest
from agentscope.message import (
    DataBlock,
    HintBlock,
    Msg,
    TextBlock,
    ToolResultBlock,
    URLSource,
)

from coapis.agents.media_layer import CoApisMediaMixin
from coapis.constant import MEDIA_UNSUPPORTED_PLACEHOLDER
from coapis.providers.model_capability_cache import get_capability_cache

MOVED_NAMES = [
    "_MEDIA_BLOCK_TYPES",
    "_get_model_key",
    "_model_rejects_media",
    "_proactive_strip_media_blocks",
    "_uses_request_time_media_normalization",
    "_set_formatter_media_strip",
    "_is_bad_request_or_media_error",
    "_strip_media_blocks_from_memory",
]


class _DummyAgent(CoApisMediaMixin):
    """最小装配：v1 memory 为 (msg, marks) 元组列表."""

    def __init__(self, memory_content=None, formatter=None, model=None):
        self.memory = SimpleNamespace(content=memory_content or [])
        self.formatter = formatter
        self.model = model


def _msg(content):
    return SimpleNamespace(content=content)


def _img():
    return {"type": "image", "url": "http://x/y.png"}


def _text(t="hi"):
    return {"type": "text", "text": t}


# ----------------------------------------------------------------------
# 1. 搬移后 v1 语义不变
# ----------------------------------------------------------------------

class TestV1StripSemantics:
    def test_strips_top_level_media_blocks(self):
        m = _msg([_img(), _text()])
        agent = _DummyAgent([(m, None)])
        assert agent._strip_media_blocks_from_memory() == 1
        assert m.content == [_text()]

    def test_strips_all_v1_media_types(self):
        blocks = [{"type": "image"}, {"type": "audio"}, {"type": "video"},
                  _text()]
        m = _msg(blocks)
        agent = _DummyAgent([(m, None)])
        assert agent._strip_media_blocks_from_memory() == 3
        assert m.content == [_text()]

    def test_nested_tool_result_output_stripped(self):
        tr = {"type": "tool_result", "output": [_text("t"), _img()]}
        m = _msg([tr])
        agent = _DummyAgent([(m, None)])
        assert agent._strip_media_blocks_from_memory() == 1
        assert tr["output"] == [_text("t")]

    def test_empty_tool_result_output_gets_placeholder(self):
        tr = {"type": "tool_result", "output": [_img()]}
        m = _msg([tr])
        agent = _DummyAgent([(m, None)])
        assert agent._strip_media_blocks_from_memory() == 1
        assert tr["output"] == MEDIA_UNSUPPORTED_PLACEHOLDER

    def test_emptied_message_content_gets_placeholder_text(self):
        m = _msg([_img()])
        agent = _DummyAgent([(m, None)])
        assert agent._strip_media_blocks_from_memory() == 1
        assert m.content == [{"type": "text",
                              "text": MEDIA_UNSUPPORTED_PLACEHOLDER}]

    def test_non_list_content_skipped(self):
        m = _msg("plain string content")
        agent = _DummyAgent([(m, None)])
        assert agent._strip_media_blocks_from_memory() == 0
        assert m.content == "plain string content"

    def test_string_tool_result_output_untouched(self):
        tr = {"type": "tool_result", "output": "raw text"}
        m = _msg([tr])
        agent = _DummyAgent([(m, None)])
        assert agent._strip_media_blocks_from_memory() == 0
        assert tr["output"] == "raw text"

    def test_proactive_delegates_to_strip(self):
        m = _msg([_img()])
        agent = _DummyAgent([(m, None)])
        assert agent._proactive_strip_media_blocks() == 1
        assert m.content == [{"type": "text",
                              "text": MEDIA_UNSUPPORTED_PLACEHOLDER}]


class TestErrorClassifier:
    @pytest.mark.parametrize("exc,expected", [
        (SimpleNamespace(status_code=400), True),
        (Exception("image_url param missing"), True),
        (Exception("vision capability required"), True),
        (Exception("multimodal input rejected"), True),
        (Exception("audio format wrong"), True),
        (SimpleNamespace(status_code=500), False),
        (ValueError("rate limit exceeded"), False),
    ])
    def test_classifier(self, exc, expected):
        assert CoApisMediaMixin._is_bad_request_or_media_error(exc) is expected


class TestCapabilityAndFormatter:
    def test_get_model_key_variants(self):
        assert _DummyAgent()._get_model_key() is None
        assert _DummyAgent(model=SimpleNamespace())._get_model_key() is None
        agent = _DummyAgent(model=SimpleNamespace(model_key="k9"))
        assert agent._get_model_key() == "k9"

    def test_model_rejects_media_cache_roundtrip(self):
        cache = get_capability_cache()
        key = "w21-unit-test-model"
        cache.clear(key)
        try:
            agent = _DummyAgent(model=SimpleNamespace(model_key=key))
            assert agent._model_rejects_media() is False
            cache.learn(key, "rejects_media", True)
            assert agent._model_rejects_media() is True
        finally:
            cache.clear(key)

    def test_formatter_toggle(self):
        fmt = SimpleNamespace()
        agent = _DummyAgent(formatter=fmt)
        assert agent._uses_request_time_media_normalization() is True
        agent._set_formatter_media_strip(True)
        assert fmt._coapis_force_strip_media is True
        agent._set_formatter_media_strip(False)
        assert fmt._coapis_force_strip_media is False

    def test_formatter_toggle_none_safe(self):
        agent = _DummyAgent(formatter=None)
        assert agent._uses_request_time_media_normalization() is False
        agent._set_formatter_media_strip(True)  # 不炸即过


# ----------------------------------------------------------------------
# 2. 搬移锁：旧类经 MRO 装配，不再自带定义
# ----------------------------------------------------------------------

class TestMoveLock:
    def test_symbols_moved_out_of_react_agent(self):
        from coapis.agents.react_agent import CoApisAgent
        for name in MOVED_NAMES:
            assert name not in CoApisAgent.__dict__, (
                f"{name} 仍定义在 CoApisAgent.__dict__（搬移回归）"
            )
            assert hasattr(CoApisAgent, name), f"{name} 丢失"
        assert CoApisAgent._MEDIA_BLOCK_TYPES == {"image", "audio", "video"}

    def test_media_layer_defines_all(self):
        for name in MOVED_NAMES:
            assert hasattr(CoApisMediaMixin, name), name

    def test_native_inherits_mixin_and_overrides_strip(self):
        from coapis.agents.native_agent import CoApisAgentNative
        assert issubclass(CoApisAgentNative, CoApisMediaMixin)
        assert "_strip_media_blocks_from_memory" in (
            CoApisAgentNative.__dict__
        )  # 2.x 覆写必须在子类
        for name in MOVED_NAMES:
            assert hasattr(CoApisAgentNative, name), name


# ----------------------------------------------------------------------
# 3. native 2.x 覆写：真实 pydantic 块
# ----------------------------------------------------------------------

def _data_block():
    return DataBlock(source=URLSource(
        url="http://x/y.png", media_type="image/png",
    ))


class TestNativeStrip2x:
    def test_strips_top_level_datablock(self):
        msg = Msg(name="user", role="user",
                  content=[_data_block(), TextBlock(text="hi")])
        n = _strip(msg_context=[msg])
        assert n == 1
        assert len(msg.content) == 1
        assert isinstance(msg.content[0], TextBlock)

    def test_nested_tool_result_output(self):
        tr = ToolResultBlock(id="t1", name="tool",
                             output=[_data_block(), TextBlock(text="t")])
        msg = Msg(name="assistant", role="assistant", content=[tr])
        n = _strip(msg_context=[msg])
        assert n == 1
        assert len(tr.output) == 1
        assert isinstance(tr.output[0], TextBlock)

    def test_nested_tool_result_emptied_gets_placeholder(self):
        tr = ToolResultBlock(id="t1", name="tool", output=[_data_block()])
        msg = Msg(name="assistant", role="assistant", content=[tr])
        n = _strip(msg_context=[msg])
        assert n == 1
        assert tr.output == MEDIA_UNSUPPORTED_PLACEHOLDER

    def test_nested_hint_stripped(self):
        hb = HintBlock(hint=[_data_block(), TextBlock(text="t")])
        msg = Msg(name="assistant", role="assistant", content=[hb])
        n = _strip(msg_context=[msg])
        assert n == 1
        assert len(hb.hint) == 1

    def test_emptied_hint_gets_placeholder(self):
        hb = HintBlock(hint=[_data_block()])
        msg = Msg(name="assistant", role="assistant", content=[hb])
        n = _strip(msg_context=[msg])
        assert n == 1
        assert hb.hint == MEDIA_UNSUPPORTED_PLACEHOLDER

    def test_emptied_content_gets_textblock_placeholder(self):
        msg = Msg(name="user", role="user", content=[_data_block()])
        n = _strip(msg_context=[msg])
        assert n == 1
        assert len(msg.content) == 1
        assert isinstance(msg.content[0], TextBlock)
        assert msg.content[0].text == MEDIA_UNSUPPORTED_PLACEHOLDER

    def test_dict_blocks_compat(self):
        """compat dict 块混入 native 上下文也要剥（双形态兼容）."""
        msg = Msg(name="user", role="user",
                  content=[TextBlock(text="keep")])
        msg.content = [{"type": "image", "url": "u"},
                       {"type": "text", "text": "t"}]
        n = _strip(msg_context=[msg])
        assert n == 1
        # 只断言块类型序列：compat 尺子在场时 setattr 归一会给 dict 块
        # 补 id/created_at 字段，全等断言会把尺子行为误判成剥离缺陷。
        assert [b.get("type") for b in msg.content] == ["text"]

    def test_empty_and_missing_state(self):
        assert _strip(msg_context=[]) == 0
        assert _strip(msg_context=None) == 0
        fake = SimpleNamespace(state=None,
                               _MEDIA_BLOCK_TYPES={"image"})
        from coapis.agents.native_agent import CoApisAgentNative
        assert CoApisAgentNative._strip_media_blocks_from_memory(fake) == 0

    def test_non_list_content_skipped(self):
        msg = Msg(name="user", role="user", content=[TextBlock(text="a")])
        msg.content = "not a list"
        assert _strip(msg_context=[msg]) == 0


def _strip(msg_context):
    """未绑定调用 native 覆写（假 self 只带 state + 常数）."""
    from coapis.agents.native_agent import CoApisAgentNative
    fake = SimpleNamespace(
        state=SimpleNamespace(context=msg_context),
        _MEDIA_BLOCK_TYPES={"image", "audio", "video"},
        _strip_nested_media=CoApisAgentNative._strip_nested_media,
    )
    return CoApisAgentNative._strip_media_blocks_from_memory(fake)