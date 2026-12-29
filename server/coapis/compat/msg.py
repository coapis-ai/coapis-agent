"""agentscope 2.x 消息兼容层 —— 保持 v1 ``Msg`` 的宽容接口.

v2 把 ``Msg`` 收紧成 pydantic 模型：``content`` 必须是块列表、``role``
受严格校验、块字段和 v1 也不一致。本项目仍按 v1 语义使用消息，因此这里
提供 ``coapis.compat.msg.Msg``：

- 继承原生 ``Msg``，保证 ``isinstance`` 关系；
- 构造时绕过 v2 的严格校验，保留 v1 的位置参数、空 content、任意 role；
- 保留 v1 的 ``text/tool_use/tool_result`` 块形态，同时补齐 v2 字段；
- getter、``to_dict``、``from_dict`` 按 v1 行为实现。

v1 上直接透传真品，行为与升级前完全一致。
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from .agentscope_v2 import V2

__all__ = ["Msg", "normalize_content", "as_msg"]

#: v1 `Msg` 的位置参数顺序，用于把位置写法回填成 2.x 的关键字写法。
_V1_POSITIONAL_FIELDS = (
    "name", "content", "role", "metadata", "timestamp", "invocation_id",
)


def _now_iso() -> str:
    return datetime.now().isoformat(sep=" ", timespec="seconds")


def _new_id() -> str:
    import shortuuid

    return shortuuid.uuid()


def _get(block: Any, key: str, default: Any = None) -> Any:
    if isinstance(block, dict):
        return block.get(key, default)
    return getattr(block, key, default)


def _to_plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _to_plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_plain(v) for v in value]
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return _to_plain(dump())
    return value


class CompatBlock(dict):
    """可 dict 访问、也可属性访问的内容块。"""

    def __getattr__(self, key: str) -> Any:
        try:
            return self[key]
        except KeyError as exc:
            raise AttributeError(key) from exc


def _make_text(value: Any) -> CompatBlock:
    return CompatBlock(
        {
            "type": "text",
            "text": str(value or ""),
            "id": _new_id(),
            "created_at": _now_iso(),
            "finished_at": None,
        },
    )


def _decode_input(value: Any) -> Any:
    """2.x 的 ``tool_call.input`` 是 JSON 字符串（流式时可能是残缺碎片）。

    解不动一律给空 dict：主链处处按 ``block["input"].get(...)`` 用，返回原串
    会在流式中途 AttributeError。残缺碎片不丢弃，由调用点存进 ``raw_input``，
    供 ``app.runner.utils._repair_empty_tool_inputs`` 兜底重建。
    """
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return {}


def _media_from_source(source: Any) -> tuple[str, dict]:
    """2.x ``DataBlock.source`` → (v1 媒体块名, url/media_type 字段).

    1.x 的 Image/Audio/VideoBlock 在 2.x 被合并成单个 ``DataBlock``，只靠
    ``source.media_type`` 区分。内部主链与前端协议至今按 image/audio/video
    读块（如 ``app/runner/utils.py`` 的 ``btype in ("image", "audio",
    "video")``），所以入站时必须还原，否则多模态在 2.x 下直接不显示。
    """
    data = _to_plain(source)
    if not isinstance(data, dict):
        data = {}
    media_type = str(data.get("media_type") or "")
    lowered = media_type.lower()
    kind = "image"
    for prefix in ("audio", "video"):
        if lowered.startswith(prefix):
            kind = prefix
            break
    fields: dict = {"media_type": media_type}
    if data.get("url"):
        fields["url"] = data["url"]
    elif data.get("data") is not None:
        fields["source"] = {"type": "base64", "data": data["data"]}
        fields["url"] = ""
    else:
        fields["url"] = ""
    return kind, fields


def _normalize_block(value: Any) -> CompatBlock:
    data = _to_plain(value)
    if not isinstance(data, dict):
        data = {"type": "text", "text": str(data)}

    typ = data.get("type") or (
        "tool_result" if "tool_use_id" in data else "text"
    )
    data["type"] = typ

    if typ == "data":  # 2.x：Image/Audio/Video 合并成了 DataBlock
        kind, fields = _media_from_source(data.get("source"))
        data["type"] = kind
        data["native_type"] = "data"
        for key, value in fields.items():
            data.setdefault(key, value)
        typ = kind

    if not data.get("id"):
        if typ == "tool_result":
            data["id"] = data.get("tool_use_id") or _new_id()
        else:
            data["id"] = _new_id()

    if typ == "tool_call":
        data["type"] = "tool_use"
        raw = data.get("input", {})
        if isinstance(raw, str):
            data["raw_input"] = raw
        data["input"] = _decode_input(raw)

    if data["type"] == "text":
        data.setdefault("text", "")
    elif data["type"] == "tool_use":
        data.setdefault("name", "")
        data.setdefault("input", {})
        data["input"] = _decode_input(data["input"])
    elif data["type"] == "tool_result":
        data.setdefault("tool_use_id", data.get("id", ""))
        data.setdefault("name", "")
        if "content" in data and "output" not in data:
            data["output"] = data["content"]
        data.setdefault("output", [])
        data.setdefault("is_error", False)
        data.setdefault("metadata", {})
        output = data.get("output")
        if isinstance(output, list):  # 2.x：output 里可能是 DataBlock
            data["output"] = [
                _normalize_block(item)
                if isinstance(item, (dict, list)) or not isinstance(
                    item,
                    str,
                )
                else item
                for item in output
            ]

    data.setdefault("created_at", _now_iso())
    data.setdefault("finished_at", None)
    return CompatBlock(data)


def normalize_content(value: Any) -> list[Any] | str:
    """把 v1 风格的 content 规范化成可读取的块列表。

    注意：这里**故意**保留 ``str`` 原样。仓库里有大量 ``msg.content`` 直接
    当字符串读的代码，若在数据层改成块列表会波及 14 处以上调用点。
    2.x formatter 需要块形态的问题，统一在 formatter 边界解决
    （见 ``coapis/compat/native_blocks.py`` 与 ``coapis/compat/formatters.py``）。
    """
    if value is None:
        return []
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return [_normalize_block(item) for item in value]
    return value


# ── 反向转换：原生 2.x 块 → v1 尺子形态 ─────────────────────────
# 与 native_blocks.to_native_* 方向相反。存在的理由（W2.3 真模型 E2E
# 实锤，2026-12-22）：请求治理管线（message_request_normalizer 的配对/
# 清洗/strict 链）按 v1 尺子（dict 块、tool_use/tool_result）读写，喂给
# 它原生 pydantic 块会把带工具块的 assistant 消息**整条吞掉**（模型看不到
# 自己的工具调用 → 死循环重试）。native 轨在 formatter 边界先转 v1 形态，
# 过完治理管线再由 native_messages 原生化回 2.x 块。
#
# 热路径保护：v1 轨消息（CompatBlock=dict 子类）判定为"无需转换"原样
# 透传（零拷贝）；只转换混有非 dict 块的 content。

def needs_compat_conversion(content: Any) -> bool:
    """content 里是否混着非 v1 尺子形态的块（原生 pydantic 块）。"""
    if content is None or content == []:
        return False
    if isinstance(content, str):
        return False
    if isinstance(content, (list, tuple)):
        return any(not isinstance(item, dict) for item in content)
    return True


def to_compat_msg(msg: Any) -> Any:
    """一条消息的 content 换成 v1 尺子形态；无需转换原对象返回。"""
    content = getattr(msg, "content", None)
    if not needs_compat_conversion(content):
        return msg
    try:
        if isinstance(content, (list, tuple)):
            new_content = [_normalize_block(item) for item in content]
        else:
            new_content = _normalize_block(content)
        return msg.model_copy(update={"content": new_content})
    except Exception as exc:  # noqa: BLE001 - 与 to_native_msg 同策略
        import logging

        logging.getLogger(__name__).warning(
            "compat: content 转 v1 尺子失败(%s)，按原对象透传: %s",
            type(exc).__name__,
            exc,
        )
        return msg


def compat_messages(msgs: Any) -> Any:
    """一条或一批消息转 v1 尺子形态（保持输入形态；镜像 native_messages）。"""
    if msgs is None:
        return msgs
    if isinstance(msgs, (list, tuple)):
        return [to_compat_msg(msg) for msg in msgs]
    return to_compat_msg(msgs)


if V2:  # pragma: no cover - 由 as2-lab 容器覆盖
    import shortuuid
    from agentscope.message import Msg as _BaseMsg

    class Msg(_BaseMsg):  # type: ignore[no-redef]
        """v1 兼容 ``Msg``：子类化原生类型，但跳过 v2 严格构造校验。"""

        content: Any = []
        role: Any = "user"
        metadata: Any = {}

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            for key, value in zip(_V1_POSITIONAL_FIELDS, args):
                kwargs.setdefault(key, value)

            timestamp = kwargs.pop("timestamp", None)
            invocation_id = kwargs.pop("invocation_id", None)
            usage = kwargs.pop("usage", None)
            metadata = kwargs.pop("metadata", None)
            if invocation_id is not None:
                metadata = dict(metadata or {})
                metadata["invocation_id"] = invocation_id
            if timestamp is not None and kwargs.get("created_at") is None:
                kwargs["created_at"] = timestamp
            if usage is not None:
                kwargs["usage"] = usage

            fields = type(self).model_fields
            values = {}
            for name, field in fields.items():
                if name in kwargs:
                    values[name] = kwargs[name]
                elif not field.is_required():
                    values[name] = field.get_default(
                        call_default_factory=True,
                        validated_data=None,
                    )
                elif name == "content":
                    values[name] = []
                elif name == "metadata":
                    values[name] = {}
                elif name == "role":
                    values[name] = "user"
                elif name == "id":
                    values[name] = _new_id()
                else:
                    values[name] = None

            values["content"] = normalize_content(values.get("content"))
            values["metadata"] = dict(values.get("metadata") or {})
            if metadata is not None:
                values["metadata"].update(dict(metadata))
            if not values.get("id"):
                values["id"] = _new_id()
            if not values.get("created_at"):
                values["created_at"] = _now_iso()

            object.__setattr__(self, "__dict__", values)
            object.__setattr__(self, "__pydantic_fields_set__", set(values))
            object.__setattr__(self, "__pydantic_extra__", None)
            object.__setattr__(self, "__pydantic_private__", None)

        def __setattr__(self, name: str, value: Any) -> None:
            """``msg.content = <块列表>`` 也必须过尺子。

            移植的 v1 内核会在构造之后整体重新赋值 content
            （``v1_react_agent._reasoning`` 里
            ``msg.content = list(res.content)``），绕过 ``__init__``
            的 normalize_content，于是原生 pydantic 块直接进主链：
            轻则 ``block.get("type")`` 拿空串（工具块「看不见」，
            工具永不执行），重则 ``json.dumps(block)`` 当场崩掉整轮
            对话。赋值处收口，才不需要在几十个读取点各自兜底。
            """
            if name == "content" and isinstance(value, list):
                value = normalize_content(value)
            super().__setattr__(name, value)

        def _blocks(self) -> list[Any]:
            content = getattr(self, "content", None)
            if isinstance(content, str):
                return [_make_text(content)] if content.strip() else []
            if content is None:
                return []
            if isinstance(content, list):
                # v1 遗留的 content 可能是 [裸字符串, 块, ...]。下游一律按
                # isinstance(x, dict) 过滤，裸字符串会被静默丢掉 —— 历史正文
                # 就此消失。这里把它升成 text block，其余块保持原对象。
                return [
                    _make_text(item)
                    if isinstance(item, str) and item.strip()
                    else item
                    for item in content
                    if not (isinstance(item, str) and not item.strip())
                ]
            return normalize_content(content)

        def has_content_blocks(self, block_type: str | None = None) -> bool:
            content = getattr(self, "content", None)
            if isinstance(content, str):
                if block_type in (None, "text"):
                    return bool(content.strip())
                return False
            blocks = self._blocks()
            if not blocks:
                return False
            if block_type is None:
                return True
            return any(_get(block, "type") == block_type for block in blocks)

        def get_text_content(self, separator: str = "") -> str | None:
            content = getattr(self, "content", None)
            if isinstance(content, str):
                return content
            blocks = [
                _get(block, "text", "")
                for block in self._blocks()
                if _get(block, "type") == "text"
            ]
            if not blocks:
                return None
            return separator.join(blocks)

        def get_content_blocks(
            self,
            block_type: str | None = None,
        ) -> list[Any]:
            return [
                block
                for block in self._blocks()
                if block_type is None or _get(block, "type") == block_type
            ]

        @property
        def timestamp(self) -> str | None:
            """v1 兼容: agentscope 2.x 把时间戳改名 created_at。"""
            return getattr(self, "created_at", None)

        def to_dict(self) -> dict[str, Any]:
            return {
                key: _to_plain(value)
                for key, value in self.model_dump().items()
                if value is not None
            }

        @classmethod
        def from_dict(
            cls,
            msg_dict: dict[str, Any],
        ) -> "Msg":
            return cls(**msg_dict)

        def __str__(self) -> str:
            text = self.get_text_content()
            return text if text is not None else super().__str__()

        def __repr__(self) -> str:
            return f"{self.__class__.__name__}(name={self.name}, role={self.role}, content={_to_plain(self.content)})"


    # v2: agentscope 自己构造的 Msg（模型返回、memory 存量、runtime 中间产物）
    # 仍是原生 pydantic 类，而 v1 的 ``to_dict()`` 在 2.x 被移除了。我们代码里有
    # 十处直接 ``msg.to_dict()``，实测在后台压缩路径抛
    # ``'Msg' object has no attribute 'to_dict'``。上方那个兼容子类自带 to_dict，
    # 但管不到这些原生实例，所以给原生类补齐缺口：只补缺失的名字，语义与子类
    # 保持一致；1.x 下这些方法本就存在，不会被覆盖。
    def _native_to_dict(self) -> dict:  # type: ignore[no-untyped-def]
        return {
            key: _to_plain(value)
            for key, value in self.model_dump().items()
            if value is not None
        }

    def _patch_native_msg_methods() -> None:
        if not hasattr(_BaseMsg, "to_dict"):
            _BaseMsg.to_dict = _native_to_dict  # type: ignore[attr-defined]

    _patch_native_msg_methods()

else:  # pragma: no cover - v1 分支：透传真品, 零行为变更
    from agentscope.message import Msg  # type: ignore


# ── 消息身份唯一尺子 ─────────────────────────────────────────────
# compat.Msg 继承自 agentscope 原生 Msg，是它的**子类**，因此
#     isinstance(原生实例, compat.Msg) is False
# 任何 ``isinstance(x, Msg)`` 都会漏掉框架自己造的消息，进而掉进
# ``str(obj)`` 兜底：把对象 repr 当正文、role 伪造成 assistant，
# 写坏会话文件，并让严格 chat template 报
# "No user query found in messages"（聊天无回复）。
# 全项目判断"是不是消息"只允许用 ``is_msg``。
NativeMsg = _BaseMsg if V2 else Msg  # noqa: F821  (v1 分支 _BaseMsg 不存在)


def is_msg(obj: Any) -> bool:
    """obj 是否是一条消息（原生 Msg 与 compat 子类都算）。"""
    return isinstance(obj, NativeMsg)


def promote_msg(obj: Any) -> Any:
    """把消息样对象提升为 compat.Msg：字段逐一搬运，**绝不 str()**。"""
    if isinstance(obj, Msg):
        return obj
    try:
        data = obj.model_dump()
    except Exception:
        data = {
            "name": getattr(obj, "name", None) or "assistant",
            "role": getattr(obj, "role", None) or "assistant",
            "content": getattr(obj, "content", None),
            "metadata": getattr(obj, "metadata", None),
        }
    data["content"] = normalize_content(data.get("content"))
    return Msg(**data)


def as_msg(obj: Any, *, name: str = "assistant", role: str = "assistant") -> Any:
    """把 ``dict`` / ``str`` 归一化成 ``Msg``；已是 ``Msg`` 时原样返回。

    v1 内核的打印队列约定队首一项必须是 ``Msg``：``stream_utils`` 把它交给
    agentscope_runtime 的 ``adapt_agentscope_message_stream``，后者遇到 ``dict``
    直接抛 ``Expected Msg object, got <class 'dict'>``，用户侧表现为聊天无回复。
    2.x 下模型/工具链会把 dict 漏进这条队列，所以在入队前统一收口，并留一条
    告警便于回溯上游来源。
    """
    if isinstance(obj, Msg):
        return obj
    if isinstance(obj, NativeMsg):
        # 框架内建路径产出的是原生 Msg：compat 判不出 isinstance，必须提升。
        return promote_msg(obj)
    if isinstance(obj, dict):
        import logging

        logging.getLogger(__name__).warning(
            "[compat] 消息队列里出现了 dict，已归一化为 Msg；keys=%s",
            sorted(obj.keys())[:12],
        )
        text = obj.get("content")
        if text is None:
            text = obj.get("text") or ""
        return Msg(
            name=str(obj.get("name") or name),
            content=normalize_content(text),
            role=str(obj.get("role") or role),
            metadata=obj.get("metadata") or None,
        )
    if hasattr(obj, "content") and hasattr(obj, "role"):
        # 长得像消息就不许 stringify：历史事故正是这一步把 repr 写进正文。
        import logging

        logging.getLogger(__name__).error(
            "[compat] as_msg 收到消息样对象 type=%s role=%s，按字段提升"
            "（请修调用方，勿再依赖 str() 兜底）",
            type(obj).__name__,
            getattr(obj, "role", "?"),
        )
        return promote_msg(obj)
    import logging

    logging.getLogger(__name__).error(
        "[compat] as_msg 收到无法识别的入参 type=%s value=%.160s，已按字符串兜底",
        type(obj).__name__,
        obj,
    )
    return Msg(name=name, content=normalize_content(str(obj)), role=role)


if V2:
    # ------------------------------------------------------------------
    # 原生 Msg 的块尺子（compat 子类管不到的那一半）
    # ------------------------------------------------------------------

    # 尺子原始方法快照（卸载时恢复用；B5b W1.2）
    _native_block_ruler_originals: dict = {}

    def uninstall_native_block_ruler() -> None:
        """卸载原生 Msg 块尺子，恢复 agentscope 原生方法（B5b W1.2）.

        尺子把 tool_call.input 归一成 dict，而原生 Agent._execute_tool_call 调
        _json_loads_with_repair(tool_call.input) 要 JSON 字符串——dict 会抛
        AttributeError: 'dict' object has no attribute 'strip'，工具执行被打断
        （W1.2 探针实证）。故原生 2.x 内核（B5b CoApisAgentNative）必须在尺子
        失效下运行；v1 内核依赖尺子，两者运行时互斥，由 loader（W1.8）按所选
        内核装/卸。幂等，可重复调用。
        """
        if _BaseMsg is None:
            return
        if not getattr(_BaseMsg, "_coapis_block_ruler", False):
            return
        originals = _native_block_ruler_originals
        if originals:
            _BaseMsg.__setattr__ = originals["__setattr__"]
            _BaseMsg.get_content_blocks = originals["get_content_blocks"]
            _BaseMsg.has_content_blocks = originals["has_content_blocks"]
            _BaseMsg.get_text_content = originals["get_text_content"]
            if originals.get("_find_block") is not None:
                _BaseMsg._find_block = originals["_find_block"]
        _BaseMsg._coapis_block_ruler = False

    def _install_native_block_ruler() -> None:
        """让**原生** 2.x ``Msg`` 也按内部 v1 尺子读写块。

        真流量实锤（2026-12-03）：``super()._reasoning()`` 返回的是 agentscope
        2.x 原生 ``Msg``，``content`` 里躺着 pydantic ``ToolCallBlock``
        （``type="tool_call"``）。主链问 ``get_content_blocks("tool_use")``
        永远拿到空表，于是 ``for tool_use in ...`` 不进入、``_acting``
        一次都没被调用、工具从未执行；模型只在历史里看到被补成空的
        ``tool_result``，于是反复重试同一个工具。compat 子类的归一够不着
        这种实例，必须在原生类上装尺子。
        """
        if _BaseMsg is None:
            return
        if getattr(_BaseMsg, "_coapis_block_ruler", False):
            return

        _original_setattr = _BaseMsg.__setattr__
        _native_block_ruler_originals.update({
            "__setattr__": _BaseMsg.__setattr__,
            "get_content_blocks": _BaseMsg.get_content_blocks,
            "has_content_blocks": _BaseMsg.has_content_blocks,
            "get_text_content": _BaseMsg.get_text_content,
            "_find_block": getattr(_BaseMsg, "_find_block", None),
        })

        def _norm_item(item: Any) -> Any:
            if isinstance(item, str):  # content 允许纯文本片段
                return item
            return _normalize_block(item)

        def _patched_setattr(self: Any, name: str, value: Any) -> None:
            """``msg.content = <原生块列表>`` 也要过尺子。

            ``v1_react_agent._reasoning`` 里有
            ``msg.content = list(res.content)``，赋值发生在构造之后，
            构造期的归一够不着。
            """
            if name == "content" and isinstance(value, list):
                value = [_norm_item(item) for item in value]
            _original_setattr(self, name, value)

        def _needs_norm(block: Any) -> bool:
            if not isinstance(block, dict):
                return True
            return block.get("type") in ("tool_call", "data", "hint")

        def _content_of(self: Any) -> Any:
            """读取即归一；原地改写，保持 list 引用不变。"""
            content = self.__dict__.get("content")
            if isinstance(content, list) and any(
                _needs_norm(block) for block in content
            ):
                for index, block in enumerate(content):
                    content[index] = _norm_item(block)
            return content

        def _patched_get_content_blocks(
            self: Any,
            block_type: Any = None,
        ) -> list:
            content = _content_of(self)
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            blocks = []
            for block in content or []:
                if isinstance(block, dict):
                    blocks.append(block)
                elif isinstance(block, str) and block.strip():
                    # v1 遗留：content 里可能混着裸字符串。原来这里一律按 dict
                    # 过滤，整段正文会被静默丢掉（历史消息读出来是空的）。
                    blocks.append({"type": "text", "text": block})
            if block_type is None:
                return blocks
            wanted = (
                block_type
                if isinstance(block_type, (list, tuple, set))
                else [block_type]
            )
            names: set = set()
            for name in wanted:
                names.add(name)
                # 别名宽松：2.x 调用方问 tool_call，内部调用方问 tool_use，
                # 归一后块上只有 v1 名，所以两个名字都得认。
                if name == "tool_call":
                    names.add("tool_use")
                elif name == "tool_use":
                    names.add("tool_call")
            return [b for b in blocks if b.get("type") in names]

        def _patched_has_content_blocks(
            self: Any,
            block_type: Any = None,
        ) -> bool:
            return bool(_patched_get_content_blocks(self, block_type))

        def _patched_get_text_content(self: Any) -> str:
            content = _content_of(self)
            if isinstance(content, str):
                return content
            return "\n".join(
                block.get("text", "")
                for block in (content or [])
                if isinstance(block, dict) and block.get("type") == "text"
            )

        def _patched_find_block(
            self: Any,
            block_type: Any,
            block_id: Any = None,
        ) -> Any:
            names = {block_type}
            if block_type == "tool_use":
                names.add("tool_call")
            elif block_type == "tool_call":
                names.add("tool_use")
            for block in _content_of(self) or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") not in names:
                    continue
                if block_id is None or block.get("id") == block_id:
                    return block
            return None

        _BaseMsg.__setattr__ = _patched_setattr
        _BaseMsg.get_content_blocks = _patched_get_content_blocks
        _BaseMsg.has_content_blocks = _patched_has_content_blocks
        _BaseMsg.get_text_content = _patched_get_text_content
        if hasattr(_BaseMsg, "_find_block"):
            _BaseMsg._find_block = _patched_find_block
        _BaseMsg._coapis_block_ruler = True

    try:
        _install_native_block_ruler()
    except Exception as _ruler_exc:  # pragma: no cover - 兜底不炸服务
        logger.warning("原生 Msg 块尺子安装失败（降级）: %s", _ruler_exc)
