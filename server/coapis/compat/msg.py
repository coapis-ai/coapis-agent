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

__all__ = ["Msg", "normalize_content"]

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
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _normalize_block(value: Any) -> CompatBlock:
    data = _to_plain(value)
    if not isinstance(data, dict):
        data = {"type": "text", "text": str(data)}

    typ = data.get("type") or (
        "tool_result" if "tool_use_id" in data else "text"
    )
    data["type"] = typ

    if not data.get("id"):
        if typ == "tool_result":
            data["id"] = data.get("tool_use_id") or _new_id()
        else:
            data["id"] = _new_id()

    if typ == "tool_call":
        data["type"] = "tool_use"
        data["input"] = _decode_input(data.get("input", {}))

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

    data.setdefault("created_at", _now_iso())
    data.setdefault("finished_at", None)
    return CompatBlock(data)


def normalize_content(value: Any) -> list[Any] | str:
    """把 v1 风格的 content 规范化成可读取的块列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return [_normalize_block(item) for item in value]
    return value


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

        def _blocks(self) -> list[Any]:
            content = getattr(self, "content", None)
            if isinstance(content, str):
                return [_make_text(content)] if content.strip() else []
            if content is None:
                return []
            if isinstance(content, list):
                return content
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

else:  # pragma: no cover - v1 分支：透传真品, 零行为变更
    from agentscope.message import Msg  # type: ignore
