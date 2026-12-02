"""``compat/agentscope_names`` 的反证测试（B3 兼容层）。

三把尺子：
1. 本机 v1（1.0.21）：垫片必须**零改动**，真实类一个都不许被替换。
2. 伪造 v2（用真 pydantic 复刻 2.0.12 的字段契约）：补齐名字，且 v1 写法
   必须能构造出合法的 v2 对象——这是"纯别名会 ValidationError"的回归锁。
3. 幂等：不重复注入，不覆盖已存在的属性。

第 2 把尺子不依赖运行环境装的 agentscope 版本，所以 1.x / 2.x 两把尺子都跑绿。
"""
from __future__ import annotations

import contextlib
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
    injected = {item.rpartition(".")[2] for item in done}

    for name in ("ToolUseBlock",) + _MEDIA:
        assert name in injected, name
        assert hasattr(fake_v2_message, name), name
    # v2 本来就有 Base64Source/URLSource，不该被"补"
    assert "Base64Source" not in injected
    assert "URLSource" not in injected
    # ContentBlock 在 v2 无对应实体，宁缺毋滥
    assert "ContentBlock" not in injected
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


# -------------------------------------------------- 模块级垫片（合成模块）


@contextlib.contextmanager
def _clean_modules(*prefixes):
    """退出时把 sys.modules 里相关条目还原，避免污染其它测试。"""
    saved = {k: v for k, v in sys.modules.items() if k.startswith(prefixes)}
    try:
        yield
    finally:
        for key in list(sys.modules):
            if key.startswith(prefixes):
                sys.modules.pop(key, None)
        sys.modules.update(saved)


def test_module_alias_never_overrides_real_module():
    """真模块能导入时必须零改动（v1 / mcp 1.x 环境）。"""
    try:
        import mcp.server.fastmcp as original
    except Exception:
        pytest.skip("本机 mcp 无 fastmcp（2.x），由 v2 环境用例覆盖")

    with _clean_modules("mcp.server.fastmcp"):
        assert agentscope_names._install_module_alias(
            "mcp.server.fastmcp", "mcp.server.mcpserver", {"FastMCP": "MCPServer"},
        ) == ()
        import mcp.server.fastmcp as back

        assert back is original


def test_module_alias_synthesises_shim():
    """目标模块不存在时，合成转发模块并挂到父模块上。"""
    import types

    with _clean_modules("coapis.__fake_parent"):
        parent = types.ModuleType("coapis.__fake_parent")
        child = types.ModuleType("coapis.__fake_parent.__fake_child")
        child.TheReal = "REAL_VALUE"
        parent.__fake_child = child
        sys.modules["coapis.__fake_parent"] = parent
        sys.modules["coapis.__fake_parent.__fake_child"] = child

        done = agentscope_names._install_module_alias(
            "coapis.__fake_parent.__fake_target",
            "coapis.__fake_parent.__fake_child",
            {"TheAlias": "TheReal", "NoSuch": "NoSuchthing"},
        )

        assert done == ("coapis.__fake_parent.__fake_target",)
        shim = sys.modules["coapis.__fake_parent.__fake_target"]
        assert shim.TheAlias == "REAL_VALUE"
        assert not hasattr(shim, "NoSuch")          # 给不出的绝不假造
        assert getattr(shim, "__coapis_compat__", False) is True
        assert parent.__fake_target is shim


def test_module_alias_gives_up_without_source():
    with _clean_modules("coapis.__fake_missing"):
        assert agentscope_names._install_module_alias(
            "coapis.__fake_missing.target", "coapis.__fake_missing.source", {"A": "B"},
        ) == ()
        assert "coapis.__fake_missing.target" not in sys.modules


def test_client_base_and_fastmcp_aliases_resolvable():
    """垫片要映射到当前环境里真实存在的符号，不能指向幻觉名字。"""
    import importlib

    # agentscope 侧：v1 有 _client_base 真模块；v2 需合成，源符号必须是 MCPClient
    try:
        importlib.import_module("agentscope.mcp._client_base")
        v1 = True
    except Exception:
        v1 = False
    am = importlib.import_module("agentscope.mcp")
    if not v1:
        assert hasattr(am, "MCPClient"), "v2 里 MCPClient 不存在，垫片映射已失效"
    else:
        assert hasattr(am, "MCPClientBase") or hasattr(
            importlib.import_module("agentscope.mcp._client_base"), "MCPClientBase",
        )

    # mcp 侧：v1 有 fastmcp.FastMCP；v2 的等价物必须是 mcp.server.mcpserver.MCPServer
    try:
        fastmcp = importlib.import_module("mcp.server.fastmcp")
        assert hasattr(fastmcp, "FastMCP") and hasattr(fastmcp, "Context")
    except Exception:
        mserver = importlib.import_module("mcp.server.mcpserver")
        assert hasattr(mserver, "MCPServer"), "mcp 2.x 里 MCPServer 不存在，垫片映射已失效"
        assert hasattr(mserver, "Context")


# ------------------------------------------------ MCP 工具输出转换（v1 等价移植）


def test_mime_helper_handles_both_namings():
    """mcp 1.x 用 mimeType，2.x 用 mime_type，两个都得吃。"""
    import types

    camel = types.SimpleNamespace(mimeType="image/png")
    snake = types.SimpleNamespace(mime_type="audio/wav")
    neither = types.SimpleNamespace()

    assert agentscope_names._mime(camel) == "image/png"
    assert agentscope_names._mime(snake) == "audio/wav"
    assert agentscope_names._mime(neither) == ""


def test_mcp_client_base_gets_convert_method():
    """合成的 MCPClientBase 必须带 _convert_mcp_content_to_as_blocks。

    回归锁：runtime adapters/agentscope/message.py:169 真调它；缺失时
    AttributeError 会被 runtime 的 except Exception: pass 静默吞掉，
    表现为工具输出整块丢失——极难排查，所以必须锁住。
    """
    import mcp.types

    class FakeClient:
        pass

    base = agentscope_names._make_mcp_client_base(FakeClient)
    assert issubclass(base, FakeClient)
    assert hasattr(base, "_convert_mcp_content_to_as_blocks")

    out = base._convert_mcp_content_to_as_blocks([
        mcp.types.TextContent(type="text", text="工具输出文本"),
        mcp.types.ImageContent(type="image", data="AAAB", mimeType="image/png"),
    ])
    assert len(out) == 2, out
    first = out[0] if isinstance(out[0], dict) else dict(out[0])
    assert first["type"] == "text"
    assert first["text"] == "工具输出文本"
    second = out[1] if isinstance(out[1], dict) else dict(out[1])
    media = second["source"]["media_type"] if isinstance(second["source"], dict) \
        else second["source"].media_type
    assert media == "image/png"


def test_mcp_client_base_tolerates_empty_and_unknown():
    """空输入与未知类型不能抛异常（v1 行为：未知类型只 warning 不追加）。"""
    import types as pytypes

    class FakeClient2:
        pass

    base = agentscope_names._make_mcp_client_base(FakeClient2)
    assert base._convert_mcp_content_to_as_blocks([]) == []
    assert base._convert_mcp_content_to_as_blocks(None) == []
    junk = pytypes.SimpleNamespace(type="weird")
    assert base._convert_mcp_content_to_as_blocks([junk]) == []


def test_mcp_client_base_is_cached_per_client_class():
    class A:
        pass

    class B:
        pass

    assert agentscope_names._make_mcp_client_base(A) is agentscope_names._make_mcp_client_base(A)
    assert agentscope_names._make_mcp_client_base(A) is not agentscope_names._make_mcp_client_base(B)
    assert agentscope_names._make_mcp_client_base("not-a-class") is None


def test_resolve_mcp_client_base_from_module():
    import types

    class MCPClient:
        pass

    mod = types.ModuleType("fake.agentscope.mcp")
    mod.MCPClient = MCPClient

    base = agentscope_names._resolve("MCPClientBase", mod)
    assert base is not None and issubclass(base, MCPClient)


def test_resolve_maps_renamed_symbols():
    """回归锁：present 存在但名字被改时，_resolve 必须给等价物而不是 None。

    这里曾出错一次：``RegisteredToolFunction`` 因为 _resolve 只按同名查找，
    返回 None 被跳过，adapters.agentscope.tool 一直 ImportError。
    """
    import types

    class RegisteredTool:
        pass

    mod = types.ModuleType("fake.tool._types")
    mod.RegisteredTool = RegisteredTool

    assert agentscope_names._resolve("RegisteredToolFunction", mod) is RegisteredTool
    assert agentscope_names._resolve("NothingHere", mod) is None


def test_install_covers_registered_tool_function():
    """``_MISSING_TYPE`` 里登记的改名项必须真能被补上。"""
    import types

    class RegisteredTool:
        pass

    mod = types.ModuleType("agentscope.tool._types")
    mod.RegisteredTool = RegisteredTool
    mod.__all__ = ["RegisteredTool"]

    saved = sys.modules.get("agentscope.tool._types")
    sys.modules["agentscope.tool._types"] = mod
    agentscope_names._patched.clear()
    try:
        done = agentscope_names._install_attribute_aliases()
        assert "agentscope.tool._types.RegisteredToolFunction" in done
        assert mod.RegisteredToolFunction is RegisteredTool
    finally:
        if saved is None:
            sys.modules.pop("agentscope.tool._types", None)
        else:
            sys.modules["agentscope.tool._types"] = saved
        agentscope_names._patched.clear()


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
