# -*- coding: utf-8 -*-
"""agent-client-protocol（ACP）session/update 工厂兼容层.

为什么需要这一层（实测 2026-12-06，acp 1.1.0）
---------------------------------------------
``agents/acp/server.py`` 按旧版（acp < 1.1）的公开工厂写：

    from acp import (
        start_tool_call, text_block, tool_content,
        update_agent_message, update_agent_thought, update_tool_call,
        SetSessionModelResponse,
    )

升级到 ``agent-client-protocol==1.1.0`` 后这 7 个符号**全部消失**，
``import coapis.agents.acp`` 直接 ImportError；而 ``agents/acp/__init__.py``
第 28 行就 ``from .server import ...``，CLI 入口 ``coapis acp``
（``cli/acp_cmd.py``）因此整体不可用。

1.1.0 并没有废除这个**能力**，只是把工厂换成了 pydantic 模型：

=========================  =============================================
旧工厂                      1.1.0 等价（acp.schema，实测 model_fields）
=========================  =============================================
``text_block(text)``        ``TextContentBlock(text=...)``（``type`` 判别字段
``tool_content(x)``         ``ContentToolCallContent(content=内容块)``
                            （``ToolCallProgress.content`` 的元素 tag 限四种：
                            ``content|diff|terminal|session``，故须包一层）
``update_agent_message(b)`` ``AgentMessageChunk(content=...)``
``update_agent_thought(b)`` ``AgentThoughtChunk(content=...)``
``start_tool_call(...)``    ``ToolCallStart(tool_call_id, title, status)``
``update_tool_call(...)``   ``ToolCallProgress(tool_call_id, status, content)``
``SetSessionModelResponse`` 能力被移除（改为 ``set_config_option``/providers）
=========================  =============================================

``AgentSideConnection.session_update(session_id, update=...)`` 的新签名与旧调用
点完全吻合（实测：``update`` 接受上面这些 chunk 的联合类型），所以只需要把
"构造"这一步换掉，发送侧一行都不用改。

策略：1.x 环境下 server.py 仍用原生工厂（行为零变化）；只有 ImportError
时才走本文件的等价实现。未知关键字一律透传，避免上游再加字段时又一次崩。
"""

from acp import schema as _schema

__all__ = [
    "text_block",
    "tool_content",
    "update_agent_message",
    "update_agent_thought",
    "start_tool_call",
    "update_tool_call",
    "session_notification",
]


def text_block(text):
    """纯文本内容块。"""
    return _schema.TextContentBlock(text=text)


def tool_content(content):
    """工具调用内容项。

    ``ToolCallProgress.content`` 的元素按 ``type`` 判别，合法 tag 只有
    ``content|diff|terminal|session``，所以纯文本必须再包一层 ``content``；
    字符串按文本块处理，已经包好的一律原样放行。
    """
    if isinstance(content, str):
        content = _schema.TextContentBlock(text=content)
    if isinstance(content, _schema.ContentToolCallContent):
        return content
    return _schema.ContentToolCallContent(content=content)


def update_agent_message(content):
    """正文分片通知。"""
    return _schema.AgentMessageChunk(content=content)


def update_agent_thought(content):
    """思考分片通知。"""
    return _schema.AgentThoughtChunk(content=content)


def start_tool_call(tool_call_id, title, status="in_progress", **extra):
    """工具开始。

    旧调用点传的是工具名；1.1.0 只有 ``title`` 是必填的展示字段，``name``
    可选，因此两个字段都给同一个值，展示与结构化信息都不丢。
    """
    return _schema.ToolCallStart(
        tool_call_id=tool_call_id,
        title=title,
        name=title,
        status=status,
        **extra,
    )


def update_tool_call(tool_call_id, status=None, content=None, **extra):
    """工具状态/产出更新（1.1.0 对应 ``ToolCallProgress``）。"""
    kwargs = {"tool_call_id": tool_call_id, **extra}
    if status is not None:
        kwargs["status"] = status
    if content is not None:
        kwargs["content"] = content
    return _schema.ToolCallProgress(**kwargs)


def session_notification(session_id, update):
    """一条 ``session/update`` 通知信封（1.1.0 对应 ``SessionNotification``）。

    旧工厂位置参数为 ``(session_id, update)``，调用点保持不变。
    """
    return _schema.SessionNotification(session_id=session_id, update=update)
