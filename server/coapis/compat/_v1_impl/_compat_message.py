# -*- coding: utf-8 -*-
"""消息块类型承接件 —— 供内迁的 v1 内核使用，v1/v2 两侧都必须可导入。

为什么必须单独一个文件：``compat/blocks.py`` 的职责是"媒体块的 2.x 构造工厂"，
它不导出 ``TextBlock`` / ``ToolResultBlock``；而内核文件需要的是**一次性拿到
7 个 v1 名字**。这里统一收口。

实测依据（as2-lab / agentscope 2.0.12）：
- 2.x 的 ``agentscope.message`` 有 ``TextBlock`` / ``ToolResultBlock`` /
  ``ToolCallBlock``，没有 ``ToolUseBlock`` / ``AudioBlock`` / ``ImageBlock`` /
  ``VideoBlock``；
- 内迁的 ``v1_react_agent.py`` 对这些名字**只有构造调用（27 处），没有任何
  isinstance 判定**（唯一 isinstance 是 ``Msg``），所以沿用 blocks.py 的
  工厂式承接不会静默失效。该结论由 scripts/as2_b2_invariants_check.py 锁死，
  改动内核若引入 isinstance，闸门会红。

注意 ``ToolUseBlock``：v2 改名 ``ToolCallBlock`` 且字段由 ``input`` 改 ``input``
保持，故 v2 侧直接复用 v2 的模型工厂，不自行编造 type 字段。
"""
from __future__ import annotations

from ..msg import Msg  # noqa: F401  稳定再导出：内核只要一个两侧都通的 Msg

try:  # agentscope 1.x
    from agentscope.message import (  # noqa: F401
        Msg,
        TextBlock,
        ToolUseBlock,
        ToolResultBlock,
        AudioBlock,
        ImageBlock,
        VideoBlock,
    )

    IS_V1_MESSAGE = True

except ImportError:  # agentscope 2.x：缺失的名字由本地模型补齐
    from typing import Any, Literal

    from pydantic import BaseModel

    from agentscope.message import TextBlock, ToolResultBlock, ToolCallBlock

    IS_V1_MESSAGE = False

    ToolUseBlock = ToolCallBlock
    """v1 的 tool_use 在 2.x 改名 tool_call，模型同源，直接换名复用。"""

    class AudioBlock(BaseModel):
        """The audio content block（字段对齐 1.0.21）。"""

        type: Literal["audio"] = "audio"
        source: Any

    class ImageBlock(BaseModel):
        """The image content block（字段对齐 1.0.21）。"""

        type: Literal["image"] = "image"
        source: Any

    class VideoBlock(BaseModel):
        """The video content block（字段对齐 1.0.21）。"""

        type: Literal["video"] = "video"
        source: Any
        bbox: list[float] | None = None


__all__ = [
    "Msg",
    "TextBlock",
    "ToolUseBlock",
    "ToolResultBlock",
    "AudioBlock",
    "ImageBlock",
    "VideoBlock",
    "IS_V1_MESSAGE",
]
