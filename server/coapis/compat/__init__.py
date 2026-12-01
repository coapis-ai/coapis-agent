"""跨版本适配层。目前只有 agentscope 一处需要。

业务代码禁止直连 ``agentscope.*`` 的易变符号，一律从这里 import。
"""
from .agentscope_v2 import (
    Base64Source,
    URLSource,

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
    make_media_block,
    make_tool_use_block,
)
from .memory import InMemoryMemory, MemoryBase, MemoryMark
from .msg import Msg, normalize_content
from .pipeline import stream_printing_messages

__all__ = [
    "AudioBlock",
    "Base64Source",
    "CharTokenCounter",
    "DATA_TYPES",
    "ImageBlock",
    "InMemoryMemory",
    "MemoryBase",
    "MemoryMark",
    "Msg",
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
    "iter_blocks",
    "make_media_block",
    "make_tool_use_block",
    "msg_to_dict",
    "normalize_content",
    "normalize_tool_use",
    "stream_printing_messages",
    "tool_result_payload",
    "tool_use_input",
]
