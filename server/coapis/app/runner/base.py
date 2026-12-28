# -*- coding: utf-8 -*-
"""``CoApisRunner`` — CoApis 自有的 runner 基类（B3 阶段二）。

为什么需要它
------------
``AgentRunner`` 此前继承 ``agentscope_runtime.engine.runner.Runner``（355 行），
但实测 CoApis 只消费其中**五处**：``__init__``（设 framework_type 与两个
converter 表）、``stream_query``（帧序编排）、``_call_handler_streaming``
（四分支流式调用）、``__aenter__``/``__aexit__``（生命周期占位）。

上游 355 行里其余的 ``deploy()``、OTel tracing、四种非 agentscope 框架分支、
``identity_stream_adapter`` 兜底，CoApis **一处不用**（实测 ``AgentRunner``
的 ``framework_type`` 恒为 ``"agentscope"``，且从不设置其他值）。

本模块只把实测在用的语义收进 CoApis 一等公民代码，帧序与上游逐条对齐
（见 ``coapis.app.runner.contract.coapis_stream_query`` 的「语义对齐纪律」），
唯一有意收敛点是异常不再包成 ``UnknownAgentException``——CoApis 的异常映射
由 ``coapis.exceptions.convert_model_exception`` 负责，包一层反而丢类型。
"""
from __future__ import annotations

import logging
from typing import Any, AsyncGenerator, Dict, Union

from coapis.app.runner.contract import coapis_stream_query
from coapis.compat.runtime_schemas import AgentRequest, Event

__all__ = ["CoApisRunner"]

logger = logging.getLogger(__name__)


class CoApisRunner:
    """CoApis 自有 runner 基类（替代 ``agentscope_runtime.engine.runner.Runner``）。

    子类需实现 ``query_handler``（async 生成器或返回可迭代/协程），
    并按需覆写 ``init_handler`` / ``shutdown_handler``。
    """

    def __init__(self) -> None:
        # 上游同名语义：两个 converter 表恒为空 dict（CoApis 的形态转换由
        # wire_stream / runtime_blocks 自有实现承担，不走 converter 注入）。
        self.in_type_converters: Dict[str, Any] = {}
        self.out_type_converters: Dict[str, Any] = {}
        # 上游 ``Runner.__init__`` 还会设 ``framework_type``，但那是给
        # 多框架分支用的；CoApis 唯一轨，故由子类自行声明，此处不设。
        self._started = False

    async def __aenter__(self) -> "CoApisRunner":
        await self.start()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.stop()

    async def start(self) -> None:
        """上游 ``Runner.start`` 的实测在用语义：调 ``init_handler`` 并置位。"""
        if self._started:
            return
        init = getattr(self, "init_handler", None)
        if callable(init):
            await init()
        self._started = True

    async def stop(self) -> None:
        """上游 ``Runner.stop`` 的实测在用语义：调 ``shutdown_handler`` 并复位。"""
        if not self._started:
            return
        shutdown = getattr(self, "shutdown_handler", None)
        if callable(shutdown):
            try:
                await shutdown()
            except Exception as exc:  # noqa: BLE001 - 关停失败不阻塞退出
                logger.warning("CoApisRunner shutdown_handler 异常: %s", exc)
        self._started = False

    @property
    def _health(self) -> bool:
        """上游 ``Runner._health``：启动位的读取视图（写入走下方 setter）。"""
        return self._started

    @_health.setter
    def _health(self, value: bool) -> None:
        """兼容 workspace 懒构建路径的手动健康标记（映射到启动位）。"""
        self._started = bool(value)

    async def stream_query(
        self,
        request: Union[AgentRequest, dict],
        **kwargs: Any,
    ) -> AsyncGenerator[Event, None]:
        """流式查询主入口（帧序对齐上游 ``Runner.stream_query``）。"""
        async for event in coapis_stream_query(self, request, **kwargs):
            yield event