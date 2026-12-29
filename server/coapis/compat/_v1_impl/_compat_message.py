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

    # v2: v1 内核有三十多处 ``Msg(name, content, role)`` 位置调用，而 2.x 的
    # ``agentscope.message.Msg`` 是 pydantic BaseModel，``__init__(self, /, **data)``
    # 不接受位置参数。实测直接调用抛
    # ``BaseModel.__init__() takes 1 positional argument but 4 were given``，
    # 并被 runtime 包成 ``MODEL_EXECUTION_FAILED`` —— 用户侧表现为聊天无回复。
    #
    # 兼容实现唯一地住在 ``coapis.compat.msg``（V2 分支的 ``class Msg(_BaseMsg)``）。
    # 但**不能在导入期** ``from ..msg import Msg``：本模块处在 compat 包的循环导入链上，
    # 那一刻 ``coapis.compat.msg`` 可能还没执行到 ``if V2:`` 的子类定义，于是绑到原生类
    # （``normalize_content`` 定义得更早，所以它能正常拿到——这正是该窗口的判据）。
    # 因此这里只在运行期解析真正实现，导入期不绑定任何跨模块状态。
    def _real_msg():
        from coapis.compat.msg import Msg as _msg_cls

        return _msg_cls

    class _MsgProxyMeta(type):
        def __instancecheck__(cls, instance):
            # 尺子必须是"消息身份"，不是"compat 子类身份"：compat.Msg 是原生
            # Msg 的子类，只判子类会把框架自己造的原生消息漏判为"非消息"，
            # 上游随之掉进 str() 兜底，把 repr 写进正文并伪造 role。
            from ..msg import is_msg

            return is_msg(instance)

        def __subclasscheck__(cls, subclass):
            return issubclass(subclass, _real_msg())

        def __getattr__(cls, name):
            # 类属性（model_fields 之类）同样转发到真正实现
            return getattr(_real_msg(), name)

    class Msg(metaclass=_MsgProxyMeta):  # type: ignore[misc]
        """惰性转发到 ``coapis.compat.msg.Msg``，规避导入期半初始化。"""

        def __new__(cls, *args, **kwargs):
            return _real_msg()(*args, **kwargs)


def is_msg(obj: Any) -> bool:
    """消息身份唯一尺子（转发 coapis.compat.msg.is_msg）。"""
    from ..msg import is_msg as _f

    return _f(obj)


def promote_msg(obj: Any) -> Any:
    """把消息样对象提升为 compat.Msg（转发，绝不 str()）。"""
    from ..msg import promote_msg as _f

    return _f(obj)


__all__ = [
    "Msg",
    "is_msg",
    "promote_msg",
    "TextBlock",
    "ToolUseBlock",
    "ToolResultBlock",
    "AudioBlock",
    "ImageBlock",
    "VideoBlock",
    "IS_V1_MESSAGE",
]
