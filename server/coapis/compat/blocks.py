"""媒体块与工具调用块的跨版本工厂.

差异实测
--------
======================  =================================  ================================
符号                     v1 (1.0.21)                        v2 (2.0.12)
======================  =================================  ================================
工具调用块               ``ToolUseBlock`` type=``tool_use``  ``ToolCallBlock`` type=``tool_call``
                        ``input: dict`` + 可选 ``raw_input`` ``input: **str**(JSON)``，无 raw_input
媒体块                  ``ImageBlock``/``AudioBlock``/       ``DataBlock``（三合一）
                        ``VideoBlock`` type 各异             type 恒为 ``data``
``URLSource``           ``{type:url, url}``                ``{type:url, url: AnyUrl, **media_type**}``
                                                           url 必须是合法 URL(无 scheme 要补 file://)
======================  =================================  ================================

工厂保证**同一份入参**在两版本下都能构造，且 v1 侧产出的 dict 与升级前一致。
"""
from __future__ import annotations

import json
import mimetypes
import os
from typing import Any

from .agentscope_v2 import V2

__all__ = ["make_media_block", "make_tool_use_block", "guess_media_type"]


def guess_media_type(path_or_url: str, fallback: str = "application/octet-stream") -> str:
    """按扩展名猜 MIME；猜不到用 fallback。"""
    name = os.path.basename(str(path_or_url).split("?")[0].split("#")[0])
    guessed, _ = mimetypes.guess_type(name)
    return guessed or fallback


def _as_url(url: str) -> str:
    """v2 的 ``URLSource.url`` 是 AnyUrl，裸路径会被拒；补 ``file://`` 前缀。"""
    s = str(url)
    if "://" in s:
        return s
    if s.startswith("/"):
        return "file://" + s
    return "file://" + s


def _source_dict(url: str, media_type: str | None) -> dict:
    return {
        "type": "url",
        "url": _as_url(url) if V2 else url,
        "media_type": media_type or guess_media_type(url),
    }


def _base64_source_dict(data: str, kind: str, media_type: str | None) -> dict:
    return {
        "type": "base64",
        "data": data,
        "media_type": media_type or kind,
    }


def make_base64_media_block(
    kind: str,
    data: str,
    media_type: str | None = None,
) -> Any:
    """构造 base64 媒体内容块（``make_media_block`` 的 base64 对应版）。

    与 ``make_media_block`` 同一套版本分发口径：v2 走
    ``DataBlock(source=Base64Source)``，v1 走 ``{kind}Block(source=...)``。
    v1 符号只在本 compat 层（as2 棘轮豁免区）出现，业务层一律走本函数。
    """
    if kind not in ("image", "audio", "video"):
        raise ValueError(f"不支持的媒体类型: {kind}")
    source = _base64_source_dict(data, kind, media_type)
    if V2:
        from agentscope.message import DataBlock

        return DataBlock(type="data", source=source)
    from agentscope.message import (  # noqa: F401 - v1 三兄弟按需取
        AudioBlock,
        ImageBlock,
        VideoBlock,
    )

    cls = {"image": ImageBlock, "audio": AudioBlock, "video": VideoBlock}[kind]
    return cls(type=kind, source=source)  # type: ignore[call-arg]


def make_media_block(
    kind: str,
    url: str,
    media_type: str | None = None,
) -> Any:
    """构造媒体内容块。

    :param kind: ``image`` / ``audio`` / ``video``
    :param url: 本地绝对路径或完整 URL
    :param media_type: MIME；缺省按扩展名推断
    """
    if kind not in ("image", "audio", "video"):
        raise ValueError(f"不支持的媒体类型: {kind}")
    source = _source_dict(url, media_type)
    if V2:
        from agentscope.message import DataBlock

        return DataBlock(type="data", source=source)
    from agentscope.message import (  # noqa: F401 - v1 三兄弟按需取
        AudioBlock,
        ImageBlock,
        VideoBlock,
    )

    cls = {"image": ImageBlock, "audio": AudioBlock, "video": VideoBlock}[kind]
    return cls(type=kind, source=source)  # type: ignore[call-arg]


def make_tool_use_block(
    block_id: str,
    name: str,
    tool_input: dict,
    raw_input: str | None = None,
) -> Any:
    """构造工具调用块。

    v1 需要 ``input: dict`` 并可带 ``raw_input`` 原文；v2 的 ``input`` 是
    JSON **字符串**，且没有 ``raw_input`` 字段——原文在这里直接用作 input。
    """
    payload = tool_input if isinstance(tool_input, dict) else {}
    if raw_input is None:
        raw_input = json.dumps(payload, ensure_ascii=False)
    if V2:
        from agentscope.message import ToolCallBlock

        return ToolCallBlock(
            type="tool_call",
            id=block_id,
            name=name,
            input=raw_input,
        )
    from agentscope.message import ToolUseBlock

    return ToolUseBlock(  # type: ignore[call-arg]
        type="tool_use",
        id=block_id,
        name=name,
        input=payload,
        raw_input=raw_input,
    )


# ── 同名工厂: 让 v1 写法的构造代码零改动 ─────────────────────────────
# 业务里大量写着 ImageBlock(type="image", source={...}) 这种 v1 形态,
# 逐处改写风险高。这里在 v2 下提供**同名**工厂, 负责补 media_type、
# 给裸路径补 file:// scheme、把 tool_use 的 dict input 转成 JSON 字符串。


def _media_factory(kind: str):
    def _factory(**kwargs: Any) -> Any:
        raw = dict(kwargs.get("source") or {})
        url = raw.get("url", "")
        media_type = raw.get("media_type") or guess_media_type(url)
        return make_media_block(kind, url, media_type)

    _factory.__name__ = kind.capitalize() + "Block"
    _factory.__qualname__ = _factory.__name__
    return _factory


if V2:  # pragma: no cover - 由 as2-lab 容器覆盖
    ImageBlock = _media_factory("image")
    AudioBlock = _media_factory("audio")
    VideoBlock = _media_factory("video")

    def ToolUseBlock(**kwargs: Any) -> Any:  # noqa: N802 - 对齐 v1 命名
        """v1 形态的 ToolUseBlock(...) 转成 v2 ToolCallBlock。"""
        return make_tool_use_block(
            block_id=str(kwargs.get("id", "")),
            name=str(kwargs.get("name", "")),
            tool_input=kwargs.get("input") or {},
            raw_input=kwargs.get("raw_input"),
        )

else:  # pragma: no cover - v1 分支: 透传真品
    from agentscope.message import (  # type: ignore
        AudioBlock,
        ImageBlock,
        ToolUseBlock,
        VideoBlock,
    )

__all__ = __all__ + ["ImageBlock", "AudioBlock", "VideoBlock", "ToolUseBlock"]
