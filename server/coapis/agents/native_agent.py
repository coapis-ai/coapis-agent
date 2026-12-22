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

import inspect
import json
import logging
from typing import Any, Optional

from agentscope.agent import Agent, ReActConfig
from agentscope.message import Msg, ToolCallBlock
from agentscope.middleware import MiddlewareBase
from agentscope.tool import Toolkit

# W1.2 接业务：CoApisBusinessMixin 提供 24 个内核无关装配方法（建 toolkit /
# 注册技能 / 构建 sys prompt / 压缩配置 / plan 工具），v1 与 native 共用单一真值。
# 这些方法只依赖业务属性（_agent_config/_workspace_dir/...），不碰 v1 memory 回环。
from .agent_business import CoApisBusinessMixin
from .model_factory import (
    create_model_and_formatter,
    create_model_and_formatter_from_ref,
)
from ..constant import WORKING_DIR

logger = logging.getLogger(__name__)

__all__ = [
    "CoApisAgentNative",
    "attach_formatter",
    "normalize_tool_blocks",
    "ensure_native_block_contract",
    "ContextManagerMiddleware",
    "ExperienceInjectionMiddleware",
]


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


class _BlockNormalizeMiddleware(MiddlewareBase):
    """W1.2 模型适配层：把模型响应的 tool_use(dict) 归一为 ToolCallBlock(JSON str).

    我方 compat provider 链返回 Anthropic 风格 ``tool_use``（input 是 dict），而
    2.x ``Agent._next_action`` / ``_execute_tool_call`` 要求 ``ToolCallBlock``
    （input 是 JSON 字符串）。本 middleware 在 ``on_model_call`` 出站边界做归一，
    是 spike ``_fix_blocks``（analysis/scripts/b5b_w0_spike_as2_agent.py）的生产化。

    挂链位置：**最内层**（离模型最近），先于其它 middleware 拿到模型原始输出。
    只实现 ``on_model_call``——``is_implemented`` 对其余钩子返回 False，故本件
    只进模型调用链，不干扰 on_reply/on_reasoning/on_acting（W1.3+ 另挂）。
    """

    async def on_model_call(self, agent, input_kwargs, next_handler):
        result = await next_handler()
        if inspect.isasyncgen(result):
            return self._wrap_stream(result)
        if result is not None and hasattr(result, "content"):
            result.content = normalize_tool_blocks(result.content)
        return result

    async def _wrap_stream(self, gen):
        async for chunk in gen:
            if chunk is not None and hasattr(chunk, "content"):
                chunk.content = normalize_tool_blocks(chunk.content)
            yield chunk


class ContextManagerMiddleware(MiddlewareBase):
    """W1.3（Path A 预埋）：把 v1 context_manager 五钩子转发到原生 middleware 钩子.

    **语义现状（实测 2026-12-21，勿误读为功能完成）**：v1 五钩子
    （pre_reply / pre_reasoning / post_reasoning / post_acting / post_reply，真实现
    ``agents/context/light_context_manager.py``，签名基类
    ``agents/context/base_context_manager.py``）靠 ``agent.memory`` +
    ``agent.compression_config`` 驱动；而原生 2.x ``Agent`` **无** ``memory`` /
    ``compression_config`` 属性——历史在 ``state.context``、压缩走原生
    ``context_config``。故本层把钩子转发到 native 上**不产生真实记忆/压缩副作用**，
    但各钩子的"空转"方式**不一致**（实测，勿一概而论）：
      * ``pre_reasoning`` / ``post_reasoning``：开头 ``getattr(agent,"memory"/
        "compression_config",None)`` 判空即 ``return None``——真·优雅空转；
      * ``post_acting`` / ``post_reply``：主体自带 ``try/except`` 包裹（post_reply
        另有 ``memory_manager`` 判空提前 return），异常自身即被吞、不外溢；
      * ``pre_reply``：走 ``kwargs.get("msg")`` + 记忆检索路径，native 上的安全由
        本层 ``_fire_pre`` 的 ``try/except`` 兜底。
    无论哪种，本层 ``_fire_*`` 的 ``try/except`` 是最后一道闸：**任何钩子异常都
    不得中断 reply**。

    **真正生效依赖 B5c（记忆/计划改道）**把 memory 模型对齐到 ``state.context``；
    在那之前本层只做「接线预埋 + 钩子触发台账」，不声称记忆/压缩在 native 可用。

    kwargs / output 映射（native → v1，尽力而为，B5c 精化）：
    - ``on_reply.inputs`` → ``pre_reply`` kwargs["msg"]；
    - ``on_reasoning`` / ``on_acting`` 的 input_kwargs 透传（native 仅
      tool_choice / tool_call，v1 侧语义更宽，差异由 B5c 收敛）；
    - post 钩子的 output：原生事件流（ReplyEndEvent / ModelCallEndEvent）**不携带
      Msg 本体**，故从 ``state.context`` 尾消息兜底捕获（best-effort）。
    - 钩子入参回写不生效：native ``next_handler`` 为已绑定闭包，pre 钩子即便返回
      修改后的 kwargs 也无法回灌原生循环——此缺口同样留给 B5c。

    安全约束：所有钩子调用包 try/except，**任何钩子异常都不得中断 reply**；
    ``is_implemented`` 仅认领 on_reply/on_reasoning/on_acting（不覆写 on_model_call，
    与最内层 ``_BlockNormalizeMiddleware`` 分链，互不干扰）。
    """

    def __init__(self, context_manager: Any) -> None:
        self._cm = context_manager

    async def on_reply(
        self,
        agent: Any,
        input_kwargs: dict,
        next_handler: Any,
    ):
        await self._fire_pre("pre_reply", agent,
                             {"msg": input_kwargs.get("inputs")})
        async for event in next_handler():
            yield event
        await self._fire_post("post_reply", agent,
                              {"msg": input_kwargs.get("inputs")},
                              self._tail_msg(agent))

    async def on_reasoning(
        self,
        agent: Any,
        input_kwargs: dict,
        next_handler: Any,
    ):
        cm_kwargs = dict(input_kwargs)
        await self._fire_pre("pre_reasoning", agent, cm_kwargs)
        async for event in next_handler():
            yield event
        await self._fire_post("post_reasoning", agent, cm_kwargs,
                              self._tail_msg(agent))

    async def on_acting(
        self,
        agent: Any,
        input_kwargs: dict,
        next_handler: Any,
    ):
        cm_kwargs = dict(input_kwargs)
        async for event in next_handler():
            yield event
        await self._fire_post("post_acting", agent, cm_kwargs,
                              self._tail_msg(agent))

    # ── 安全包装：钩子异常绝不断 reply（决策模型依赖铁律的同款保守姿态）──
    async def _fire_pre(self, hook_name: str, agent: Any, kwargs: dict) -> None:
        fn = getattr(self._cm, hook_name, None)
        if fn is None:
            return None
        try:
            await fn(agent, kwargs)
        except Exception as exc:  # noqa: BLE001 - 钩子失败不阻断 reply
            logger.warning("ContextManagerMiddleware.%s failed: %s",
                           hook_name, exc)
        return None

    async def _fire_post(self, hook_name: str, agent: Any, kwargs: dict,
                         output: Any) -> None:
        fn = getattr(self._cm, hook_name, None)
        if fn is None:
            return None
        try:
            await fn(agent, kwargs, output)
        except Exception as exc:  # noqa: BLE001 - 钩子失败不阻断 reply
            logger.warning("ContextManagerMiddleware.%s failed: %s",
                           hook_name, exc)
        return None

    @staticmethod
    def _tail_msg(agent: Any) -> Any:
        """从 ``state.context`` 尾消息兜底捕获 output（事件流不带 Msg 本体）."""
        try:
            context = getattr(getattr(agent, "state", None), "context", None)
            if context:
                return context[-1]
        except Exception:  # noqa: BLE001 - 兜底失败返回 None
            pass
        return None


def _msg_to_text(msg: Any) -> str:
    """从单个 Msg 提取纯文本（尽力而为，取不到返回 ""）.

    依次尝试 ``get_text_content()``、``content`` 为 str、``content`` 为块列表
    （``{"type":"text"}`` dict 或带 ``.text`` 的对象）。全部失败返回 ""。
    """
    getter = getattr(msg, "get_text_content", None)
    if callable(getter):
        try:
            text = getter()
            if text:
                return text
        except Exception:  # noqa: BLE001 - 取文本失败降级到 content
            pass
    content = getattr(msg, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            elif hasattr(block, "text"):
                parts.append(str(block.text))
        return "".join(parts)
    return ""


def _extract_query_text(inputs: Any) -> Optional[str]:
    """从 on_reply 的 inputs（Msg | list[Msg] | event | None）提取本轮问题文本.

    返回 None 表示无法提取（resumption 事件 / 空输入）——调用方必须保持
    ``_current_query`` 不变，**不得**误清空上一轮问题（AGENTS.md 陷阱5：
    经验块错配到空 query 会让意图过滤整轮空转）。
    """
    if inputs is None:
        return None
    if isinstance(inputs, (list, tuple)):
        for msg in reversed(inputs):
            text = _msg_to_text(msg)
            if text:
                return text
        return None
    if hasattr(inputs, "content") or hasattr(inputs, "get_text_content"):
        text = _msg_to_text(inputs)
        return text if text else None
    return None


class ExperienceInjectionMiddleware(MiddlewareBase):
    """W1.4：每轮把「当前问题」喂给经验注入（native 版 reply 内的重建时序）.

    **为什么需要它（实测 2026-12-21）**：经验块注入本体在共用 mixin
    ``_build_sys_prompt``（agent_business.py，v1/native 单一真值），native 装配时
    已建一次，``[Evolution] Injected`` 本就能出。但「问什么注入什么」的意图过滤
    （``[P5] Filtered``）依赖每轮把当前 query 放进 ``_current_query`` 再重建
    prompt——v1 在 ``reply()`` 里做（react_agent.py），native **不覆写 reply**、
    ``_current_query`` 恒空，导致 P5 在 native 上整轮失效（AGENTS.md 陷阱5）。

    **落点是 on_reply 而非 on_reasoning**：经验注入是**每轮一次**（v1 亦在 reply
    做一次，非每个 reasoning step）；on_reasoning 每个推理步都触发，会重复重建。

    每轮 ``on_reply``（早于 reasoning 读 prompt）补两件事：
      1. 从 ``input_kwargs["inputs"]`` 提取本轮问题 → 设 ``agent._current_query``；
      2. 重建 ``agent._system_prompt = agent._build_sys_prompt()``。
    重建失败仅降级沿用旧 prompt，**绝不断 reply**（决策模型依赖铁律同款保守姿态）。

    **决策模型无关**：经验注入是「读已批准经验文件 + 规则意图过滤」，全程不触碰
    判官/决策模型任何属性——满足「决策模型 100% 不可用时功能仍成立」。

    仅实现 ``on_reply``（``is_implemented`` 对其余钩子返回 False），与最内层
    ``_BlockNormalizeMiddleware``（on_model_call）及 ``ContextManagerMiddleware``
    （on_reply/on_reasoning/on_acting）分链互不干扰。

    ⚠️ 范围边界（勿误读为 W1.4 全部完成）：prefetch 发起/收割与媒体剥离**不在本件**
    ——前者是决策模型依赖项需单独保底设计、后者操作 ``self.memory`` 而 native 用
    ``state.context``，均另批处理（见实施清单 W1.4 注记）。
    """

    async def on_reply(
        self,
        agent: Any,
        input_kwargs: dict,
        next_handler: Any,
    ):
        # 先备料（设 query + 重建 prompt），再放行 reasoning；异常绝不断 reply。
        try:
            query = _extract_query_text(input_kwargs.get("inputs"))
            if query:
                agent._current_query = query
            agent._system_prompt = agent._build_sys_prompt()
        except Exception as exc:  # noqa: BLE001 - 重建失败降级，不阻断问答
            logger.warning(
                "ExperienceInjectionMiddleware on_reply failed（沿用旧 prompt）: %s",
                exc,
            )
        async for event in next_handler():
            yield event


def ensure_native_block_contract() -> None:
    """W1.2 块尺子门控：确保原生 Msg 块契约不被 compat 尺子污染.

    ``coapis.compat.msg`` 被 import 时会在**原生** ``agentscope.message.Msg`` 上
    全局装块尺子（tool_call↔tool_use 别名 + dict 化），把 ``tool_call.input``
    归一成 dict——而原生 ``Agent._execute_tool_call`` 调
    ``_json_loads_with_repair(tool_call.input)`` 要 JSON 字符串，dict 会抛
    ``AttributeError: 'dict' object has no attribute 'strip'``，工具执行被打断
    （W1.2 容器实证：尺子在场时 ``get_content_blocks('tool_call')`` 返回 dict 且
    input 为 dict）。

    原生 2.x 内核必须在尺子失效下运行；v1 内核依赖尺子，两者运行时互斥。尺子的
    装/卸由 loader（W1.8）按所选内核负责；本 helper 供 loader 与 W1.2 验收 harness
    调用（幂等）。**不在 agent 构造函数里调用**——尺子是进程级全局突变，属 loader
    职责，不塞进单实例构造。
    """
    try:
        from coapis.compat.msg import uninstall_native_block_ruler
        uninstall_native_block_ruler()
    except Exception as exc:  # noqa: BLE001 - 门控失败不阻断构造
        logger.warning("ensure_native_block_contract failed: %s", exc)


class CoApisAgentNative(CoApisBusinessMixin, Agent):
    """CoApis Agent · 原生 2.x 基座（W1.1 骨架 + W1.2 业务装配）.

    W1.1 装配「原生契约可跑通」的最小集：model（注入）+ formatter 挂载 +
    空 toolkit + react_config。W1.2 起混入 ``CoApisBusinessMixin``（24 个内核
    无关装配方法：建 toolkit / 注册技能 / 构建 sys prompt / 压缩配置 / plan
    工具），与 v1 共用单一业务真值。

    两条构造路径：
      * **业务路径**（传 ``agent_config``）：复刻 v1 ``CoApisAgent.__init__``
        的业务装配，但按 2.x 顺序——先建 toolkit/技能/prompt/model，再传给
        ``super().__init__``（2.x 构造期捕获，不同于 v1 的占位后覆写）。见
        ``_assemble_business``。
      * **最小路径**（无 ``agent_config``）：注入 model/toolkit/prompt，供 W1.1
        骨架单测使用。

    行为接线（ContextManagerMiddleware / on_reasoning / on_acting /
    reply_stream 事件泵）属 W1.3-W1.7，**尚未做**。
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
        # ── W1.2 业务装配参数（对齐 v1 CoApisAgent.__init__）──
        agent_config: Any = None,
        request_context: Optional[dict] = None,
        workspace_dir: Optional[str] = None,
        plan_notebook: Any = None,
        memory_manager: Any = None,
        context_manager: Any = None,
        namesake_strategy: str = "skip",
        env_context: Optional[str] = None,
        mcp_clients: Optional[list] = None,
        task_tracker: Any = None,
        **kwargs: Any,
    ) -> None:
        """初始化原生 CoApis Agent.

        Args:
            name: 智能体标识。
            system_prompt: 系统提示词（业务路径下由 ``_build_sys_prompt`` 生成）。
            model: 聊天模型（``create_model_and_formatter`` 产物；业务路径下由
                ``_create_business_model`` 构建）。
            formatter: 聊天 formatter；非 None 时挂到 model 包装链（原生契约）。
            toolkit: 工具集；None 时用空 Toolkit（业务路径下由 mixin 构建）。
            middlewares: middleware 列表（W1.3 起挂 ContextManagerMiddleware 等）。
            max_iters: 推理-行动循环上限，进 ``react_config``。
            state: ``AgentState``；None 时由原生 Agent 新建。
            agent_config: 业务路径开关；非 None 时走 ``_assemble_business``。
        """
        if agent_config is not None:
            # 业务路径：用 mixin 建 toolkit/技能/prompt/model（2.x 顺序：先建后 super）。
            model, formatter, toolkit, system_prompt, max_iters = (
                self._assemble_business(
                    agent_config=agent_config,
                    request_context=request_context,
                    workspace_dir=workspace_dir,
                    plan_notebook=plan_notebook,
                    memory_manager=memory_manager,
                    context_manager=context_manager,
                    namesake_strategy=namesake_strategy,
                    env_context=env_context,
                    mcp_clients=mcp_clients,
                    task_tracker=task_tracker,
                )
            )
            # W1.2 模型适配层：块归一 middleware 挂最内层（离模型最近，先归一
            # 模型原始 tool_use 输出，再交给其它 middleware / 原生循环）。
            middlewares = list(middlewares or []) + [_BlockNormalizeMiddleware()]
            # W1.3（Path A 预埋）：把 v1 context_manager 五钩子转发到原生 middleware。
            # 仅业务路径给了 context_manager 才挂；钩子在 native 上安全空转（缺
            # agent.memory/compression_config），真正生效依赖 B5c 记忆/计划改道对齐。
            if context_manager is not None:
                middlewares.append(ContextManagerMiddleware(context_manager))
            # W1.4：每轮经验注入（设 _current_query + 重建 _system_prompt），点亮
            # [P5] 意图过滤。无条件挂（不依赖 context_manager）；决策模型无关，
            # 重建失败降级沿用旧 prompt、绝不断 reply。
            middlewares.append(ExperienceInjectionMiddleware())
            # W1.5：把 v1 CoApisAgent._acting 的 CoApis 闸层（计划工具闸 / 交付
            # 新鲜度 / 循环保护 / 幂等缓存 / 低频工具按需注册 / 依赖预检 / 软失败
            # 观测 / 用量台账）忠实迁到原生 on_acting 中间件。懒导入：acting_middleware
            # 顶部 import react_agent（重），只在业务路径真建 agent 时加载；失败降级
            # 不断装配（缺闸层但 agent 仍可用，与决策模型依赖铁律同保守姿态）。
            try:
                from .acting_middleware import CoApisActingMiddleware
                middlewares.append(CoApisActingMiddleware())
            except Exception:  # noqa: BLE001
                logger.warning(
                    "CoApisActingMiddleware unavailable, CoApis acting gates disabled",
                    exc_info=True,
                )

        if formatter is not None and model is not None:
            attach_formatter(model, formatter)

        react_config = ReActConfig(max_iters=max_iters)
        # W1.6: CoApis 压缩口径 → 原生 ContextConfig。翻译不可用时返回 None，
        # 此时**不传** context_config，让原生走它自己的默认值（而非塞一个错的）。
        native_context_config = None
        if agent_config is not None:
            try:
                from coapis.agents.native_assembly import (
                    build_native_context_config,
                )

                native_context_config = build_native_context_config(
                    agent_config.running,
                    model,
                )
            except Exception:  # noqa: BLE001 - 压缩是增强项，不得阻断构造
                logger.warning(
                    "Native ContextConfig build raised; continuing with "
                    "native defaults",
                    exc_info=True,
                )
                native_context_config = None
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
        if native_context_config is not None:
            # 2.0.12 实测：Agent 把该配置挂在 self.context_config，压缩时每轮
            # 实时读取，故构造后补挂与在 super() 里传参等效。
            self.context_config = native_context_config
        logger.info(
            "CoApisAgentNative initialized: name=%s model=%s max_iters=%d business=%s",
            name, type(model).__name__ if model else None, max_iters,
            agent_config is not None,
        )

    def _assemble_business(
        self,
        *,
        agent_config: Any,
        request_context: Optional[dict],
        workspace_dir: Optional[str],
        plan_notebook: Any,
        memory_manager: Any,
        context_manager: Any,
        namesake_strategy: str,
        env_context: Optional[str],
        mcp_clients: Optional[list],
        task_tracker: Any,
    ) -> tuple:
        """W1.2：复刻 v1 ``CoApisAgent.__init__`` 业务装配，但按 2.x 顺序。

        返回 ``(model, formatter, toolkit, system_prompt, max_iters)`` 供调用方
        传给 ``super().__init__``。

        与 v1 的关键 2.x 契约差异：v1 先 ``super().__init__`` 占位、再覆写
        ``self.toolkit``/``self.formatter``/``self.max_iters``（v1 ReActAgent 在
        reply 时读实例属性）；2.x ``Agent`` 在**构造期捕获** toolkit/system_prompt/
        model，故必须**先建好再传入**。mixin 的装配方法只依赖下面设置的业务属性
        （不碰 2.x 基类状态），所以在 super 之前构建是安全的。

        注意：本方法在 ``super().__init__`` **之前**给 ``self`` 设业务属性，依赖
        2.x ``Agent.__init__`` 不会覆盖这些 CoApis 专有属性（它只管
        name/model/toolkit/state/react_config 等）。若未来 2.x 加 __slots__ 或
        占用这些名字，需重估。
        """
        # ── 业务属性（对齐 v1 __init__ 顺序）──
        self._agent_config = agent_config
        self._request_context = dict(request_context or {})
        self._workspace_dir = workspace_dir or WORKING_DIR
        self._env_context = env_context
        self._namesake_strategy = namesake_strategy
        self._mcp_clients = mcp_clients or []
        self._task_tracker = task_tracker
        self.plan_notebook = plan_notebook
        self._picked_skills = None
        self._language = agent_config.language
        running_config = agent_config.running

        # ── 建 toolkit + 注册技能（内核无关 mixin 方法）──
        toolkit = self._create_toolkit(namesake_strategy=namesake_strategy)
        self._register_skills(toolkit)

        # ── memory/context 管理器（_build_sys_prompt 需要）──
        self.memory_manager = memory_manager
        self.context_manager = context_manager

        # ── 建系统提示（内核无关 mixin 方法）──
        system_prompt = self._build_sys_prompt()

        # ── 建模型（场景绑定或默认），对齐 v1 ──
        model, formatter = self._create_business_model(agent_config)

        # ── 注册 plan 工具（改 toolkit；toolkit 已建好）──
        if self.plan_notebook is not None:
            self._register_plan_tools(self.plan_notebook.list_tools())

        return model, formatter, toolkit, system_prompt, running_config.max_iters

    def _create_business_model(self, agent_config: Any) -> tuple:
        """建 (model, formatter)：request_context 带 binding_key 时走场景绑定，
        否则默认。对齐 v1 react_agent.py 模型构建段。"""
        ref_key = (self._request_context.get("binding_key") or "").strip()
        if ref_key:
            try:
                return create_model_and_formatter_from_ref(
                    ref_key, agent_id=agent_config.id,
                )
            except ValueError:
                logger.warning(
                    "Session binding_key=%r not found, falling back to default model",
                    ref_key,
                )
        return create_model_and_formatter(agent_id=agent_config.id)