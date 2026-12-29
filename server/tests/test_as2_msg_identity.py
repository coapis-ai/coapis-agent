"""消息身份尺子回归锁（agentscope 2.x 升级教训）。

背景事故：compat.Msg 是原生 Msg 的**子类**，``isinstance(原生实例, Msg)``
为 False，导致原生消息掉进 ``as_msg`` 的 ``str(obj)`` 兜底——正文被写成
对象 repr、role 伪造成 assistant，会话文件被写坏，严格 chat template
报 "No user query found in messages"，聊天无回复。

这些测试从反方向锁死：原生消息绝不允许被字符串化。
"""
import agentscope
import pytest

from coapis.compat import Msg, is_msg, promote_msg
from coapis.compat.msg import as_msg

IS_V2 = not agentscope.__version__.startswith("1.")
TEXT = "请只回复两个字：收到"


def _native_msg():
    """造一条 agentscope **原生** Msg（不是 compat 子类）。"""
    from agentscope.message import Msg as Native
    from agentscope.message import TextBlock

    return Native(
        name="admin",
        content=[TextBlock(type="text", text=TEXT)],
        role="user",
    )


@pytest.mark.skipif(not IS_V2, reason="双类并存只存在于 2.x")
def test_native_msg_is_not_compat_subclass():
    """前提事实：原生实例过不了 compat 子类的 isinstance（陷阱本体）。"""
    from agentscope.message import Msg as Native

    native = _native_msg()
    assert isinstance(native, Native)
    assert not isinstance(native, Msg)


@pytest.mark.skipif(not IS_V2, reason="双类并存只存在于 2.x")
def test_as_msg_keeps_native_identity():
    """原生 Msg 经 as_msg 后：role 与正文必须保真，绝不允许变 assistant。"""
    out = as_msg(_native_msg())
    assert out.role == "user", "role 被伪造 = 污染事故复发"
    assert out.name == "admin"
    assert out.get_text_content() == TEXT


@pytest.mark.skipif(not IS_V2, reason="双类并存只存在于 2.x")
def test_as_msg_never_leaks_object_repr():
    """正文里绝不能出现 repr 痕迹（role='..' / content= / timestamp=）。"""
    out = as_msg(_native_msg())
    text = out.get_text_content() or ""
    for token in ("role='", "content=", "timestamp=", "Msg("):
        assert token not in text, f"正文出现污染标记 {token!r}"


@pytest.mark.skipif(not IS_V2, reason="双类并存只存在于 2.x")
def test_as_msg_is_idempotent():
    """提升后的对象再喂一次，结果必须一致（不得二次包装）。"""
    once = as_msg(_native_msg())
    twice = as_msg(once)
    assert twice.role == once.role == "user"
    assert twice.get_text_content() == once.get_text_content() == TEXT


@pytest.mark.skipif(not IS_V2, reason="双类并存只存在于 2.x")
def test_is_msg_accepts_both_native_and_compat():
    """唯一尺子：原生与 compat 实例都必须被判为消息。"""
    native = _native_msg()
    compat = Msg(name="u", content="你好", role="user")
    assert is_msg(native) is True
    assert is_msg(compat) is True
    assert is_msg("字符串") is False
    assert is_msg(None) is False


@pytest.mark.skipif(not IS_V2, reason="双类并存只存在于 2.x")
def test_v1_bridge_isinstance_recognizes_native():
    """v1 内迁回环里的 isinstance(x, Msg) 走代理类，尺子必须同样认出原生实例。"""
    from coapis.compat._v1_impl._compat_message import Msg as BridgeMsg

    assert isinstance(_native_msg(), BridgeMsg)


@pytest.mark.skipif(not IS_V2, reason="双类并存只存在于 2.x")
def test_promote_msg_preserves_extra_fields():
    """提升不得丢原生字段（id / usage 等）。"""
    native = _native_msg()
    out = promote_msg(native)
    assert isinstance(out, Msg)
    assert out.role == native.role
    assert getattr(out, "id", None) == getattr(native, "id", None)


class _DuckMsg:
    """不是 agentscope 类型、但长得像消息的对象。"""

    def __init__(self):
        self.name = "duck"
        self.role = "user"
        self.content = "鸭子正文"


@pytest.mark.skipif(not IS_V2, reason="双类并存只存在于 2.x")
def test_duck_typed_msg_is_not_stringified():
    """消息样对象必须按字段提升，不能走 str() 兜底。"""
    out = as_msg(_DuckMsg())
    assert out.role == "user"
    assert out.get_text_content() == "鸭子正文"
