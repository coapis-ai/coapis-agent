"""跨版本适配层。目前只有 agentscope 一处需要。

业务代码禁止直连 ``agentscope.*`` 的易变符号，一律从这里 import。
"""
from .agentscope_v2 import (
    Base64Source,
    prepare_model_inputs,
    URLSource,
    DataBlock,

    TokenCounterBase,

    CharTokenCounter,
    DATA_TYPES,
    TEXT_TYPE,
    THINKING_TYPE,
    TOOL_RESULT_TYPE,
    TOOL_USE_TYPE,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    V2,
    block_field,
    block_type,
    iter_blocks,
    msg_to_dict,
    normalize_tool_use,
    tool_result_payload,
    tool_use_input,
    v2_media_type,
)
from .blocks import (
    AudioBlock,
    ImageBlock,
    ToolUseBlock,
    VideoBlock,
    guess_media_type,
    make_base64_media_block,
    make_media_block,
    make_tool_use_block,
)
from .memory import InMemoryMemory, MemoryBase, MemoryMark
from .msg import Msg, NativeMsg, is_msg, normalize_content, promote_msg
from .pipeline import stream_printing_messages

__all__ = [
    "AudioBlock",
    "Base64Source",
    "CharTokenCounter",
    "DataBlock",
    "TextBlock",
    "prepare_model_inputs",
    "DATA_TYPES",
    "ImageBlock",
    "InMemoryMemory",
    "MemoryBase",
    "MemoryMark",
    "Msg",
    "NativeMsg",
    "TEXT_TYPE",
    "THINKING_TYPE",
    "TOOL_RESULT_TYPE",
    "TOOL_USE_TYPE",
    "TokenCounterBase",
    "ToolUseBlock",
    "URLSource",
    "V2",
    "VideoBlock",
    "block_field",
    "block_type",
    "guess_media_type",
    "is_msg",
    "iter_blocks",
    "make_base64_media_block",
    "make_media_block",
    "make_tool_use_block",
    "msg_to_dict",
    "normalize_content",
    "normalize_tool_use",
    "promote_msg",
    "stream_printing_messages",
    "tool_result_payload",
    "tool_use_input",
]


# 2.x：本层的 dict 形块在官方 formatter 里 ``isinstance`` 认不出，会被整条丢掉
# （实测网关 400）。解法不是去补丁官方库，而是在**出站边界**把消息转成 2.x
# 要求的原生形状：见 :mod:`coapis.compat.native_blocks` 的 ``native_messages``，
# 调用点是 ``OpenAIChatModelCompatV2.__call__`` 与 structured_output 钩子。
# 这里不再向 agentscope 注入任何东西，避免污染第三方库的全局行为。
