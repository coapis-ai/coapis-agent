"""compat.Msg 构造写法兼容性（v1 位置写法在 2.x 必须照样可用）。"""
import agentscope
import pytest

from coapis.compat import Msg

IS_V1 = agentscope.__version__.startswith("1.")


def test_positional_v1_style():
    msg = Msg("user", "你好", "user")
    assert msg.name == "user"
    assert msg.role == "user"
    assert msg.get_text_content() == "你好"


def test_keyword_style_same_result():
    a = Msg("assistant", "第一段", "assistant").get_text_content()
    b = Msg(name="assistant", content="第一段", role="assistant").get_text_content()
    assert a == b == "第一段"


def test_content_list_passthrough():
    msg = Msg(
        "assistant",
        [{"type": "text", "text": "块1"}],
        "assistant",
    )
    assert msg.get_text_content() == "块1"


def test_v1_tolerant_extra_positional():
    """v1 实测对多余位置参数宽容（第六位是 invocation_id），2.x 侧不得更严。"""
    msg = Msg("a", "b", "user", {}, "2026", "inv-1")
    assert msg.name == "a" and msg.role == "user"
    assert msg.get_text_content() == "b"


def test_keyword_wins_over_positional():
    msg = Msg("user", "你好", role="assistant")
    assert msg.role == "assistant"
    assert msg.get_text_content() == "你好"


@pytest.mark.skipif(IS_V1, reason="v1 真品自带 timestamp 字段，无需映射")
def test_timestamp_maps_to_created_at_v2():
    msg = Msg("user", "hi", "user", timestamp="2026-12-01T00:00:00")
    assert msg.created_at == "2026-12-01T00:00:00"
