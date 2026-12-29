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

"""API router for sending messages to channels."""
from __future__ import annotations

import logging
import uuid
from typing import Optional

from coapis.compat.runtime_exceptions import (
    AppBaseException,
)
from coapis.foundation.message_bus import MessageEvent, publish_message
from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/messages", tags=["messages"])


def _get_multi_agent_manager(request: Request):
    """Get MultiAgentManager from app state.

    Args:
        request: FastAPI request object

    Returns:
        MultiAgentManager instance

    Raises:
        HTTPException: If manager not initialized
    """

    if not hasattr(request.app.state, "multi_agent_manager"):
        raise HTTPException(
            status_code=500,
            detail="MultiAgentManager not initialized",
        )
    return request.app.state.multi_agent_manager


class SendMessageRequest(BaseModel):
    """Request model for sending a message to a channel."""

    model_config = ConfigDict(populate_by_name=True)

    channel: str = Field(
        ...,
        description=(
            "Target channel (e.g., console, dingtalk, feishu, discord)"
        ),
    )
    target_user: str = Field(
        ...,
        description="Target user ID in the channel",
    )
    target_session: str = Field(
        ...,
        description="Target session ID in the channel",
    )
    text: str = Field(
        ...,
        description="Text message to send",
    )


class SendMessageResponse(BaseModel):
    """Response model for send message endpoint."""

    success: bool = Field(
        ...,
        description="Whether the message was sent successfully",
    )
    message: str = Field(
        ...,
        description="Status message",
    )


@router.post("/send", response_model=SendMessageResponse)
async def send_message(
    request: SendMessageRequest,
    http_request: Request,
    x_agent_id: Optional[str] = Header(None, alias="X-Agent-Id"),
) -> SendMessageResponse:
    """Send a text message to a channel.

    This endpoint allows agents to proactively send messages to users
    via configured channels.

    Args:
        request: Message send request with channel, target, and text
        http_request: FastAPI request object (for accessing app state)
        x_agent_id: Agent ID from X-Agent-Id header (defaults to "default")

    Returns:
        SendMessageResponse with success status

    Raises:
        HTTPException: If channel not found or send fails

    Example:
        ```bash
        curl -X POST "http://localhost:8088/api/messages/send" \\
          -H "Content-Type: application/json" \\
          -H "X-Agent-Id: my_bot" \\
          -d '{
            "channel": "console",
            "target_user": "alice",
            "target_session": "session_001",
            "text": "Hello from my_bot!"
          }'
        ```
    """
    # Get agent ID (default to "default" if not provided)
    agent_id = x_agent_id or "default"

    # Get multi-agent manager from app state (via request)
    multi_agent_manager = _get_multi_agent_manager(http_request)

    # ── Identity binding (naming unification) ─────────────────────────
    # ``X-Agent-Id`` is caller-supplied and a ``user:`` id names its owner, so
    # this endpoint used to hand *any* named agent to the caller: with no
    # ``username`` passed, ``user:alice`` resolved to alice's own workspace and
    # the send ran inside it.  Bind the request to the authenticated caller:
    # "default" is the caller's own default agent, an id naming somebody else
    # is refused, and the caller is passed through so get_agent()'s ownership
    # check actually runs.
    from ..multi_agent_manager import owner_of
    from ...constant import user_agent_id

    caller = getattr(http_request.state, "username", None)
    if agent_id == "default" and caller:
        agent_id = user_agent_id(caller)
    owner = owner_of(agent_id)
    if owner and caller and owner != caller:
        raise HTTPException(
            status_code=403,
            detail=(
                f"Agent '{agent_id}' belongs to '{owner}', "
                f"not to caller '{caller}'"
            ),
        )

    # Get workspace for the agent
    try:
        workspace = await multi_agent_manager.get_agent(
            agent_id,
            username=caller if owner else None,
        )
    except (ValueError, AppBaseException) as e:
        logger.error("Agent not found: %s", e)
        raise HTTPException(
            status_code=404,
            detail=f"Agent not found: {agent_id}",
        ) from e
    except Exception as e:
        logger.error("Failed to get agent workspace: %s", e, exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to get agent workspace: {str(e)}",
        ) from e

    # Get channel manager from workspace
    channel_manager = workspace.channel_manager
    if not channel_manager:
        raise HTTPException(
            status_code=500,
            detail=f"Channel manager not initialized for agent {agent_id}",
        )

    # Log the send request
    agent_info = f" (agent: {x_agent_id})" if x_agent_id else ""
    logger.info(
        "API send_message%s: channel=%s user=%s session=%s text_len=%d",
        agent_info,
        request.channel,
        request.target_user[:40] if request.target_user else "",
        request.target_session[:40] if request.target_session else "",
        len(request.text),
    )

    # Send the message via channel manager
    try:
        await channel_manager.send_text(
            channel=request.channel,
            user_id=request.target_user,
            session_id=request.target_session,
            text=request.text,
            meta={"agent_id": x_agent_id} if x_agent_id else None,
        )

        # 消息中心归集（2026-12-22 W2 · 渠道回执）：推送动作由渠道完成
        # （消息中心不反向依赖渠道），这里只归集一张「已送达」回执。
        # 接收人=调用方用户名（平台身份，企业版 sink 可解析）；无调用方
        # 身份时 best-effort 落目标用户。source_ref=目标会话 → 前端可拼
        # /chat/<session> 回到现场。
        publish_message(
            MessageEvent(
                key=str(uuid.uuid4()),
                user=str(caller or request.target_user or ""),
                title=f"主动推送：{request.channel}",
                summary=(request.text or "")[:80],
                content=(
                    f"渠道：{request.channel}\n"
                    f"目标用户：{request.target_user}\n"
                    f"目标会话：{request.target_session}\n"
                    f"内容长度：{len(request.text or '')}"
                ),
                business_type="ai_agent_task",
                status="completed",
                priority="low",
                source_type="channel_send",
                source_ref=request.target_session or "",
                extra={
                    "channel": request.channel,
                    "target_user": request.target_user,
                    "agent_id": agent_id,
                    "text_len": len(request.text or ""),
                },
            )
        )

        return SendMessageResponse(
            success=True,
            message=f"Message sent successfully to {request.channel}",
        )

    except KeyError as e:
        logger.warning("Channel not found: %s", e)
        # 归集失败回执（渠道不存在）：失败也要留痕，用户才知道没发出去。
        publish_message(
            MessageEvent(
                key=str(uuid.uuid4()),
                user=str(caller or request.target_user or ""),
                title=f"主动推送失败：{request.channel}",
                summary=f"渠道不存在：{request.channel}"[:200],
                business_type="ai_agent_task",
                status="failed",
                priority="medium",
                source_type="channel_send",
                source_ref=request.target_session or "",
                extra={
                    "channel": request.channel,
                    "target_user": request.target_user,
                    "agent_id": agent_id,
                },
            )
        )
        raise HTTPException(
            status_code=404,
            detail=f"Channel not found: {request.channel}",
        ) from e

    except Exception as e:
        logger.error(
            "Failed to send message to %s: %s",
            request.channel,
            e,
            exc_info=True,
        )
        # 归集失败回执（发送异常）
        publish_message(
            MessageEvent(
                key=str(uuid.uuid4()),
                user=str(caller or request.target_user or ""),
                title=f"主动推送失败：{request.channel}",
                summary=f"发送失败：{e}"[:200],
                business_type="ai_agent_task",
                status="failed",
                priority="medium",
                source_type="channel_send",
                source_ref=request.target_session or "",
                extra={
                    "channel": request.channel,
                    "target_user": request.target_user,
                    "agent_id": agent_id,
                },
            )
        )
        raise HTTPException(
            status_code=500,
            detail=f"Failed to send message: {str(e)}",
        ) from e
