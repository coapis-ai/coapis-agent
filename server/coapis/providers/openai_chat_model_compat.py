# -*- coding: utf-8 -*-
# -*- coding: utf-8 -*-
# Copyright 2026 蜜蜂 & CoApis Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""OpenAI chat model compatibility wrappers."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any, AsyncGenerator, Type

from agentscope.model import OpenAIChatModel
from coapis.compat.agentscope_v2 import ChatResponse
from coapis.compat.native_blocks import native_messages
from coapis.compat.model_init import v1_openai_init_to_v2
from pydantic import BaseModel

from coapis.local_models.tag_parser import (
    parse_tool_calls_from_text,
    text_contains_tool_call_tag,
)


def _bget(block: Any, key: str, default: Any = None) -> Any:
    """读消息块字段：1.x 是 dict，2.0.12 是 pydantic 模型，两种都吃。

    实测（2026-12-02）：2.0.12 的 ``_parse_stream_response`` 产出的
    ``parsed.content`` 元素是 ``ThinkingBlock``/``TextBlock`` 等 pydantic
    实例，没有 ``.get``，直接 ``_bget(block, "type")`` 会 AttributeError。
    """
    if isinstance(block, dict):
        return block.get(key, default)
    return getattr(block, key, default)


def _bset(block: Any, key: str, value: Any) -> None:
    """写消息块字段（pydantic 实例允许 setattr，实测）。"""
    if isinstance(block, dict):
        block[key] = value
    else:
        setattr(block, key, value)


def _bpop(block: Any, key: str, default: Any = None) -> Any:
    """删并返回消息块字段。"""
    if isinstance(block, dict):
        return block.pop(key, default)
    value = getattr(block, key, default)
    try:
        delattr(block, key)
    except Exception:
        pass
    return value


def _clone_with_overrides(obj: Any, **overrides: Any) -> Any:
    """Clone a stream object into a mutable namespace with overrides."""
    data = dict(getattr(obj, "__dict__", {}))
    data.update(overrides)
    return SimpleNamespace(**data)


def _sanitize_tool_call(tool_call: Any) -> Any | None:
    """Normalize a tool call for parser safety, or drop it if unusable."""
    if not hasattr(tool_call, "index"):
        return None

    function = getattr(tool_call, "function", None)
    if function is None:
        return None

    has_name = hasattr(function, "name")
    has_arguments = hasattr(function, "arguments")

    raw_name = getattr(function, "name", "")
    if isinstance(raw_name, str):
        safe_name = raw_name
    elif raw_name is None:
        safe_name = ""
    else:
        safe_name = str(raw_name)

    raw_arguments = getattr(function, "arguments", "")
    if isinstance(raw_arguments, str):
        safe_arguments = raw_arguments
    elif raw_arguments is None:
        safe_arguments = ""
    else:
        try:
            safe_arguments = json.dumps(raw_arguments, ensure_ascii=False)
        except (TypeError, ValueError):
            safe_arguments = str(raw_arguments)

    if (
        has_name
        and has_arguments
        and isinstance(raw_name, str)
        and isinstance(
            raw_arguments,
            str,
        )
    ):
        return tool_call

    safe_function = SimpleNamespace(
        name=safe_name,
        arguments=safe_arguments,
    )
    return _clone_with_overrides(tool_call, function=safe_function)


def _sanitize_chunk(chunk: Any) -> Any:
    """Drop/normalize malformed tool-calls in a streaming chunk."""
    choices = getattr(chunk, "choices", None)
    if not choices:
        return chunk

    sanitized_choices: list[Any] = []
    changed = False

    for choice in choices:
        delta = getattr(choice, "delta", None)
        if delta is None:
            sanitized_choices.append(choice)
            continue

        raw_tool_calls = getattr(delta, "tool_calls", None)
        if not raw_tool_calls:
            sanitized_choices.append(choice)
            continue

        choice_changed = False
        sanitized_tool_calls: list[Any] = []
        for tool_call in raw_tool_calls:
            sanitized = _sanitize_tool_call(tool_call)
            if sanitized is not tool_call:
                choice_changed = True
            if sanitized is not None:
                sanitized_tool_calls.append(sanitized)

        if choice_changed:
            changed = True
            sanitized_delta = _clone_with_overrides(
                delta,
                tool_calls=sanitized_tool_calls,
            )
            sanitized_choice = _clone_with_overrides(
                choice,
                delta=sanitized_delta,
            )
            sanitized_choices.append(sanitized_choice)
            continue

        sanitized_choices.append(choice)

    if not changed:
        return chunk
    return _clone_with_overrides(chunk, choices=sanitized_choices)


def _strip_none_delta_attrs(delta: Any) -> None:
    """Drop ``None``-valued attributes from a streaming delta, in place.

    Ollama's OpenAI-compatible stream sends ``"audio": null`` on every
    delta.  agentscope's OpenAI model then evaluates
    ``"data" in chunk.delta.audio`` — membership on ``None`` raises
    ``TypeError: 'NoneType' object is not iterable``, which surfaces to
    the user as a bare ``Error: ...`` and kills the reply.  Deleting the
    attribute makes the library's ``"audio" in delta`` guard answer
    False, which is exactly the semantics of "no audio in this delta".
    """
    for name in list(getattr(delta, "__dict__", {}) or {}):
        if getattr(delta, name, None) is None:
            try:
                delattr(delta, name)
            except (AttributeError, TypeError):
                pass


def _sanitize_chunk_deltas(chunk: Any) -> None:
    """Scrub ``None`` attributes from *every* delta the library may read.

    The library reads ``chunk.choices[0].delta``; the structured
    ``ChatCompletion`` shape carries the delta under ``chunk.delta``.
    Both must be scrubbed, otherwise ``audio: null`` survives the
    sanitizer and the library crashes on it.
    """
    _strip_none_delta_attrs(getattr(chunk, "delta", None))
    for choice in getattr(chunk, "choices", None) or []:
        _strip_none_delta_attrs(getattr(choice, "delta", None))


def _sanitize_stream_item(item: Any) -> Any:
    """Sanitize either plain stream chunks or structured stream items."""
    if hasattr(item, "chunk"):
        chunk = item.chunk
        _sanitize_chunk_deltas(chunk)
        sanitized_chunk = _sanitize_chunk(chunk)
        if sanitized_chunk is chunk:
            return item
        return _clone_with_overrides(item, chunk=sanitized_chunk)

    _sanitize_chunk_deltas(item)
    return _sanitize_chunk(item)


class _SanitizedStream:
    """Proxy OpenAI async stream that sanitizes each emitted item and
    captures ``extra_content`` from tool-call chunks (used by Gemini
    thinking models to carry ``thought_signature``)."""

    def __init__(self, stream: Any):
        self._stream = stream
        self._ctx_stream: Any | None = None
        self.extra_contents: dict[str, Any] = {}

    async def __aenter__(self) -> "_SanitizedStream":
        self._ctx_stream = await self._stream.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: Any,
        exc: Any,
        tb: Any,
    ) -> bool | None:
        return await self._stream.__aexit__(exc_type, exc, tb)

    def __aiter__(self) -> "_SanitizedStream":
        return self

    async def __anext__(self) -> Any:
        if self._ctx_stream is None:
            raise StopAsyncIteration
        item = await self._ctx_stream.__anext__()
        self._capture_extra_content(item)
        return _sanitize_stream_item(item)

    def _capture_extra_content(self, item: Any) -> None:
        """Store ``extra_content`` keyed by tool-call id."""
        chunk = getattr(item, "chunk", item)
        choices = getattr(chunk, "choices", None) or []
        for choice in choices:
            delta = getattr(choice, "delta", None)
            if not delta:
                continue
            for tc in getattr(delta, "tool_calls", None) or []:
                tc_id = getattr(tc, "id", None)
                if not tc_id:
                    continue
                extra = getattr(tc, "extra_content", None)
                if extra is None:
                    model_extra = getattr(tc, "model_extra", None)
                    if isinstance(model_extra, dict):
                        extra = model_extra.get("extra_content")
                if extra:
                    self.extra_contents[tc_id] = extra


def _compat_meter_meta() -> dict:
    """底层 client 被直接借用时的计量元信息。

    取不到归属不阻断记账——台账宁可留 NULL 归属，也不要整条链路不入账。
    """
    meta = {"source": "evolution"}
    try:
        from ..config.session_context import (
            get_current_chat_id,
            get_current_session_id,
            get_current_user_id,
            get_current_username,
        )
        meta["user_id"] = get_current_user_id()
        meta["username"] = get_current_username()
        meta["session_id"] = get_current_session_id()
        meta["chat_id"] = get_current_chat_id()
    except Exception:  # noqa: BLE001 - 后台链路没有上下文是常态
        pass
    return meta


class OpenAIChatModelCompat(OpenAIChatModel):
    """OpenAIChatModel with robust parsing for malformed tool-call chunks
    and transparent ``extra_content`` (Gemini thought_signature) relay."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # 调用方（providers / 工厂）仍按 v1 签名传 model_name、api_key、
        # generate_kwargs、client_kwargs；2.x 的严格签名会直接 TypeError，
        # 所以在这里统一翻成 (credential, model, parameters)。
        args, kwargs = v1_openai_init_to_v2(args, kwargs)
        super().__init__(*args, **kwargs)
        # v1 时代到处读 ``model_name``，2.x 改名 ``model``——两个都留着。
        self.model_name = getattr(self, "model", None)
        # 进化引擎这类后台链路不走 agentscope 的 ``__call__``，而是直接抓
        # ``model.client.chat.completions.create`` 裸调 SDK——这条路绕过了记账
        # 包装器，实测台账 0 条。在底层 client 上装一次钩子，借用时即被计量；
        # 聊天主链走包装器，钩子看到去重标记会自动闭嘴，不会重复入账。
        try:
            from ..token_usage.recorder import with_usage_metering

            client = getattr(self, "client", None)
            if client is not None:
                self.client = with_usage_metering(client, _compat_meter_meta)
        except Exception:  # noqa: BLE001 - 装钩子失败宁可退回原 client
            pass
        # 2.x 里载荷由模型自己调 ``self.formatter`` 产出，装配点如果还是
        # agentscope 的裸 formatter，系统消息治理（把散落在中段的 system
        # 轮并进开头那条）就一次都不会触发：实测网关收到
        # [system, assistant, system, user]，服务端 Jinja 模板直接报
        # "System message must be at the beginning" 整条请求被打回。
        # 这里统一换成工厂那份带治理的 formatter，两代运行时共用同一出口规则。
        try:
            from ..agents.model_factory import (
                _create_file_block_support_formatter,
            )

            formatter = getattr(self, "formatter", None)
            if formatter is not None and not hasattr(
                type(formatter), "_coapis_native",
            ):
                self.formatter = _create_file_block_support_formatter(
                    type(formatter),
                )()
        except Exception:  # noqa: BLE001 - 装不上就保持原样，行为退回升级前
            pass

    async def __call__(
        self,
        messages,
        tools=None,
        tool_choice=None,
        **kwargs,
    ):
        """兼容 1.x 的 ``structured_model=`` 写法，内部改走 2.x 原生接口。

        agentscope 2.0.12 的 ``ChatModelBase.__call__`` 签名是
        ``(messages, tools, tool_choice, **kwargs)``，**没有**
        ``structured_model``；多出来的 kwarg 会被当作"透传给底层 API"
        一路塞进 OpenAI SDK，报 ``unexpected keyword argument``。
        结构化输出在新版本里是独立方法 ``generate_structured_output``，
        所以这里在入口处拦截并转接，调用方无需感知版本差异。
        """
        structured_model = kwargs.pop("structured_model", None)
        # 2.x formatter 用 isinstance 认块，compat 的 dict 块会被整条丢弃
        # （表现为发给网关的 messages 为空）。出口统一转原生块。
        messages = native_messages(messages)
        if structured_model is not None:
            from ..compat.structured_output import call_structured

            return await call_structured(
                self,
                messages,
                structured_model,
                **kwargs,
            )

        return await super().__call__(
            messages,
            tools=tools,
            tool_choice=tool_choice,
            **kwargs,
        )

    async def generate_structured_output(
        self,
        messages,
        structured_model,
        **kwargs,
    ):
        """同 ``__call__``：出口把 dict 块转成 2.x 原生块。"""
        return await super().generate_structured_output(
            native_messages(messages),
            structured_model,
            **kwargs,
        )

    # pylint: disable=too-many-branches
    # agentscope 2.0.12 的流式钩子叫 ``_parse_stream_response``；1.x 的
    # ``_parse_openai_stream_response`` 在新版里**已不存在**，覆写旧名等于
    # 死代码（工具调用畸形分片清洗、thinking/text 标签派生工具调用等
    # 健壮性逻辑会整体失效）。这里迁到新版钩子名。
    # 新版签名也没有 ``structured_model`` —— 结构化输出改走
    # ``generate_structured_output``，见本类 ``__call__``。
    async def _parse_stream_response(
        self,
        start_datetime: datetime,
        response: Any,
    ) -> AsyncGenerator[ChatResponse, None]:
        sanitized_response = _SanitizedStream(response)

        # Stable tag-extracted tool-call blocks across streaming chunks.
        # Keyed by positional strings so IDs stay consistent as chunks
        # accumulate.  Two sources: "thinking" blocks and plain "text" blocks.
        _think_tool_calls: dict[str, dict] = {}
        _text_tool_calls: dict[str, dict] = {}

        async for parsed in super()._parse_stream_response(
            start_datetime=start_datetime,
            response=sanitized_response,
        ):
            # Attach extra_content (Gemini thought_signature) to tool_use
            # blocks.
            if sanitized_response.extra_contents:
                for block in parsed.content:
                    if _bget(block, "type") != "tool_use":
                        continue
                    tool_id = _bget(block, "id")
                    if not isinstance(tool_id, str):
                        continue
                    ec = sanitized_response.extra_contents.get(tool_id)
                    if ec:
                        _bset(block, "extra_content", ec)

            # Check whether the response already carries structured tool_use
            # blocks (either from the model or from extra_content above).
            has_tool_use = any(
                _bget(b, "type") == "tool_use" for b in parsed.content
            )

            if has_tool_use:
                # Structured tool calls arrived — discard any tag-derived
                # ones, so we don't produce duplicates.
                _think_tool_calls.clear()
                _text_tool_calls.clear()
            else:
                # --- 1. Scan thinking blocks ---
                for block in parsed.content:
                    if _bget(block, "type") != "thinking":
                        continue
                    thinking_text = _bget(block, "thinking") or ""
                    if not text_contains_tool_call_tag(thinking_text):
                        continue

                    think_parsed = parse_tool_calls_from_text(thinking_text)
                    if not think_parsed.tool_calls:
                        continue

                    # Keep only the text before the first <tool_call>.
                    # Everything after is the model's simulated continuation
                    # (may include </tool_response>, </think> artefacts).
                    _bset(block, "thinking", think_parsed.text_before.strip())

                    _think_tool_calls = {
                        f"thinking_{i}": {
                            "type": "tool_use",
                            "id": f"think_call_{i}",
                            "name": ptc.name,
                            "input": ptc.arguments,
                            "raw_input": ptc.raw_arguments,
                        }
                        for i, ptc in enumerate(think_parsed.tool_calls)
                    }

                # --- 2. Scan text/content blocks ---
                # Some models emit <tool_call> tags directly in their
                # response text instead of (or in addition to) thinking.
                new_content: list | None = None
                for i, block in enumerate(parsed.content):
                    if _bget(block, "type") != "text":
                        continue
                    text = _bget(block, "text") or ""
                    if not text_contains_tool_call_tag(text):
                        continue

                    text_parsed = parse_tool_calls_from_text(text)
                    # Keep only text_before; discard the tag block and
                    # everything after (same rationale as thinking).
                    clean_text = text_parsed.text_before.strip()
                    _bset(block, "text", clean_text)

                    if text_parsed.tool_calls:
                        _text_tool_calls = {
                            f"text_{j}": {
                                "type": "tool_use",
                                "id": f"text_call_{j}",
                                "name": ptc.name,
                                "input": ptc.arguments,
                                "raw_input": ptc.raw_arguments,
                            }
                            for j, ptc in enumerate(text_parsed.tool_calls)
                        }

                    # If the text block is now empty, mark it for removal.
                    if not clean_text:
                        if new_content is None:
                            new_content = list(parsed.content)
                        new_content[i] = None  # type: ignore[index]

                if new_content is not None:
                    parsed.content = [b for b in new_content if b is not None]

                extra = list(_think_tool_calls.values()) + list(
                    _text_tool_calls.values(),
                )
                if extra:
                    parsed.content = list(parsed.content) + extra

            yield parsed
