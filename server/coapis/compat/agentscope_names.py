"""agentscope 2.0.12 的名字与字段适配垫片（B3 兼容层）。

只做两件事，全部带实测依据：

1. **名字补齐**：2.x 删掉的 ``agentscope.message`` 公开名，按实测的新名字补回，
   让停更的 ``agentscope-runtime==1.1.6.post2`` 的 ``from ... import`` 不再 ImportError。

2. **字段适配**：补回来的名字不能是纯别名。2.0.12 的 ``ToolCallBlock`` 是
   pydantic 模型，实测字段为::

       type: Literal["tool_call"]   id: str(必填)   name: str   input: str
       state: ToolCallState         suggested_rules: list[PermissionRule]
       created_at: str              finished_at: str | None

   而 runtime 里是 v1 的写法 ``ToolUseBlock(type="tool_use", id=..., name=...,
   input={<dict>})``。直接别名会撞两次 ValidationError（type 不是 "tool_call"、
   input 不是 str），所以这里给出**子类适配**：v1 入参 → v2 存储。

实测依据（as2-probe 容器内，agentscope==2.0.12）：
- ``agentscope.message`` 无 ``ToolUseBlock/ImageBlock/AudioBlock/VideoBlock``；
- 有 ``ToolCallBlock/DataBlock/ToolResultBlock/TextBlock/ThinkingBlock/Base64Source/URLSource``；
- runtime ``adapters/agentscope/message.py:126`` 用 v1 写法构造 ``ToolUseBlock``。

v1（1.0.21）环境下所有函数都是 no-op：名字已存在就跳过，绝不覆盖真实类。
"""
from __future__ import annotations

import json
import uuid

# (模块路径, 缺失的名字, 存在即视为已提供的名字)
_MISSING_MESSAGE = (
    ("agentscope.message", "ToolUseBlock", "ToolCallBlock"),
    ("agentscope.message", "ImageBlock", "DataBlock"),
    ("agentscope.message", "AudioBlock", "DataBlock"),
    ("agentscope.message", "VideoBlock", "DataBlock"),
)

_MISSING_TYPE = (
    ("agentscope.tool._types", "RegisteredToolFunction", "RegisteredTool"),
    # runtime 的 adapters/agentscope/tool.py 还会 from agentscope.mcp import MCPClientBase，
    # 而 2.0.12 的 agentscope.mcp 顶层只导出 MCPClient（没有 Base 抽象层）。
    ("agentscope.mcp", "MCPClientBase", "MCPClient"),
)

# 已注入过的模块名，避免重复打补丁
_patched: set[str] = set()


def _gen_id(prefix: str = "") -> str:
    return "%s%s" % (prefix, uuid.uuid4().hex[:16])


def _make_tool_use_block(base):
    """v1 ``ToolUseBlock`` 写法 → v2 ``ToolCallBlock`` 存储。

    v1: ``type="tool_use"``, ``input: dict``
    v2: ``type="tool_call"``, ``input: str``（JSON）, ``id`` 必填
    """
    try:
        from pydantic import ConfigDict
    except Exception:  # pragma: no cover - pydantic 必定存在
        ConfigDict = None

    class ToolUseBlock(base):
        if ConfigDict is not None:
            model_config = ConfigDict(extra="allow")

        def __init__(self, *args, **kwargs):
            # v1 的 ToolUseBlock 是 TypedDict，允许直接丢一个 dict 进来
            if len(args) == 1 and isinstance(args[0], dict) and not kwargs:
                kwargs = dict(args[0])
            elif args:
                raise TypeError(
                    "ToolUseBlock(v2-compat) 不支持位置参数 %r" % (args,),
                )

            if kwargs.get("type") in (None, "tool_use"):
                kwargs["type"] = "tool_call"
            if not kwargs.get("id"):
                kwargs["id"] = _gen_id()

            payload = kwargs.get("input")
            if payload is None:
                payload = kwargs.pop("arguments", None)
            else:
                kwargs.pop("arguments", None)
            if isinstance(payload, (dict, list)):
                kwargs["input"] = json.dumps(payload, ensure_ascii=False)
            elif payload is None:
                kwargs["input"] = ""
            else:
                kwargs["input"] = str(payload)

            super().__init__(**kwargs)
            # 原始 dict 形态留给上层读取，避免调用方再 json.loads
            object.__setattr__(
                self, "_raw_input", payload if isinstance(payload, (dict, list)) else None,
            )

        @property
        def arguments(self):
            """v2 里部分代码读 ``arguments``，这里从 ``input`` 反解。"""
            raw = getattr(self, "_raw_input", None)
            if raw is not None:
                return raw
            try:
                return json.loads(self.input or "{}")
            except Exception:  # noqa: BLE001 - 非 JSON 文本原样回给调用方
                return self.input

        def to_v1(self) -> dict:
            """还原成 v1 的 dict 形状，供仍按 v1 处理的代码使用。"""
            return {
                "type": "tool_use",
                "id": self.id,
                "name": self.name,
                "input": self.arguments,
            }

    ToolUseBlock.__name__ = "ToolUseBlock"
    ToolUseBlock.__qualname__ = "ToolUseBlock"
    return ToolUseBlock


def _make_media_block(base, kind: str):
    """v1 ``ImageBlock/AudioBlock/VideoBlock`` → v2 ``DataBlock``。

    v1: ``type="image"``, ``source={"type":"base64","data":...,"media_type":...}``
    v2: ``type="data"``,  ``source=Base64Source | URLSource``, ``name: str|None``
    """
    class MediaBlock(base):
        def __init__(self, *args, **kwargs):
            if len(args) == 1 and isinstance(args[0], dict) and not kwargs:
                kwargs = dict(args[0])
            kwargs["type"] = "data"
            if not kwargs.get("id"):
                kwargs["id"] = _gen_id()
            kwargs.setdefault("name", None)
            super().__init__(**kwargs)
            object.__setattr__(self, "_v1_type", kind)

        @property
        def v1_type(self) -> str:
            return kind

    MediaBlock.__name__ = kind.capitalize() + "Block"
    MediaBlock.__qualname__ = MediaBlock.__name__
    return MediaBlock


# 改名映射：缺失名 → 本版本里的等价名
_RENAMES = {
    "RegisteredToolFunction": "RegisteredTool",
}

_mcp_base_memo: dict = {}


def _mime(content) -> str:
    """MCP 内容项的媒体类型。

    mcp 1.x 用 camelCase ``mimeType``，2.x 改成 snake_case ``mime_type``
    （实测 ``ImageContent`` 在 2.x 上访问 mimeType 直接 AttributeError）。
    """
    return getattr(content, "mime_type", None) or getattr(content, "mimeType", "") or ""



def _make_mcp_client_base(client_cls):
    """给 v2 的 ``MCPClient`` 补回 v1 ``MCPClientBase._convert_mcp_content_to_as_blocks``。

    这不是"能导入就行"的装饰性垫片：runtime ``adapters/agentscope/message.py:169``
    真调这个类方法把 MCP 工具输出转成 agentscope 块。v2.0.12 里没有它（实测
    ``hasattr(MCPClient, "_convert_mcp_content_to_as_blocks") is False``），
    调用会抛 AttributeError，被 runtime 的 ``except Exception: pass`` 静默吞掉
    —— 表现为**工具输出内容整块丢失**，极难排查。

    实现照 v1.0.21 ``agentscope/mcp/_client_base.py`` 移植，不臆造行为。
    """
    # 允许传 agentscope.mcp 模块本身或直接传 MCPClient 类
    client_cls = getattr(client_cls, "MCPClient", client_cls)
    if not isinstance(client_cls, type):
        return None

    key = id(client_cls)
    if key in _mcp_base_memo:
        return _mcp_base_memo[key]

    def _convert(mcp_content_blocks):
        import mcp.types

        from agentscope.message import AudioBlock, Base64Source, ImageBlock, TextBlock

        as_content = []
        for content in mcp_content_blocks or []:
            if isinstance(content, mcp.types.TextContent):
                as_content.append(TextBlock(type="text", text=content.text))
            elif isinstance(content, mcp.types.ImageContent):
                as_content.append(ImageBlock(
                    type="image",
                    source=Base64Source(
                        type="base64",
                        media_type=_mime(content),
                        data=content.data,
                    ),
                ))
            elif isinstance(getattr(mcp.types, "AudioContent", ()), type) and isinstance(
                content, mcp.types.AudioContent,
            ):
                as_content.append(AudioBlock(
                    type="audio",
                    source=Base64Source(
                        type="base64",
                        media_type=_mime(content),
                        data=content.data,
                    ),
                ))
            elif hasattr(mcp.types, "EmbeddedResource") and isinstance(
                content, mcp.types.EmbeddedResource,
            ):
                text_res = getattr(mcp.types, "TextResourceContents", ())
                if isinstance(content.resource, text_res):
                    as_content.append(TextBlock(
                        type="text",
                        text=content.resource.model_dump_json(indent=2),
                    ))
                # 其余（BlobResourceContents）与 v1 一样：跳过
            # v1 行为：未知类型只记 warning、不追加
        return as_content

    class MCPClientBase(client_cls):
        @staticmethod
        def _convert_mcp_content_to_as_blocks(mcp_content_blocks: list) -> list:
            """Convert MCP content to AgentScope blocks（v1.0.21 等价实现）。"""
            return _convert(mcp_content_blocks)

    MCPClientBase.__name__ = "MCPClientBase"
    MCPClientBase.__qualname__ = "MCPClientBase"
    _mcp_base_memo[key] = MCPClientBase
    return MCPClientBase


def _resolve(name: str, module):
    """给出缺失名字对应的值；给不出就返回 None（宁缺毋滥）。"""
    if name == "ToolUseBlock":
        return _make_tool_use_block(module.ToolCallBlock)
    if name in ("ImageBlock", "AudioBlock", "VideoBlock"):
        return _make_media_block(module.DataBlock, name[:-5].lower())
    if name == "MCPClientBase":
        return _make_mcp_client_base(module.MCPClient)
    if name in _RENAMES:
        return getattr(module, _RENAMES[name], None)
    return getattr(module, name, None)


def _load(mod_name: str):
    """主动导入模块；拿不到就返回 None。

    不能用 ``sys.modules.get``：``coapis/__init__.py`` 装垫片时
    ``agentscope.tool._types`` 这类深层模块往往还没被导入过，
    只查 sys.modules 会静默跳过（实测导致 ``RegisteredToolFunction``
    一直没补上，adapters.agentscope.tool 依旧 ImportError）。
    """
    try:
        import importlib

        return importlib.import_module(mod_name)
    except Exception:  # noqa: BLE001 - 模块在本版本不存在是常态
        return None


def _install_attribute_aliases() -> list:
    """属性级别名：模块存在、只是名字被改名。"""
    targets = list(_MISSING_MESSAGE) + list(_MISSING_TYPE)
    for extra in ("ContentBlock", "Base64Source", "URLSource"):
        targets.append(("agentscope.message", extra, extra))

    done: list[str] = []
    for mod_name, missing, present in targets:
        module = _load(mod_name)
        if module is None or not hasattr(module, present):
            continue
        if hasattr(module, missing):
            continue
        value = _resolve(missing, module)
        if value is None:
            continue
        setattr(module, missing, value)
        all_names = getattr(module, "__all__", None)
        if isinstance(all_names, list) and missing not in all_names:
            all_names.append(missing)
        done.append("%s.%s" % (mod_name, missing))
        _patched.add("%s.%s" % (mod_name, missing))
    return done


def _install_module_alias(mod_name: str, source: str, mapping: dict) -> tuple:
    """模块级垫片：整个模块被删除/改名，合成一个只读转发模块。

    真模块能导入时**绝不覆盖**（v1 / mcp 1.x 环境必须零改动）。
    """
    import importlib
    import sys
    import types

    if "%s" % mod_name in sys.modules:
        return ()
    try:
        importlib.import_module(mod_name)
        return ()  # 真模块存在，不插手
    except Exception:  # noqa: BLE001
        pass

    src = _load(source)
    if src is None:
        return ()
    shim = types.ModuleType(mod_name)
    provided = []
    for alias, real in mapping.items():
        if callable(real):
            # 值可以是工厂：需要构造/补方法时由调用方给可调用对象
            try:
                value = real(src)
            except Exception:  # noqa: BLE001 - 补不出就放弃该项
                value = None
        else:
            value = getattr(src, real, None)
        if value is None:
            continue
        setattr(shim, alias, value)
        provided.append(alias)
    if not provided:
        return ()
    shim.__doc__ = "coapis compat shim: %s 的 %s 转发到 %s" % (
        mod_name, sorted(provided), source,
    )
    shim.__coapis_compat__ = True
    sys.modules[mod_name] = shim
    parent_name, _, leaf = mod_name.rpartition(".")
    parent = sys.modules.get(parent_name)
    if parent is not None:
        setattr(parent, leaf, shim)
    _patched.add(mod_name)
    return (mod_name,)


def install_missing_message_names() -> tuple:
    """补齐 2.x 删掉的名字与模块，返回补齐项。v1 环境下返回 ``()``。"""
    if _patched:
        return ()

    done = _install_attribute_aliases()
    # 实测 runtime 1.1.6.post2 的取用面：
    #   adapters/agentscope/message.py:24 -> agentscope.mcp._client_base.MCPClientBase
    #   adapters/agentscope/tool.py       -> mcp.server.fastmcp.{FastMCP, Context}
    # 2.0.12 里 agentscope.mcp 只有 MCPClient；mcp 2.x 里 fastmcp 目录已删，
    # 等价物是 mcp.server.mcpserver 的 MCPServer / Context。
    done += list(_install_module_alias(
        "agentscope.mcp._client_base", "agentscope.mcp",
        {"MCPClientBase": _make_mcp_client_base},
    ))
    done += list(_install_module_alias(
        "mcp.server.fastmcp", "mcp.server.mcpserver",
        {"FastMCP": "MCPServer", "Context": "Context"},
    ))
    return tuple(done)


def installed() -> tuple:
    """已注入的名字集合（给测试和排障用）。"""
    return tuple(sorted(_patched))
