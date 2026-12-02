"""``compat/agentscope_names`` 的反证测试（B3 兼容层）。

三把尺子：
1. 本机 v1（1.0.21）：垫片必须**零改动**，真实类一个都不许被替换。
2. 伪造 v2（用真 pydantic 复刻 2.0.12 的字段契约）：补齐名字，且 v1 写法
   必须能构造出合法的 v2 对象——这是"纯别名会 ValidationError"的回归锁。
3. 幂等：不重复注入，不覆盖已存在的属性。

第 2 把尺子不依赖运行环境装的 agentscope 版本，所以 1.x / 2.x 两把尺子都跑绿。
"""
from __future__ import annotations

import json
import sys
import types
from typing import Any, Literal, Optional

import pytest
from pydantic import BaseModel, Field, ValidationError

from coapis.compat import agentscope_names
from coapis.compat.agentscope_names import install_missing_message_names

_MEDIA = ("ImageBlock", "AudioBlock", "VideoBlock")


@pytest.fixture(autouse=True)
def _reset_patch_state():
    agentscope_names._patched.clear()
    yield
    agentscope_names._patched.clear()


@pytest.fixture
def fake_v2_message():
    """复刻 2.0.12 的字段契约（实测值，见 agentscope_names 文档串）。"""

    class ToolCallBlock(BaseModel):
        type: Literal["tool_call"]
        id: str
        name: str
        input: str = ""

    class DataBlock(BaseModel):
        type: Literal["data"]
        id: str
        source: Any = None
        name: Optional[str] = None

    class Base64Source(BaseModel):
        type: Literal["base64"] = "base64"
        data: str
        media_type: str

    class URLSource(BaseModel):
        type: Literal["url"] = "url"
        url: str

    msg = types.ModuleType("agentscope.message")
    msg.ToolCallBlock = ToolCallBlock
    msg.DataBlock = DataBlock
    msg.Base64Source = Base64Source
    msg.URLSource = URLSource
    msg.__all__ = ["ToolCallBlock", "DataBlock", "Base64Source", "URLSource"]

    saved = sys.modules.get("agentscope.message")
    sys.modules["agentscope.message"] = msg
    try:
        yield msg
    finally:
        if saved is None:
            sys.modules.pop("agentscope.message", None)
        else:
            sys.modules["agentscope.message"] = saved


def _v1_call_kwargs() -> dict:
    """runtime adapter 里 v1 的确切写法（adapters/agentscope/message.py:126）。"""
    return {
        "type": "tool_use",
        "id": "call_42",
        "name": "execute_shell_command",
        "input": {"command": "ls -la"},
    }


# ---------------------------------------------------------------- v1 尺子


def test_v1_is_noop_and_never_overrides():
    """v1 下所有名字都在，垫片必须原样不动。"""
    import agentscope
    import agentscope.tool._types as tool_types

    names = ("ToolUseBlock", "ImageBlock", "AudioBlock", "VideoBlock")
    for name in names:
        if not hasattr(agentscope.message, name):
            pytest.skip("本机 v1 缺 %s，跳过" % name)

    sentinels = {name: getattr(agentscope.message, name) for name in names}
    sentinel_registered = tool_types.RegisteredToolFunction

    assert install_missing_message_names() == ()

    for name, original in sentinels.items():
        assert getattr(agentscope.message, name) is original, name
    assert tool_types.RegisteredToolFunction is sentinel_registered


# ---------------------------------------------------------------- v2 尺子


def test_v2_injects_all_missing_names(fake_v2_message):
    for name in ("ToolUseBlock",) + _MEDIA + ("ContentBlock",):
        assert not hasattr(fake_v2_message, name), name

    done = install_missing_message_names()

    for name in ("ToolUseBlock",) + _MEDIA:
        assert name in done, name
        assert hasattr(fake_v2_message, name), name
    # v2 本来就有 Base64Source/URLSource，不该被"补"
    assert "Base64Source" not in done
    assert "URLSource" not in done
    # ContentBlock 在 v2 无对应实体，宁缺毋滥
    assert "ContentBlock" not in done
    for name in ("ToolUseBlock",) + _MEDIA:
        assert name in fake_v2_message.__all__


def test_v1_style_kwargs_pass_v2_validation(fake_v2_message):
    """核心回归锁：纯别名会在这里撞 ValidationError，适配层必须挡住。"""
    install_missing_message_names()
    kwargs = _v1_call_kwargs()

    # 先证明裸 v2 类型确实吃不下 v1 写法
    with pytest.raises(ValidationError):
        fake_v2_message.ToolCallBlock(**kwargs)

    block = fake_v2_message.ToolUseBlock(**kwargs)

    assert isinstance(block, fake_v2_message.ToolCallBlock)
    assert block.type == "tool_call"          # v1 的 "tool_use" 被改写
    assert block.id == "call_42"              # 显式 id 保留
    assert block.name == "execute_shell_command"
    assert block.input == '{"command": "ls -la"}'  # dict → JSON str
    assert block.arguments == {"command": "ls -la"}


def test_v2_id_generated_when_absent(fake_v2_message):
    install_missing_message_names()
    block = fake_v2_message.ToolUseBlock(name="grep", input={"pattern": "x"})

    assert isinstance(block.id, str) and block.id
    assert block.input == '{"pattern": "x"}'
    assert json.loads(block.input) == {"pattern": "x"}


def test_v2_string_input_and_dict_positional(fake_v2_message):
    install_missing_message_names()

    as_str = fake_v2_message.ToolUseBlock(type="tool_use", name="a", input="echo hi")
    assert as_str.input == "echo hi"

    as_dict = fake_v2_message.ToolUseBlock(_v1_call_kwargs())
    assert as_dict.name == "execute_shell_command"
    assert as_dict.arguments == {"command": "ls -la"}


def test_v2_empty_input_defaults_to_empty_string(fake_v2_message):
    install_missing_message_names()
    block = fake_v2_message.ToolUseBlock(name="noop")

    assert block.input == ""
    assert block.arguments == {}


def test_v2_to_v1_round_trip(fake_v2_message):
    install_missing_message_names()
    block = fake_v2_message.ToolUseBlock(**_v1_call_kwargs())

    assert block.to_v1() == _v1_call_kwargs()


def test_media_blocks_map_to_data_block(fake_v2_message):
    install_missing_message_names()
    source = {"type": "base64", "data": "AAAB", "media_type": "image/png"}

    for name, kind in zip(_MEDIA, ("image", "audio", "video")):
        block = getattr(fake_v2_message, name)(type=kind, source=source)
        assert isinstance(block, fake_v2_message.DataBlock), name
        assert block.type == "data", name
        assert block.source == source, name
        assert block.v1_type == kind, name
        assert block.name is None


def test_idempotent_and_never_rewrites_existing(fake_v2_message):
    install_missing_message_names()
    first_done = install_missing_message_names()
    assert first_done == ()  # _patched 已非空 → 短路

    class Mine:
        pass

    fake_v2_message.ImageBlock = Mine
    agentscope_names._patched.clear()
    done = install_missing_message_names()
    assert "ImageBlock" not in done
    assert fake_v2_message.ImageBlock is Mine
