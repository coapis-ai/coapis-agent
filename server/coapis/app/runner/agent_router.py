# -*- coding: utf-8 -*-
"""CoApis 自有 agent API 路由（B3 阶段二）。

替代对象
--------
此前 ``_app.py`` 用上游 ``agentscope_runtime.engine.app.AgentApp``（951 行）
造一个只为了拿 ``agent_app.router`` 的对象——实测其 ``router`` 上的 12 条路由
**全部来自上游**（容器内实数 12 条：``/process``、``/process/task``、
``/process/task/{id}``、``/health``、``/``、``/shutdown``、``/admin/*``、
4 条 OpenAPI 文档路由），而 CoApis 的 ``app.include_router`` 又把这些路径
在 ``/api/agent`` 前缀下重挂了一遍。

实测消费面（决定本模块只实现这些）
----------------------------------
* ``/process``：**活着且被真实调用**——``coapis/agents/tools/agent_management.py``
  的 5 个 ``@register_tool`` 工具经 ``stream_agent_chat`` 打 ``/agent/process``
  （该文件 282/307 行），是跨 agent 委派的通道；
* ``/process/task`` + ``/process/task/{id}``：同上，``agent_management.py``
  330/348 行打这两个；
* ``/health``：前端 ``client/src/api/modules/agent.ts::healthCheck`` 与
  ``proactive_responder`` 使用；
* ``/``（根）：前端 ``agentRoot()``；
* 上游的 ``/shutdown``、``/admin/shutdown``、``/admin/status``、
  ``/docs``/``/redoc``/``/openapi.json``：实测 CoApis 无调用方（前端未用、
  内部工具不打、CoApis 自己的 ``/api/health`` 才是健康检查真值），
  且 ``/shutdown`` 暴露停机能力属攻击面，**不搬**。

与上游的语义对齐
----------------
``/process`` 的 SSE 形态、``AgentResponse`` 帧序、任务态 dict
（``status``/``task_id``/``task_status``/``result``）逐条对齐上游
``_agent_process`` / ``_execute_stream_query_task`` / ``get_task_status``；
唯一差异是 CoApis 不做 ``session_id``/``user_id`` 兜底之外的额外注入，
也不起 celery worker（``enable_embedded_worker`` 在 CoApis 恒为 False）。
"""
from __future__ import annotations

import asyncio
import logging
import os
import uuid
from typing import Any, AsyncGenerator, Dict, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from coapis.compat.runtime_schemas import (
    AgentRequest,
    AgentResponse,
    Error,
    Message,
    RunStatus,
)

__all__ = ["build_agent_router"]

logger = logging.getLogger(__name__)


def _sse_pack(data: Any) -> str:
    """上游 SSE 行格式（``data: <json>\\n\\n``）。"""
    import json

    return f"data: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


from coapis.app.sse_keepalive import (  # shared keep-alive pump (wave-2 W2-1)
    aiter_with_keepalive,
    heartbeat_payload,
    heartbeat_seconds,
)

# Legacy names kept: call sites and tests still reference them.
_heartbeat_seconds = heartbeat_seconds
_heartbeat_payload = heartbeat_payload


async def _sse_with_heartbeat(
    stream: AsyncIterator[dict],
    seconds: float,
) -> AsyncIterator[dict]:
    """Thin wrapper over the shared pump (``app.sse_keepalive``)."""
    async for item in aiter_with_keepalive(stream, heartbeat_payload, seconds):
        yield item



def _heartbeat_payload() -> Dict[str, Any]:
    """保活帧形状：复用前端已认可的 heartbeat 契约。

    ``client/src/pages/Chat/index.tsx`` 的 responseParser 对跨会话过滤帧
    就返回这个形状（注释明写 SDK 认 ``type: "heartbeat"``），故后端发同形
    帧前端零改动即消化，不进消息流。
    """
    return {"object": "message", "type": "heartbeat", "status": "completed"}


async def _sse_with_heartbeat(
    stream: AsyncGenerator[Dict[str, Any], None],
    heartbeat_seconds: float,
) -> AsyncGenerator[Dict[str, Any], None]:
    """流静默超 ``heartbeat_seconds`` 时插保活帧（审计 #14）。

    动机：工具长静默（>nginx 300s）时后端无产出、连接被掐，用户侧气泡
    卡死。泵任务把上游载荷推进队列，消费侧带超时取；超时即发心跳帧重置
    读超时，真实载荷原样透传。上游异常经队列透传给消费方统一处理终帧。
    """
    queue: asyncio.Queue = asyncio.Queue()
    sentinel = object()

    async def _pump() -> None:
        try:
            async for payload in stream:
                await queue.put(payload)
        except Exception as exc:  # noqa: BLE001 - 透传给消费方
            await queue.put(exc)
        finally:
            await queue.put(sentinel)

    task = asyncio.create_task(_pump())
    try:
        while True:
            try:
                item = await asyncio.wait_for(
                    queue.get(), timeout=heartbeat_seconds,
                )
            except asyncio.TimeoutError:
                yield _heartbeat_payload()
                continue
            if item is sentinel:
                break
            if isinstance(item, Exception):
                raise item
            yield item
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass


def _agent_response_to_dict(resp: Any) -> Dict[str, Any]:
    """``AgentResponse`` → 可序列化 dict（对齐上游 ``_agent_process`` 产出）。"""
    if hasattr(resp, "model_dump"):
        return resp.model_dump(mode="json")
    if isinstance(resp, dict):
        return resp
    return {"error": "unsupported response type"}


async def _run_stream(runner: Any, request: AgentRequest) -> AsyncGenerator[Dict[str, Any], None]:
    """驱动 runner 流并把每个事件打包成 SSE dict。

    runner 必须提供 ``stream_query``（由 ``CoApisRunner`` 基类给出）。若传入的
    对象只有 ``query_handler`` 而没走基类，这里**显式报错**而不是静默产出空流
    ——静默空流会让委派方以为"agent 没说话"，排查成本极高。
    """
    stream_query = getattr(runner, "stream_query", None)
    if not callable(stream_query):
        raise RuntimeError(
            "runner 缺少 stream_query（应继承 coapis.app.runner.base.CoApisRunner）："
            f"{type(runner).__name__}",
        )
    async for event in stream_query(request):
        yield _agent_response_to_dict(event)


def build_agent_router(runner_factory: Any) -> APIRouter:
    """构造 CoApis 自有 agent 路由。

    Args:
        runner_factory: 无参可调用，返回绑定了 workspace 的 runner 实例
            （对齐上游 ``AgentApp(runner_factory=...)`` 语义）。
    """
    router = APIRouter(tags=["agent-api"])

    # 任务态存储：对齐上游 ``self.tasks``（内存 dict，单进程语义）。
    # CoApis 是单容器部署（实测 dev compose 无 worker 服务），故内存态即真值；
    # 多副本部署需换 redis，届时再议——**不提前搬上游的 redis 后端**。
    tasks: Dict[str, Dict[str, Any]] = {}
    task_locks: Dict[str, asyncio.Lock] = {}

    def _get_runner() -> Any:
        r = runner_factory()
        if r is None:
            raise HTTPException(status_code=503, detail="runner unavailable")
        return r

    @router.post("/process")
    async def agent_process(request: Request):  # noqa: ANN001 - FastAPI 注入
        """``/agent/process``：流式执行（SSE）。"""
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc

        agent_request = AgentRequest(**body)
        active_runner = _get_runner()

        async def event_generator():
            try:
                stream = _sse_with_heartbeat(
                    _run_stream(active_runner, agent_request),
                    _heartbeat_seconds(),
                )
                async for payload in stream:
                    yield _sse_pack(payload)
            except Exception as exc:  # noqa: BLE001 - 流中断也要给终帧
                logger.exception("Agent process stream failed")
                yield _sse_pack(
                    _agent_response_to_dict(
                        AgentResponse(
                            id=agent_request.id,
                            status=RunStatus.Failed,
                            error=Error(code="internal_error", message=str(exc)),
                        ),
                    ),
                )

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    @router.post("/process/task")
    async def agent_process_task(request: Request):  # noqa: ANN001
        """``/agent/process/task``：后台执行，立即返回 task_id。"""
        try:
            body = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}") from exc

        agent_request = AgentRequest(**body)
        if not agent_request.session_id:
            agent_request.session_id = str(uuid.uuid4())
        if not agent_request.user_id:
            agent_request.user_id = agent_request.session_id

        task_id = str(uuid.uuid4())
        lock = task_locks.setdefault(task_id, asyncio.Lock())
        if lock.locked():
            raise HTTPException(status_code=409, detail="Task already in progress")

        tasks[task_id] = {
            "status": "processing",
            "task_id": task_id,
            "task_status": RunStatus.InProgress,
            "result": None,
        }

        active_runner = _get_runner()

        async def _execute():
            async with lock:
                try:
                    result_messages: list = []
                    async for event in _run_stream(active_runner, agent_request):
                        if isinstance(event, dict) and event.get("object") == "message":
                            result_messages.append(event)
                    tasks[task_id] = {
                        "status": "completed",
                        "task_id": task_id,
                        "task_status": RunStatus.Completed,
                        "result": result_messages,
                    }
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Task %s failed", task_id)
                    tasks[task_id] = {
                        "status": "failed",
                        "task_id": task_id,
                        "task_status": RunStatus.Failed,
                        "result": {"error": str(exc)},
                    }

        asyncio.create_task(_execute())
        return {"task_id": task_id, "status": "processing"}

    @router.get("/process/task/{task_id}")
    async def agent_process_task_status(task_id: str):
        """``/agent/process/task/{id}``：轮询任务状态。"""
        if task_id not in tasks:
            raise HTTPException(status_code=404, detail="Task not found")
        task_info = tasks[task_id]
        return {
            "status": task_info.get("status"),
            "task_id": task_info.get("task_id"),
            "task_status": str(task_info.get("task_status", "")),
            "result": task_info.get("result"),
        }

    @router.get("/health")
    async def agent_health():
        """``/agent/health``：runner 健康（对齐上游 ``_health`` 语义）。"""
        try:
            active_runner = _get_runner()
            healthy = bool(getattr(active_runner, "_health", False))
            return {"status": "ok" if healthy else "unhealthy", "healthy": healthy}
        except Exception as exc:  # noqa: BLE001
            logger.exception("Health check failed")
            return {"status": "error", "healthy": False, "error": str(exc)}

    @router.get("/")
    async def agent_root():
        """``/agent/``：服务标识（对齐上游 ``agent_root``）。"""
        return {"service": "CoApis Agent API", "version": "1.0.0"}

    return router