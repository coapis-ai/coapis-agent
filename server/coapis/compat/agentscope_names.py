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

_MISSING_TYPE = (("agentscope.tool._types", "RegisteredToolFunction", "RegisteredTool"),)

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


def _resolve(name: str, module):
    """给出缺失名字对应的值；给不出就返回 None（宁缺毋滥）。"""
    if name == "ToolUseBlock":
        return _make_tool_use_block(module.ToolCallBlock)
    if name in ("ImageBlock", "AudioBlock", "VideoBlock"):
        return _make_media_block(module.DataBlock, name[:-5].lower())
    return getattr(module, name, None)


def install_missing_message_names() -> tuple:
    """把 2.x 删掉的名字补回 ``agentscope.message``，返回补齐的名字。"""
    import sys

    if _patched:
        return ()

    targets = []
    for mod_name, missing, present in _MISSING_MESSAGE + _MISSING_TYPE:
        targets.append((mod_name, missing, present))
    for extra in ("ContentBlock", "Base64Source", "URLSource"):
        targets.append(("agentscope.message", extra, extra))

    done: list[str] = []
    for mod_name, missing, present in targets:
        module = sys.modules.get(mod_name)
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
        done.append(missing)
        _patched.add("%s.%s" % (mod_name, missing))

    return tuple(done)


def installed() -> tuple:
    """已注入的名字集合（给测试和排障用）。"""
    return tuple(sorted(_patched))
