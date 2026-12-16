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

"""B5b W1 · CoApis 原生 2.x Agent 件（additive，逐步替换 _v1_impl 内迁回环）.

现状：``CoApisAgent``（react_agent.py）继承 ``_v1_impl`` 的 v1 内迁回环，
~2000 行覆写是 v1 协程契约（``await super()._reasoning()`` / ``print`` 钩子 /
``self.memory.add()``）。agentscope 2.x 把 ``ReActAgent`` 整个删了，换成
事件流式的 ``agentscope.agent.Agent`` + ``ReActConfig`` + middleware。

本文件是 W1 的施工载体：**新建原生件，additive 演进，不就地换基类**，
main 全程保持绿色。骨架（W1.1）只证明「原生契约可装配 + 可跑一轮
reply_stream」；业务装配（toolkit/技能/MCP/进化内存）与四段覆写迁移按
``analysis/2026-12-16-B5b-W1-施工蓝图.md`` 的 W1.2-W1.8 逐步迁入。

关键契约差异（实测 2.0.12）
--------------------------
- 入口：``reply_stream()`` yield ``AgentEvent | Msg``，无 ``print`` 钩子。
- 历史：``state.context: list[Msg]`` + ``append_context()``，无 ``memory`` 参数。
- formatter：原生 Agent 读 ``model.formatter``（_agent.py L2089），工厂返回的
  formatter 必须挂到 model 包装链上（``attach_formatter``）。
- max_iters：进 ``react_config``，不是实例属性。
- 块类型：2.x 用 ``ToolCallBlock``（input 是 JSON 字符串）；我方 compat provider
  链返回 Anthropic 风格 ``tool_use``（input 是 dict），须在模型适配层归一
  （``normalize_tool_blocks``，W1.2）。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

from agentscope.agent import Agent
from agentscope.message import Msg, ToolCallBlock
from agentscope.tool import Toolkit

logger = logging.getLogger(__name__)

__all__ = ["CoApisAgentNative", "attach_formatter", "normalize_tool_blocks"]


def attach_formatter(model: Any, formatter: Any, _depth: int = 0) -> None:
    """把工厂返回的 formatter 挂到 model 包装链的每一层.

    原生 Agent 在 ``_agent.py`` L2089 读 ``model.formatter``；而
    ``create_model_and_formatter`` 返回的是两个独立对象（v1 由 Agent 分收）。
    2.x 需把 formatter 挂到模型实例上，沿 ``_inner/_model/_wrapped`` 链每层都挂，
    哪层 ``__call__`` 需要格式化都能找到。（W0 spike 实证）
    """
    if model is None or _depth > 4 or isinstance(model, type):
        return
    try:
        model.formatter = formatter
    except Exception as exc:  # noqa: BLE001 - 挂载失败不阻断构造
        logger.warning("attach_formatter failed on %s: %s",
                       type(model).__name__, exc)
    for attr in ("_inner", "_model", "_wrapped"):
        child = getattr(model, attr, None)
        if child is not None:
            attach_formatter(child, formatter, _depth + 1)


def normalize_tool_blocks(blocks: Any) -> Any:
    """把 Anthropic 风格 ``tool_use``（input=dict）归一为 2.x ``ToolCallBlock``.

    2.x ``Agent._next_action`` 要求 ``ToolCallBlock``（type='tool_call'，
    input 是 JSON 字符串）；我方 compat provider 链返回 ``tool_use``
    （type='tool_use'，input=dict）。这是模型适配层的块归一点（W1.2）。
    W0 spike 以 middleware 包裹 ``on_model_call`` 验证过可行性。
    """
    if not blocks:
        return blocks
    out = []
    for block in blocks:
        block_type = getattr(block, "type", None)
        if block_type == "tool_use":
            tool_input = getattr(block, "input", {})
            out.append(ToolCallBlock(
                id=getattr(block, "id", ""),
                name=getattr(block, "name", ""),
                input=(tool_input if isinstance(tool_input, str)
                       else json.dumps(tool_input, ensure_ascii=False)),
            ))
        else:
            out.append(block)
    return out


class CoApisAgentNative(Agent):
    """CoApis Agent · 原生 2.x 基座（W1 骨架）.

    W1.1 只装配「原生契约可跑通」的最小集：model（注入）+ formatter 挂载 +
    空 toolkit + react_config。业务装配（toolkit/技能/MCP/policy/进化内存）与
    四段覆写按蓝图 W1.2-W1.8 迁入。
    """

    def __init__(
        self,
        name: str = "Friday",
        system_prompt: str = "",
        model: Any = None,
        formatter: Any = None,
        toolkit: Optional[Toolkit] = None,
        middlewares: Optional[list] = None,
        max_iters: int = 15,
        state: Any = None,
        **kwargs: Any,
    ) -> None:
        """初始化原生 CoApis Agent.

        Args:
            name: 智能体标识。
            system_prompt: 系统提示词。
            model: 聊天模型（``create_model_and_formatter`` 产物；W1.1 由调用方
                注入以便单测，W1.2 起接入场景绑定/默认模型工厂）。
            formatter: 聊天 formatter；非 None 时挂到 model 包装链（原生契约）。
            toolkit: 工具集；None 时用空 Toolkit（W1.2 起接业务 toolkit）。
            middlewares: middleware 列表（W1.3 起挂 ContextManagerMiddleware 等）。
            max_iters: 推理-行动循环上限，进 ``react_config``。
            state: ``AgentState``；None 时由原生 Agent 新建。
        """
        from agentscope.agent import ReActConfig

        if formatter is not None and model is not None:
            attach_formatter(model, formatter)

        react_config = ReActConfig(max_iters=max_iters)
        super().__init__(
            name=name,
            system_prompt=system_prompt,
            model=model,
            toolkit=toolkit if toolkit is not None else Toolkit(),
            middlewares=middlewares or [],
            state=state,
            react_config=react_config,
            **kwargs,
        )
        logger.info(
            "CoApisAgentNative initialized: name=%s model=%s max_iters=%d",
            name, type(model).__name__ if model else None, max_iters,
        )