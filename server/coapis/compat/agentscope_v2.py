"""跨 agentscope 版本的唯一适配层。

背景
----
agentscope 1.x → 2.x 把一批 v1 公开接面改名或删掉了。本模块把这些差异收敛到
**一个**文件里；业务代码一律从这里 import，禁止再直连 ``agentscope.*`` 的易变符号。

约定
----
- 块**类型字符串**用常量（``TOOL_USE_TYPE`` 等），禁止散写 ``== "tool_use"`` 字面量；
- 块的**读写**走本模块的函数（``tool_use_input`` / ``make_data_block`` 等），
  因为 v2 的 ``ToolCallBlock.input`` 是 ``str`` 而 v1 是 ``dict``，直取会静默出错；
- 判版本用 ``V2`` 布尔，不要判字符串。

版本事实（实测 1.0.21 / 2.0.12）
--------------------------------
=========================================  ==================  =====================
v1 接面                                     v1                v2
=========================================  ==================  =====================
agentscope.token.{CharTokenCounter,        存在               整模块删除
                    TokenCounterBase}                                             
agentscope.message.ToolUseBlock            type=tool_use       改名 ToolCallBlock
                                                             type=tool_call
                                                             input: dict -> str
agentscope.message.{Image,Audio,Video}     三个类型            合并为 DataBlock
                                                             type=data
agentscope.message.ToolResultBlock         content             output + state
                                                             + metadata
Msg.to_dict()                              有                  无（model_dump）
agentscope.agent.ReActAgent                有                  无（Agent+ReActConfig）
agentscope.{memory,plan,session,module}    有                  整模块删除
=========================================  ==================  =====================
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable

import agentscope

#: agentscope 主版本 >= 2
V2: bool = int(agentscope.__version__.split(".")[0]) >= 2

__all__ = [
    "V2",
    "TOOL_USE_TYPE",
    "TOOL_RESULT_TYPE",
    "TEXT_TYPE",
    "URLSource",
    "THINKING_TYPE",
    "DATA_TYPES",
    "tool_use_input",
    "tool_result_payload",
    "iter_blocks",
    "block_type",
    "block_field",
    "msg_to_dict",
    "normalize_tool_use",
    "TokenCounterBase",
    "Base64Source",
    "CharTokenCounter",
]

if V2:
    from agentscope.message import (  # type: ignore
        DataBlock,
        TextBlock,
        ThinkingBlock,
        ToolCallBlock,
        ToolResultBlock,
    )

    TOOL_USE_TYPE = "tool_call"
    TOOL_RESULT_TYPE = "tool_result"
    TEXT_TYPE = "text"
    THINKING_TYPE = "thinking"
    #: v2 把 image/audio/video 合并成单一 data 类型
    DATA_TYPES = frozenset({"data"})
    _MEDIA_TO_V2 = {"image": "data", "audio": "data", "video": "data"}
else:  # pragma: no cover - v1 分支, 升级期在 main 上跑
    from agentscope.message import (  # type: ignore
        AudioBlock,
        ImageBlock,
        TextBlock,
        ThinkingBlock,
        ToolResultBlock,
        ToolUseBlock,
        VideoBlock,
    )

    TOOL_USE_TYPE = "tool_use"
    TOOL_RESULT_TYPE = "tool_result"
    TEXT_TYPE = "text"
    THINKING_TYPE = "thinking"
    DATA_TYPES = frozenset({"image", "audio", "video"})
    _MEDIA_TO_V2 = {}


# 媒体 source 类型: v1/v2 同名同义, 直接透传
from agentscope.message import Base64Source, URLSource  # noqa: E402


# ── 通用块访问 ─────────────────────────────────────────────────────────


def _infer_block_type(block: dict) -> str:
    """存量数据里块 dict 可能不带 ``type`` 键(实测 v1 存的就是 ``{"text": "..."}``),
    取不到 type 会导致内容读不出来。按字段特征推断。
    """
    if "text" in block:
        return TEXT_TYPE
    if "thinking" in block:
        return THINKING_TYPE
    if "input" in block and "name" in block:
        return TOOL_USE_TYPE
    if "output" in block or ("content" in block and "id" in block):
        return TOOL_RESULT_TYPE
    if "source" in block:
        return "data"
    return ""


def block_type(block: Any) -> str:
    """块的 ``type`` 字段, dict / pydantic 实例都能取。

    dict 缺 ``type`` 时按字段推断(见 :func:`_infer_block_type`)。
    """
    if isinstance(block, dict):
        raw = str(block.get("type", ""))
        return raw or _infer_block_type(block)
    return str(getattr(block, "type", ""))


def block_field(block: Any, name: str, default: Any = None) -> Any:
    """取块字段, 屏蔽 dict / pydantic 的差异。"""
    if isinstance(block, dict):
        return block.get(name, default)
    return getattr(block, name, default)


def _norm_str_blocks(blocks: list) -> list:
    """裸字符串块升成 text block —— 尺子卸场时的脏历史保底（B7 单轨）.

    单轨后 compat 尺子默认卸场（原生内核要求，W1.2 实证），原生 getter
    无参调用会原样返回 content 里混着的裸字符串；本函数保证 iter_blocks
    在尺子装/卸两态下都不丢、不崩脏历史（2026-12-02 空气泡事故的回归锁）。
    尺子在场时 getter 已归一，此处为无副作用透传。
    """
    out = []
    for block in blocks:
        if isinstance(block, str):
            if block.strip():
                out.append({"type": "text", "text": block})
        else:
            out.append(block)
    return out


def iter_blocks(msg: Any) -> list[Any]:
    """取一条消息的内容块列表（v1/v2 通用，且对脏历史免疫）。

    历史消息可能由旧版本落库后反序列化而来，``content`` 里会混进裸字符串。
    v2 原生 ``Msg.get_content_blocks()`` 在推导块类型时对 str 取 ``.type``，
    直接抛 ``AttributeError``（v1 会把 str 归一成 text block）。这里必须把
    ``AttributeError`` 也接住并退回直读 content，否则一轮正常聊天会在
    记忆压缩阶段崩成 ``MODEL_EXECUTION_FAILED``，前端只剩空气泡。
    """
    getter = getattr(msg, "get_content_blocks", None)
    content = block_field(msg, "content", None)
    # 纯字符串 content 必须在调用原生 getter 之前拦下：v1 会把它归一成
    # [{"type":"text",...}]，而 v2 的 getter 会逐字符展开成 ['只','有',...]，
    # 于是"提取回复文本"这类逻辑会拿到一堆单字。
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if callable(getter):
        try:
            return _norm_str_blocks(list(getter()))
        except (TypeError, AttributeError):
            pass
    if content is None:
        return []
    if isinstance(content, str):
        return []
    if isinstance(content, Iterable):
        return _norm_str_blocks(list(content))
    return []


def msg_to_dict(msg: Any) -> dict:
    """消息序列化成 dict（v1 用 ``to_dict()``, v2 用 ``model_dump()``）。"""
    to_dict = getattr(msg, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    dump = getattr(msg, "model_dump", None)
    if callable(dump):
        return dump(mode="json")
    raise TypeError(f"{type(msg).__name__} 无法序列化为 dict")


# ── tool_use: v2 改名 ToolCallBlock 且 input 变 str ────────────────────


def normalize_tool_use(block: Any) -> str:
    """把 v1 的 ``tool_use`` 归一成 v2 的 ``tool_call``（v1 上原样返回）。"""
    if not V2:  # pragma: no cover
        return block
    return "tool_call" if block in ("tool_use", "tool_call") else block


def tool_use_input(block: Any) -> dict:
    """读取工具调用的入参 dict。

    v1: ``block["input"]`` 本来就是 dict。
    v2: ``ToolCallBlock.input`` 是 **JSON 字符串**，必须解析；解析不了返回 {}。
    """
    raw = block_field(block, "input")
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def tool_result_payload(block: Any) -> Any:
    """工具结果内容: v1 在 ``content``, v2 在 ``output``。"""
    if V2:
        return block_field(block, "output")
    return block_field(block, "content")


# ── token 计数器: v2 整模块删除, 自建 ──────────────────────────────────


def _flat_text(value: Any) -> str:
    """把任意形态的内容（str / dict / pydantic 块 / 列表）拉平成可计数文本。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return "".join(_block_text(v) for v in value)
    if isinstance(value, dict):
        return _block_text(value)
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001 - 计数场景不外抛
        return str(value)


def _block_text(block: Any) -> str:
    """块内可计数文本：兼容 v1 的 dict 块与 v2 的 pydantic 块。"""
    if isinstance(block, str):
        return block
    chunks: list[str] = []
    if isinstance(block, dict):
        for key in ("text", "thinking"):
            val = block.get(key)
            if val:
                chunks.append(str(val))
        for key in ("input", "output"):
            val = block.get(key)
            if val:
                chunks.append(_flat_text(val))
    else:
        for key in ("text", "thinking", "input", "output"):
            val = getattr(block, key, None)
            if val:
                chunks.append(_flat_text(val))
    return "".join(chunks)


def _msg_content(msg: Any) -> Any:
    """取消息 content，兼容 dict 与对象两种形态。"""
    if isinstance(msg, dict):
        return msg.get("content", "")
    return getattr(msg, "content", "")


def _text_len(value: Any) -> int:
    return len(_flat_text(value))


async def prepare_model_inputs(
    formatter: Any,
    msgs: Any,
) -> tuple[Any, Any]:
    """返回 ``(count_input, model_input)``，两版语义各自正确。

    这是"喂模型前要什么"的**唯一**决策点，别再在各调用点各写一套：

    * v1：``chat_model(...)`` 要吃 formatter 产出的 **dict 列表**，直传
      ``Msg`` 会被底层拒。
    * v2：``OpenAIChatModel.__call__(messages: list[Msg])`` —— 模型自持
      formatter 并在内部格式化，直传 **Msg 对象**；再传 dict 会在
      ``assert_list_of_msgs`` 炸 ``Expected Msg object, got dict``（实测）。

    token 计数在两版都用 formatter 产物（v2 的产物是 pydantic 对象，
    计数器已能认），所以这里只 format 一次，两路共用。
    """
    formatted = await formatter.format(msgs)
    if V2:
        from .native_blocks import native_messages

        return formatted, native_messages(msgs)
    return formatted, formatted


async def model_input_for(
    formatter: Any,
    msgs: list,
) -> Any:
    """Return the object to hand to ``model(...)`` for the running SDK.

    agentscope 2.x ``ChatModelBase.__call__`` accepts ``Msg`` objects only
    and calls its formatter internally, while 1.x accepts the wire form the
    formatter produces. Any site that hand-rolls ``await formatter.format``
    and passes the result to a model dies with ``TypeError: Expected Msg
    object, got dict`` on 2.x. This helper keeps both runtimes on one call
    site so the boundary conversion cannot be forgotten.
    """
    _, model_input = await prepare_model_inputs(formatter, msgs)
    return model_input


def set_invocation_id(msg: Any, value: Any) -> None:
    """Attach a provider call id to a message on both SDK generations.

    agentscope 1.x carried ``invocation_id`` as a message field, while 2.x
    ``Msg`` is a strict pydantic model that raises on unknown attributes.
    The id still matters downstream (cost reconciliation), so it lands in
    ``metadata`` when the object refuses the attribute.
    """
    if msg is None or value is None:
        return
    try:
        msg.invocation_id = value
        return
    except Exception:  # noqa: BLE001 - strict model in 2.x
        pass
    try:
        meta = getattr(msg, "metadata", None)
        if isinstance(meta, dict):
            meta["invocation_id"] = value
    except Exception:  # noqa: BLE001 - best effort, never break the loop
        pass


def get_invocation_id(msg: Any) -> Any:
    """Read back what :func:`set_invocation_id` wrote, either generation."""
    if msg is None:
        return None
    try:
        value = getattr(msg, "invocation_id", None)
    except Exception:  # noqa: BLE001
        value = None
    if value:
        return value
    meta = getattr(msg, "metadata", None) or {}
    if isinstance(meta, dict):
        return meta.get("invocation_id")
    return None


if V2:

    class TokenCounterBase:  # noqa: D101 - 接口占位, 与 v1 同名同责
        async def count(
            self, messages: list[dict],  # noqa: ARG002 - 接口签名
            **kwargs: Any,  # noqa: ARG002
        ) -> int:
            raise NotImplementedError

    class CharTokenCounter(TokenCounterBase):
        """按字符数估算 token（v2 无内置计数器, 行为对齐 v1 的粗略语义）。"""

        def __init__(self, factor: float = 1.0) -> None:
            self._factor = factor

        async def count(
            self,
            messages: Any,
            **kwargs: Any,  # noqa: ARG002
        ) -> int:
            # 入参形态在两版里不一样：v1 的 formatter 产出 dict，v2 的产出
            # pydantic 消息对象、块也是 pydantic 模型。只按 dict 取值的旧写法
            # 在 v2 下恒得 0 —— 上下文压缩据此会误判"内容极小"而永不触发，
            # 属于静默失效，必须两种形态都认。
            total = 0
            for msg in messages or []:
                total += _text_len(_msg_content(msg))
            return int(total * self._factor)

else:  # pragma: no cover - v1 分支
    from agentscope.token import (  # type: ignore
        CharTokenCounter,
        TokenCounterBase,
    )


# ── ChatResponse: v2 新增必填 is_last, v1 没有 ────────────────────────


if V2:
    from agentscope.model._model_response import ChatResponse as _V2ChatResponse

    class ChatResponse(_V2ChatResponse):  # type: ignore[misc, no-redef]
        """v1 兼容接面：``is_last`` 缺省为 ``True``。"""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs.setdefault("is_last", True)
            super().__init__(*args, **kwargs)
else:  # pragma: no cover - v1 分支, 升级期在 main 上跑
    from agentscope.model._model_response import ChatResponse  # noqa: F401


# ── 媒体块: v2 合并为 DataBlock ────────────────────────────────────────


def v2_media_type(v1_type: str) -> str | None:
    """image/audio/video -> v2 的 data；非媒体返回 None。"""
    return _MEDIA_TO_V2.get(v1_type)


__all__.extend([
    "v2_media_type",
    "TextBlock",
    "ThinkingBlock",
    "ToolResultBlock",
    "ChatResponse",
])
