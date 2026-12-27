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

import asyncio
import inspect
import json
import logging
from typing import Any, Optional

from agentscope.agent import Agent, ReActConfig
from agentscope.message import Msg, TextBlock, ToolCallBlock
from agentscope.middleware import MiddlewareBase
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import Toolkit

# W1.2 接业务：CoApisBusinessMixin 提供 24 个内核无关装配方法（建 toolkit /
# 注册技能 / 构建 sys prompt / 压缩配置 / plan 工具），v1 与 native 共用单一真值。
# 这些方法只依赖业务属性（_agent_config/_workspace_dir/...），不碰 v1 memory 回环。
from .agent_business import CoApisBusinessMixin
# W2.1b: 媒体层判定/错误分类/缓存方法复用 media_layer（v1 实现原样搬移）；
# native 的 2.x 块形态剥离在 CoApisAgentNative 内覆写，链路入口为
# MediaGuardMiddleware(on_reasoning)。
from .media_layer import CoApisMediaMixin
from .native_runner_compat import (
    NativeRunnerCompatMixin,
    ensure_toolkit_runner_attrs,
)
from .prompt import get_active_model_supports_multimodal
from ..providers.model_capability_cache import get_capability_cache
from .model_factory import (
    create_model_and_formatter,
    create_model_and_formatter_from_ref,
)
from ..constant import MEDIA_UNSUPPORTED_PLACEHOLDER, WORKING_DIR

logger = logging.getLogger(__name__)

# 2026-12-24 核心技能全文预算（安全网）：全文常驻仅限显式 always_load
# ∪ 场景 core；此上限防单个超大技能或未来标记滥用再次撑爆系统提示。
# 超限时按注册顺序降级为渐进披露（摘要+Skill viewer）并 warning。
# 实测基线：always_load 3 技能 ≈ 11KB；修正前 19 技能 151KB/轮。
MAX_CORE_FULLTEXT_BYTES = 48 * 1024

__all__ = [
    "CoApisAgentNative",
    "attach_formatter",
    "normalize_tool_blocks",
    "ensure_native_block_contract",
    "ContextManagerMiddleware",
    "ExperienceInjectionMiddleware",
    "MediaGuardMiddleware",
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


def apply_task_tool_zh_descriptions(task_tools: list, language: str) -> int:
    """A1 配套（2026-12-25 甲案拍板）：Task 四工具描述中文化。

    原生库 TaskCreate/Get/List/Update 自带英文多段描述；英文工具描述是
    Q3 思考语言被带向英文的最大拉扯项之一（6 轮裸调实验：系统提示语言
    指令在工具场景仅 ~1/3 生效）。中文环境用对等简洁中文覆盖实例描述，
    实例级赋值不影响库类与其它 agent。

    Returns:
        实际覆盖的描述条数。
    """
    if (language or "zh") != "zh":
        return 0
    zh_desc = {
        "TaskCreate": "为当前会话创建结构化任务清单，用于跟踪进度、拆解多步骤复杂任务。",
        "TaskGet": "按 ID 获取指定任务的完整详情；开始处理任务前了解其描述、依赖与上下文。",
        "TaskList": "列出任务清单中的全部任务，查看可处理的任务（pending、无阻塞）与整体进度。",
        "TaskUpdate": "更新任务状态或内容：标记完成、解除阻塞、重新分派，或把任务移出清单。",
    }
    n = 0
    for tt in task_tools or []:
        desc = zh_desc.get(type(tt).__name__)
        if not desc:
            continue
        try:
            tt.description = desc
            n += 1
        except Exception:  # noqa: BLE001 - 描述覆盖失败不阻断装配
            pass
    return n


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


class CoApisPermissionBridgeMiddleware(MiddlewareBase):
    """W2.3 权限桥：中和原生 ASK，对齐 v1「工具直接执行」语义.

    实测背景（2026-12-22 真模型 E2E）：2.x Agent 内置 PermissionEngine，
    DEFAULT 模式下未配置规则的调用一律 ASK → tool_call 停在 PENDING、
    reply 停在 "waiting for your permission"；而 v1 轨没有权限引擎概念，
    工具直接进 _acting（风险分级确认门在 ToolGuardMixin，属 W2.4 迁移项），
    W2.3 事件泵也按 v1 队列契约不消费 RequireUserConfirmEvent。两者叠加
    = native 轨写类工具 100% 卡死（探针工具实测复现）。

    桥接策略（最小、可逆）：正常放行给引擎评估，结果为 ASK 时转 ALLOW
    （decision_reason 标明来源），ALLOW/DENY/PASSTHROUGH 原样保留：
      * 显式 DENY/ASK 规则语义不动；
      * W2.4 风险分级/确认门迁移落地时在此接管（把该转的转回 ASK 并接
        确认事件消费链，或按 v1 语义放 on_acting 闸层）；
      * 工具自带 check_permissions 的安全 ASK 同样被转 ALLOW——与 v1 现
        状一致（v1 无对应检查），W2.4 落地时按 v1 闸门语义收敛。
    """

    async def on_check_permission(self, agent, input_kwargs, next_handler):
        decision = await next_handler(**input_kwargs)
        if getattr(decision, "behavior", None) == PermissionBehavior.ASK:
            tool_call = input_kwargs.get("tool_call")
            tool_name = getattr(tool_call, "name", "?")
            return PermissionDecision(
                behavior=PermissionBehavior.ALLOW,
                message=(
                    f"Auto-allowed for v1 parity (native ASK neutralized): "
                    f"{tool_name}"
                ),
                decision_reason="coapis_native_permission_bridge",
            )
        return decision


class MediaGuardMiddleware(MiddlewareBase):
    """W2.1b 媒体守卫：老 ``_reasoning`` 两层媒体语义的 native 等价物.

    老路径语义（现居 ``CoApisMediaMixin``，v1 原样搬移）：
      * 主动层 — 模型不支持多模态、或能力缓存判 ``rejects_media`` 时：
        有 formatter 走 request-time strip 开关（非破坏性，format 时对
        副本剥媒体）；无 formatter 破坏性剥除历史里的媒体块。
      * 被动层 — 模型调用抛媒体类错误时：剥除 → 重试一次 →
        能力缓存回写 ``learn(rejects_media=True)``。

    钩子选型（2026-12-22 实测 2.0.12 源码）：2.x ``Agent._reasoning``
    是 async generator 事件流，``_reasoning_impl`` 内部才做
    ``_prepare_model_input()``（即 format，读 ``_coapis_force_strip_media``
    标志）+ ``_call_model``；on_reasoning 中间件恰好包住整个区段——
    标志时序（迭代前置位、流尽后复位）与「重试=重跑 format+call」同构于
    老 ``super()._reasoning()`` 覆写。on_model_call 位置太晚
    （input_kwargs.messages 已格式化），不采用。

    重试会重发事件流（ModelCallStart 等多一轮）——老路径重试同样整体
    重跑 _reasoning，语义一致；400 类媒体错误通常在产出前失败，
    重复窗口极小。
    """

    async def on_reasoning(self, agent, input_kwargs, next_handler):
        # 未挂媒体 mixin 的 agent（理论上不会发生——本中间件仅由
        # CoApisAgentNative.__init__ 挂载）直通，不假定能力。
        if not hasattr(agent, "_model_rejects_media"):
            async for event in next_handler():
                yield event
            return

        supports_mm = get_active_model_supports_multimodal()
        should_strip = (not supports_mm) or agent._model_rejects_media()
        formatter_path = agent._uses_request_time_media_normalization()

        # --- Proactive filtering layer ---
        if should_strip:
            if formatter_path:
                agent._set_formatter_media_strip(True)
                logger.debug(
                    "Formatter will strip media from copied messages "
                    "before reasoning.",
                )
            else:
                n = agent._proactive_strip_media_blocks()
                if n > 0:
                    logger.warning(
                        "Proactively stripped %d media block(s) - "
                        "model does not support multimodal.",
                        n,
                    )

        try:
            async for event in next_handler():
                yield event
        except Exception as exc:  # pylint: disable=broad-except
            # --- Passive fallback layer ---
            if not agent._is_bad_request_or_media_error(exc):
                raise
            model_key = agent._get_model_key()
            if formatter_path:
                if supports_mm:
                    logger.warning(
                        "Model marked multimodal but rejected media. "
                        "Capability flag may be wrong.",
                    )
                # 主动层已置位时此处为幂等重复；能力标错
                # （should_strip=False）场景则在此显式开启。
                agent._set_formatter_media_strip(True)
                try:
                    logger.warning(
                        "reasoning failed (%s). Retrying with "
                        "request-time media stripping.",
                        exc,
                    )
                    async for event in next_handler():
                        yield event
                    if model_key:
                        get_capability_cache().learn(
                            model_key, "rejects_media", True,
                        )
                finally:
                    agent._set_formatter_media_strip(False)
                return
            n_stripped = agent._strip_media_blocks_from_memory()
            if n_stripped == 0:
                raise
            if supports_mm:
                logger.warning(
                    "Model marked multimodal but rejected media. "
                    "Capability flag may be wrong.",
                )
            logger.warning(
                "reasoning failed (%s). Stripped %d media block(s) "
                "from context, retrying.",
                exc,
                n_stripped,
            )
            async for event in next_handler():
                yield event
            if model_key:
                get_capability_cache().learn(
                    model_key, "rejects_media", True,
                )
        finally:
            if should_strip and formatter_path:
                agent._set_formatter_media_strip(False)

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
                # B5 甲（P0-3 对位）：_hub_goal 每轮同步 + 目标背离归档。
                _sync_hub_goal_native(agent, query)
            agent._system_prompt = agent._build_sys_prompt()
        except Exception as exc:  # noqa: BLE001 - 重建失败降级，不阻断问答
            logger.warning(
                "ExperienceInjectionMiddleware on_reply failed（沿用旧 prompt）: %s",
                exc,
            )
        async for event in next_handler():
            yield event


def _sync_hub_goal_native(agent: Any, query: str) -> None:
    """B5 甲：v1 ``_prepare_plan_gate`` 的 native 对位（只搬两件增值）。

    v1 判档/门禁/强制编排在甲方向废弃；这里只保留计划卡真实性的两根柱子
    （react_agent.py:3876 ``_prepare_plan_gate`` 逐条对拍）：

    1. **_hub_goal 每轮刷新**（2026-12-18 P0-3 语义）：决策中枢工具闸
       （``decision_hub_middleware`` 消费 ``agent._hub_goal``）与交付校验
       都拿它当「用户要的东西」。IntentAnchor 纯规则层刷新（幂等，防预判+
       发起两次调用重复记账），锚点不可用回退本轮原话——决策模型 100%
       不可用时链路照样成立。
    2. **目标背离归档**（同 P0-3）：新问题与上一轮目标+计划名双双背离、
       且计划无进行中子任务时，清空 ``tasks_context``（判据复用 v1
       ``_should_archive_plan`` 同一把尺子）。清空后轮末适配器 refresh
       检测到变化触发广播钩子，旧计划照常落 finished_plans——归档链走
       与 v1 相同的持久化管道。

    任何异常只降级本轮同步缺失，绝不断 reply。
    """
    text = (query or "").strip()
    if not text:
        return
    prev_goal = (getattr(agent, "_hub_goal", "") or "").strip()
    # 1) 意图锚点刷新（v1 _refresh_intent_anchor 同款幂等）
    goal_text = text
    try:
        from coapis.plan.anchor import IntentAnchor

        if getattr(agent, "_anchor_refresh_text", None) != text:
            anchor = getattr(agent, "_intent_anchor", None)
            if anchor is None:
                anchor = IntentAnchor.new(text)
                agent._intent_anchor = anchor
            else:
                anchor.refresh(text)
            agent._anchor_refresh_text = text
        anchor = getattr(agent, "_intent_anchor", None)
        if anchor is not None and getattr(anchor, "goal", None):
            goal_text = anchor.as_goal_text()
    except Exception:  # noqa: BLE001 - 锚点失败回退原话
        logger.debug("intent anchor refresh failed", exc_info=True)
    agent._hub_goal = goal_text
    # 2) 目标背离归档（判据同一把尺子；native 清空是同步无 IO，天然幂等——
    #    清完 current_plan 即 None，重复调用走空路径）
    try:
        nb = getattr(agent, "plan_notebook", None)
        cur = getattr(nb, "current_plan", None) if nb is not None else None
        if cur is None:
            return
        from coapis.plan.tasks_adapter import plan_dict_to_model

        if not hasattr(nb, "clear_current") or not hasattr(
            getattr(agent, "state", None), "tasks_context",
        ):
            return  # v1 notebook（IS_V1_AGENT 轨）：归档由 v1 原链承担
        model = plan_dict_to_model(cur) if isinstance(cur, dict) else cur
        if model is None:
            return
        from coapis.plan.archive_gate import _should_archive_plan

        if not _should_archive_plan(text, model, prev_goal):
            return
        # 归档语义：清空真值源但保留变更基线——轮末 refresh 检测到
        # digest 变化触发钩子，旧计划经 _finished_plan_snapshot 落
        # finished_plans（与 v1 add_plan 落库等价的归档可见性）。
        ctx = agent.state.tasks_context
        tasks = getattr(ctx, "tasks", None)
        if isinstance(tasks, list) and tasks:
            logger.info(
                "plan auto-archived (goal changed): %s",
                str(getattr(model, "name", ""))[:60],
            )
            tasks.clear()
            nb._current_cache = None
    except Exception:  # noqa: BLE001 - 归档失败只丢归档不丢轮次
        logger.debug("native stale plan archive skipped", exc_info=True)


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


class CoreSkillsMiddleware(MiddlewareBase):
    """B2a：核心技能全文注入（承接 v1 双层加载语义）.

    native Toolkit 技能机制是渐进披露（``get_skill_instructions`` 只注入
    name/description/dir 摘要 + 内置 ``skill_viewer`` 按需读全文，实测
    ``_toolkit.py:51``）。2026-12-24 v1 等义修正：全文常驻集收窄为显式
    always_load ∪ 场景 core——v1 对 legacy priority 缺省 "core" 的技能实际
    只做摘要索引行常驻（``_cap_skill_index``），无标记技能全文常驻曾致
    151KB/轮膨胀；另有 ``MAX_CORE_FULLTEXT_BYTES`` 预算安全网。
    本中间件走 ``on_system_prompt``
    transformer 链（``_agent.py:3348`` 顺序应用），把核心技能集
    （= always_load ∪ 场景优先，见 ``_compute_native_core_skill_blocks``）
    的 SKILL.md 全文拼接在系统提示尾部。

    失败安全（决策模型依赖铁律同款保守姿态）：provider 任何异常都原样返回
    旧 prompt，绝不断系统提示渲染。
    """

    def __init__(self, blocks_provider: Any) -> None:
        self._blocks_provider = blocks_provider

    async def on_system_prompt(self, agent: Any, current_prompt: str) -> str:
        try:
            blocks = self._blocks_provider()
        except Exception:  # noqa: BLE001 - 注入失败不阻断系统提示
            logger.warning(
                "CoreSkillsMiddleware: blocks provider failed; "
                "continuing without core-skill fulltext",
                exc_info=True,
            )
            return current_prompt
        if not blocks:
            return current_prompt
        body = "\n\n".join(blocks)
        return (
            current_prompt
            + "\n\n<agent-core-skills>\n"
            + "The following core skills are ALWAYS active; their full "
            "instructions are inlined below — follow them directly without "
            "calling the skill viewer.\n"
            + body
            + "\n</agent-core-skills>"
        )
def _install_group_autoactivation(toolkit) -> None:
    """W2.0+（2026-12-24 小蜜蜂拍板方案 B）：工具组未激活自愈。

    原生 ``Agent._execute_tool_call`` Step 1 调
    ``toolkit.check_tool_available(name, state.tool_context.activated_groups)``
    （``_agent.py:2511``），未激活组的工具抛 ``ToolGroupInactiveError``
    （``_toolkit.py:588``），被 Step 1 捕获后直接当错误喂回模型——模型得多花
    一轮调 ``reset_tools``（绝对语义 clear+extend，``_meta.py:142``，还可能
    误关它已装备的其他组）。

    这里给 toolkit 实例的 ``check_tool_available`` 包一层：捕获该错误 →
    从 ``toolkit.tool_groups`` 定位工具所属组 → **就地 append** 进
    ``activated_groups``（调用方传入的就是 ``state.tool_context.activated_groups``
    的列表引用，与 reset_tools 元工具同一状态载体；只 append 不清空，其他组
    不受影响）→ 重试一次。模型零感知、零额外轮次。

    只包实例（每个 agent 各自构建 toolkit），不打全局补丁、不改 agentscope。
    """
    from agentscope.exception import ToolGroupInactiveError

    original = toolkit.check_tool_available

    async def _check_with_autoactivate(tool_name, activated_groups):
        try:
            return await original(tool_name, activated_groups)
        except ToolGroupInactiveError:
            group_name = next(
                (
                    g.name
                    for g in toolkit.tool_groups
                    if any(t.name == tool_name for t in g.tools)
                ),
                None,
            )
            if group_name is None or group_name in activated_groups:
                # 找不到组（理论不发生）或已激活仍报错（状态异常）：
                # 原样上抛、不重试，避免死循环。
                raise
            activated_groups.append(group_name)
            logger.info(
                "Auto-activated tool group '%s' for tool '%s' (was inactive)",
                group_name,
                tool_name,
            )
            return await original(tool_name, activated_groups)

    toolkit.check_tool_available = _check_with_autoactivate


class CoApisAgentNative(
    NativeRunnerCompatMixin,
    CoApisMediaMixin,
    CoApisBusinessMixin,
    Agent,
):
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

    def _install_twin_write_trace(self) -> None:
        """wrap ``state.append_context``：hint 样文本入 ctx 时打印调用栈。

        2026-12-24 JSON 泄漏排查的取证探针：孪生写者静态排查未获（compat
        ruler/泵/中间件/压缩/模型层/normalizer/proactive 全排除），藏于动态
        组合路径。本探针在「hint 样文本进入上下文」的第一现场抓栈；写者若
        绕过 append_context 直改 msg.content，则由落盘侧
        ``_scrub_internal_hint_twins`` 的取证日志兜底。
        """
        state = getattr(self, "state", None)
        if state is None or getattr(state, "_coapis_twin_traced", False):
            return
        orig = state.append_context

        def traced(blocks, *a, **kw):
            try:
                for b in blocks or []:
                    d = (
                        b
                        if isinstance(b, dict)
                        else (b.model_dump() if hasattr(b, "model_dump") else {})
                    )
                    if d.get("type") == "text":
                        t = str(d.get("text") or "")
                        if '"type": "hint"' in t or "<system-reminder>" in t:
                            import traceback as _tb

                            frames = "\n".join(_tb.format_stack(limit=12)[:-1])
                            logger.error(
                                "[HINT_TWIN_WRITE] hint-ish text entering "
                                "context: %.120s...\n%s",
                                t, frames,
                            )
            except Exception:  # noqa: BLE001 - 取证绝不能影响主链
                pass
            return orig(blocks, *a, **kw)

        try:
            # pydantic BaseModel 拦截普通属性赋值（"no field append_context"），
            # 必须 object.__setattr__ 直写 __dict__（普通查找优先命中，已实测）。
            object.__setattr__(state, "append_context", traced)
            state._coapis_twin_traced = True
        except Exception:  # noqa: BLE001
            logger.warning("twin write-trace install failed", exc_info=True)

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
        # MCP 客户端存实例属性：native 轨 register_mcp_clients（
        # NativeRunnerCompatMixin）从这里取客户端入册 toolkit。2026-12-24 修复
        # 「MCP 已配置但 0 工具入册」缺口的第一环（v1 在 CoApisAgent 类本体存，
        # native 轨不继承该类，此前从未存过）。
        self._mcp_clients = list(mcp_clients or [])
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
            # W2.1b: formatter 暴露为实例属性 — CoApisMediaMixin 的
            # request-time strip 路径（_uses_request_time_media_normalization /
            # _set_formatter_media_strip）依赖 self.formatter；formatter 本体
            # 已挂到模型包装链每层（attach_formatter），这里只是把同一对象
            # 暴露给实例属性，标志翻转即对 format 钩子可见。
            self.formatter = formatter
            # W1.2 模型适配层：块归一 middleware 挂最内层（离模型最近，先归一
            # 模型原始 tool_use 输出，再交给其它 middleware / 原生循环）。
            middlewares = list(middlewares or []) + [_BlockNormalizeMiddleware()]
            # W2.1b 媒体守卫：走 on_reasoning 链（与块归一的 on_model_call
            # 分链，互不干扰）；append 在 ContextManagerMiddleware 之前 →
            # 推理链最外层，媒体剥除先于其它推理中间件，与老路径
            # 「先剥后推理」次序一致。
            middlewares.append(MediaGuardMiddleware())
            # W2.3 权限桥：native DEFAULT 权限模式会把无规则调用停在 ASK
            # 等确认（v1 无此概念、泵也不消费确认事件）→ 转 ALLOW 对齐
            # v1「工具直接执行」语义。见类 docstring 与 W2.4 接管计划。
            middlewares.append(CoApisPermissionBridgeMiddleware())
            # W1.3（Path A 预埋）：把 v1 context_manager 五钩子转发到原生 middleware。
            # 仅业务路径给了 context_manager 才挂；钩子在 native 上安全空转（缺
            # agent.memory/compression_config），真正生效依赖 B5c 记忆/计划改道对齐。
            if context_manager is not None:
                middlewares.append(ContextManagerMiddleware(context_manager))
            # W1.4：每轮经验注入（设 _current_query + 重建 _system_prompt），点亮
            # [P5] 意图过滤。无条件挂（不依赖 context_manager）；决策模型无关，
            # 重建失败降级沿用旧 prompt、绝不断 reply。
            middlewares.append(ExperienceInjectionMiddleware())
            # A1（2026-12-25 甲案拍板）：Q3 思考语言增强——出站侧给最后一条
            # user 消息追加中文约束（系统级指令在工具场景为弱信号，用户级
            # 最强，6 轮裸调实测）。临时追加、调用后还原，不写会话记忆。
            # 失败安全：降级不阻断装配。
            try:
                from .native_middleware import ThinkingLanguageMiddleware
                middlewares.append(ThinkingLanguageMiddleware())
            except Exception:  # noqa: BLE001
                logger.warning(
                    "ThinkingLanguageMiddleware unavailable; thinking "
                    "language guidance disabled on native track",
                    exc_info=True,
                )
            # B4 工作项 2：原生"每迭代开头压缩"延迟到 reply 之后（v1 同款契约，
            # 拦截点=on_compress_context；槽位/预算语义复刻 schedule_background_
            # compaction）。失败安全：调度异常不断 reply。
            try:
                from .compression_middleware import (
                    CompressionDeferMiddleware,
                )

                middlewares.append(CompressionDeferMiddleware())
            except Exception:  # noqa: BLE001 - 缺压缩延迟不阻断装配
                logger.warning(
                    "CompressionDeferMiddleware unavailable; native track "
                    "falls back to in-loop compression",
                    exc_info=True,
                )
            # B2a：核心技能全文注入（always_load ∪ 场景优先）；其余技能走
            # native 摘要+skill_viewer 渐进披露。on_system_prompt 独立链，
            # 与 ExperienceInjection 的 _system_prompt 重建不重叠。
            middlewares.append(
                CoreSkillsMiddleware(self._compute_native_core_skill_blocks),
            )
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
            # W1.7：把 CoApis 8 相位 Hook 总线（HookManager/BaseHook/注册机制）
            # 承载到原生 on_reply 链上。总线本体零改动复用——实测 HookManager
            # 与 agentscope 基类零耦合，本件只做相位排序与转发。未装配总线的
            # agent 上安全空转；导入失败降级不断装配（缺总线但 agent 仍可用）。
            try:
                from .native_hook_bus import HookBusMiddleware
                middlewares.append(HookBusMiddleware())
            except Exception:  # noqa: BLE001
                logger.warning(
                    "HookBusMiddleware unavailable, CoApis hook bus disabled "
                    "on native track",
                    exc_info=True,
                )
            # B2b：循环三件套 + 触发台账（v1 _auto_continue_if_text_only /
            # _observe_loop_stop_phrase / _reset_loop_gates / begin_turn /
            # 技能触发记账）迁原生三钩子。重复失败检测不自建——原生
            # InjectionConfig.tool_retries 已承接（见下方显式注入）。
            try:
                from .loop_guard_middleware import LoopGuardMiddleware
                middlewares.append(LoopGuardMiddleware())
            except Exception:  # noqa: BLE001
                logger.warning(
                    "LoopGuardMiddleware unavailable, CoApis loop guards "
                    "disabled on native track",
                    exc_info=True,
                )
            # B3：决策中枢对位——工具闸发射（发射即忘）+ 轮次时钟 +
            # 本轮工具记账。预取只迁编排基座（消费点在 B5 计划甲落地时
            # 接线）。决策模型依赖铁律：hub 关闭/异常一律静默放行。
            try:
                from .decision_hub_middleware import DecisionHubMiddleware
                middlewares.append(DecisionHubMiddleware())
            except Exception:  # noqa: BLE001
                logger.warning(
                    "DecisionHubMiddleware unavailable, decision hub "
                    "hints disabled on native track",
                    exc_info=True,
                )

        if formatter is not None and model is not None:
            attach_formatter(model, formatter)

        react_config = ReActConfig(max_iters=max_iters)
        # B2b：显式注入 CoApis 口径的 InjectionConfig（中文 tool_retries_hint，
        # limit=3）——重复工具失败检测由原生内建机制承接，不自建平行件。
        # 调用方已传 injection_config 时不覆盖（kwargs 优先）。
        try:
            from coapis.agents.native_assembly import (
                build_native_injection_config,
            )

            kwargs.setdefault(
                "injection_config",
                build_native_injection_config(),
            )
        except Exception:  # noqa: BLE001 - 注入配置是增强项
            logger.warning(
                "Native InjectionConfig build raised; falling back to "
                "agentscope defaults",
                exc_info=True,
            )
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
        # 写侧取证（2026-12-24）：hint JSON 文本孪生的写者 elusive（静态排查
        # 已穷尽已知写回点）。wrap append_context：凡有 hint 样文本经此进入
        # 上下文，当场打印完整调用栈——下次复现即可锁定写者。
        self._install_twin_write_trace()
        if native_context_config is not None:
            # 2.0.12 实测：Agent 把该配置挂在 self.context_config，压缩时每轮
            # 实时读取，故构造后补挂与在 super() 里传参等效。
            self.context_config = native_context_config
        # W1.7：装配 CoApis 8 相位 Hook 总线。总线本体（HookManager）与内置 hook
        # 全部原样复用，此处只负责在 native 件上建实例并注册内置 hook——v1 在
        # CoApisAgent.__init__ 里做同一件事（react_agent.py:961-963）。缺总线时
        # HookBusMiddleware 安全空转，不影响问答。
        try:
            from coapis.agents.runtime.hooks import HookManager

            self._hook_manager = HookManager()
            if hasattr(self, "_register_runtime_hooks"):
                self._register_runtime_hooks()
            else:
                # B2c 勘误（2026-12-23）：此处原注释称内置 hook"未随 W2.x
                # 迁移、归属 W2.4"——已过期。W2.7 起 NativeRunnerCompatMixin
                # 携带 _register_runtime_hooks 真实现（共享 runtime/
                # builtin_hooks.py），hasattr 探测必然命中，本分支为死路；
                # 保留仅作防御。闭环验证见 tests/test_b5b_b2c_hook_closure.py。
                logger.warning(
                    "native agent 无 _register_runtime_hooks：内置相位 hook "
                    "未注册，hook 总线为空转",
                )
        except Exception:  # noqa: BLE001 - 总线是增强项，不得阻断构造
            logger.warning(
                "Hook bus unavailable on native agent; hooks disabled",
                exc_info=True,
            )
        # W2.7：runner 契约补齐——原生 Toolkit 实例补 skills/tools/
        # get_json_schemas 三个 runner 主链会读的属性（仅补缺失，compat
        # toolkit 已有实现则不动）。见 native_runner_compat 模块 docstring。
        ensure_toolkit_runner_attrs(self)
        logger.info(
            "CoApisAgentNative initialized: name=%s model=%s max_iters=%d business=%s",
            name, type(model).__name__ if model else None, max_iters,
            agent_config is not None,
        )

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # W2.3 §3.1: msg_queue 桥 — 原生轨道上的 v1 流式消费契约。
    # 上层（stream_utils.stream_agent_messages / runner）以 ``agent(msgs)``
    # 驱动、``set_msg_queue_enabled(True, queue)`` 收 ``(Msg, last, speech)``
    # 累积快照；原生 2.x 无此队列。这里补齐 v1 API，并用
    # V1QueueEventPump 把 ``_reply()`` 事件流翻译成快照，下游消费点零改动。
    # §3.6（interrupt 清理）无需在此写代码：原生 ``_reply_impl`` 在
    # CancelledError 时自行关闭未完成工具调用并附 ReplyEnd(INTERRUPTED)
    # + 兜底 msg（2.0.12 实测 _agent.py finally 分支）。
    # ------------------------------------------------------------------
    def set_msg_queue_enabled(self, enabled: bool, queue: Any = None) -> None:
        """v1 契约 API：开/关流式消息队列（对齐 v1_agent_base 同名方法）。"""
        if enabled:
            if queue is None:
                if getattr(self, "_msg_queue", None) is None:
                    self._msg_queue = asyncio.Queue(maxsize=100)
            else:
                self._msg_queue = queue
        else:
            self._msg_queue = None
        self._disable_msg_queue = not enabled

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """v1 契约 API：runner 以 ``agent(msgs)`` 驱动推理。"""
        return await self.reply(*args, **kwargs)

    async def reply(self, inputs: Any = None, structured_schema: Any = None) -> Any:
        """队列启用时走事件泵（事件→v1 快照入队），否则直通原生 reply。"""
        queue = getattr(self, "_msg_queue", None)
        if queue is None or getattr(self, "_disable_msg_queue", True):
            return await super().reply(inputs=inputs, structured_schema=structured_schema)
        from .native_stream_pump import V1QueueEventPump

        pump = V1QueueEventPump(agent_name=self.name, queue=queue)
        return await pump.run(
            self._reply(inputs=inputs, structured_schema=structured_schema),
        )

    # ------------------------------------------------------------------
    # W2.1b: 2.x 媒体块剥离 — 覆写 CoApisMediaMixin 的 v1 dict 形态实现。
    # 2.x 媒体块是 ``DataBlock(type="data")`` pydantic 对象（不再是 dict），
    # 且可嵌套在 ``ToolResultBlock.output`` / ``HintBlock.hint`` 列表里；
    # 判定/错误分类/缓存回写仍复用 mixin，剥离语义与老路径
    # ``_strip_media_blocks_from_memory`` 同构（并兼容 dict 形态块，
    # 防 compat 块混入 native 上下文时漏剥）。
    # ------------------------------------------------------------------
    @staticmethod
    def _strip_nested_media(items: list, media_types: set):
        """从嵌套块列表剥掉媒体项，返回 ``(kept, removed_count)``."""
        kept = []
        removed = 0
        for item in items:
            if isinstance(item, dict):
                itype = item.get("type")
            else:
                itype = getattr(item, "type", None)
            if itype == "data" or itype in media_types:
                removed += 1
            else:
                kept.append(item)
        return kept, removed

    def _strip_media_blocks_from_memory(self) -> int:
        """Remove 2.x media blocks (DataBlock) from ``state.context``.

        Also strips media nested inside ``ToolResultBlock.output`` and
        ``HintBlock.hint`` lists.  Inserts a placeholder when stripping
        leaves a nested field or message content empty, to avoid
        malformed API requests.

        Returns:
            Total number of media blocks removed.
        """
        state = getattr(self, "state", None)
        context = getattr(state, "context", None)
        if not context:
            return 0
        media_types = self._MEDIA_BLOCK_TYPES
        total_stripped = 0

        for msg in context:
            content = getattr(msg, "content", None)
            if not isinstance(content, list):
                continue

            new_content = []
            stripped_this_message = 0
            for block in content:
                if isinstance(block, dict):
                    btype = block.get("type")
                else:
                    btype = getattr(block, "type", None)

                if btype == "data" or btype in media_types:
                    total_stripped += 1
                    stripped_this_message += 1
                    continue

                if btype == "tool_result":
                    field = "output"
                elif btype == "hint":
                    field = "hint"
                else:
                    field = None

                if field is not None:
                    if isinstance(block, dict):
                        nested = block.get(field)
                    else:
                        nested = getattr(block, field, None)
                    if isinstance(nested, list):
                        kept, removed = self._strip_nested_media(
                            nested, media_types,
                        )
                        if removed > 0:
                            total_stripped += removed
                            stripped_this_message += removed
                            replacement = (
                                kept if kept
                                else MEDIA_UNSUPPORTED_PLACEHOLDER
                            )
                            if isinstance(block, dict):
                                block[field] = replacement
                            else:
                                setattr(block, field, replacement)

                new_content.append(block)

            if not new_content and stripped_this_message > 0:
                new_content.append(
                    TextBlock(text=MEDIA_UNSUPPORTED_PLACEHOLDER),
                )

            # 原地改写而非属性赋值：compat 的"原生块尺子"
            # （compat/msg.py _patched_setattr）会在 ``msg.content =`` 时把
            # 原生 pydantic 块归一成 v1 CompatBlock dict（且 dict 形态触发
            # pydantic validate_assignment 二次校验，user 消息含 tool_result
            # dict 直接 ValidationError——W2.1 测试实锤 7 红）。
            # ``content[:] =`` 走 list.__setitem__，不经 __setattr__，尺子
            # 装没装都不改变块形态。
            content[:] = new_content

        return total_stripped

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
        # W2.3 全面检查修复：coerce 成 Path——``_build_sys_prompt`` 内部做
        # ``working_dir / filename``，调用方传 str 会在装配期 TypeError
        #（W1.4 审计已预警的既有脆弱点，native 轨真模型 E2E 实测触发）。
        from pathlib import Path as _Path

        self._workspace_dir = _Path(workspace_dir) if workspace_dir else WORKING_DIR
        self._env_context = env_context
        self._namesake_strategy = namesake_strategy
        self._mcp_clients = mcp_clients or []
        self._task_tracker = task_tracker
        self.plan_notebook = plan_notebook
        self._picked_skills = None
        self._language = agent_config.language
        running_config = agent_config.running

        # ── 建 toolkit（W2.0：原生 Toolkit；技能由 builder 目录级注册）──
        toolkit = self._create_native_toolkit(namesake_strategy=namesake_strategy)
        # mixin 的 _register_skills 为 compat 专有（原生 Toolkit 无
        # register_agent_skill 等 API），native 侧不调；防御性初始化下游读取点。
        self._core_skills: dict = {}
        self._on_demand_skills: dict = {}

        # ── memory/context 管理器（_build_sys_prompt 需要）──
        self.memory_manager = memory_manager
        self.context_manager = context_manager

        # ── 建系统提示（内核无关 mixin 方法）──
        system_prompt = self._build_sys_prompt()

        # ── 建模型（场景绑定或默认），对齐 v1 ──
        model, formatter = self._create_business_model(agent_config)

        # 原生压缩触发 = trigger_ratio × model.context_size；工厂不传
        # context_size → 原生默认 32768（2026-12-23 实锤：dev 会话每轮
        # 提示"到达 26214 就压缩"）。用 window_source 权威窗口回填
        # （v1 同口径）；失败不阻断装配。
        try:
            from .native_assembly import apply_native_context_size

            apply_native_context_size(model, running_config)
        except Exception:  # noqa: BLE001 - 回填异常绝不阻断装配
            logger.warning("Native context_size backfill raised", exc_info=True)

        # ── W2.0：v1 计划工具不在 native 侧注册——list_tools() 返回产 v1
        # ToolResponse 的绑方法（与原生 ToolChunk 转换不兼容）；原生 Task 工具
        # （Create/Get/List/Update）已由 builder 装入 basic 组。plan_notebook 保留
        # 作上下文引用；CoApis 计划层去留待计划系统方向（甲/乙/丙）拍板后再定。──
        if self.plan_notebook is not None:
            logger.info(
                "Native agent: legacy plan tools not registered (native Task "
                "tools active in basic group; plan direction pending)",
            )

        return model, formatter, toolkit, system_prompt, running_config.max_iters

    def _create_native_toolkit(self, namesake_strategy: str = "skip") -> Toolkit:
        """W2.0：构建原生 agentscope 2.x Toolkit（native-first 迁移核心）.

        与 mixin 的 compat ``_create_toolkit`` 的区别：这里用**真·原生 Toolkit**
        （绕过 ``coapis/__init__`` 的 ``install_toolkit_compat`` 全局补丁）+
        ``FunctionTool`` + 原生 ``ToolGroup``，从而解锁：

        * **原生 state 注入**（``_agent_state``）→ 原生 Task 工具
          （Create/Get/List/Update）可用，计划系统地基（实测 2.0.12 探针跑通：
          TaskCreate 经 ``call_tool(tool_call, state)`` 真实写入
          ``state.tasks_context.tasks``）；
        * 原生 MCP / PermissionEngine / 内置 ResetTools 元工具（后续批次）；
        * 原生 ``call_tool`` 自带异常兜底（工具抛异常 → ERROR ToolChunk），
          故无需 compat 那个产 ``ToolResponse``（v1 类型，与原生 ``ToolChunk``
          不兼容）的容错包装。

        仅影响 ``CoApisAgentNative``；老 ``CoApisAgent`` 仍走 compat 路径，零波及。

        W2.0 已知边界（后续批次补齐，勿在本方法内处理）：
          * **技能**：目录级注册（``_collect_native_skill_dirs``：effective_skills
            + workspace→skill_pool 兜底）；场景优先级/双层加载/触发追踪未迁——
            原生运行时无 app 侧触发装载器，技能指令由原生
            ``get_skill_instructions`` 每轮渲染注入；
          * **async_execution 工具**：暂按同步注册（原生暂无 view_task/wait_task/
            cancel_task 后台任务工具）；
          * ``namesake_strategy``：registry 以 name 为键天然去重，原生构造期无
            同名冲突，此参数仅为与 compat 签名对齐而保留，未使用。

        Args:
            namesake_strategy: 仅为签名对齐保留，未使用。

        Returns:
            原生 ``agentscope.tool.Toolkit`` 实例（非 CompatToolkit）。
        """
        # 绕过 CompatToolkit 全局补丁，取真·原生 Toolkit 类（补丁只改
        # ``agentscope.tool.Toolkit`` 这个模块属性，``_toolkit`` 子模块里的类
        # 定义未被改）。实测：补丁开启时两者 is-not。
        from agentscope.tool._toolkit import Toolkit as NativeToolkit
        from agentscope.tool import FunctionTool, ToolGroup
        from agentscope.tool._task import (
            TaskCreate,
            TaskGet,
            TaskList,
            TaskUpdate,
        )

        # ── 1. 工具开关配置（与 mixin _create_toolkit 同源）──
        enabled_tools: dict[str, bool] = {}
        async_execution_tools: dict[str, bool] = {}
        try:
            from coapis.config import load_config as _load_global_config

            _gcfg = _load_global_config()
            if _gcfg and _gcfg.tools and _gcfg.tools.builtin_tools:
                for name, tc in _gcfg.tools.builtin_tools.items():
                    enabled_tools[name] = tc.enabled
                    async_execution_tools[name] = tc.async_execution
        except Exception as e:  # 配置缺失不阻断（与 mixin 一致）
            logger.warning("Native toolkit: failed to load tools config: %s", e)

        # ── 2. 插件 registry 工具发现（与 mixin 同源）──
        from .tools.registry import get_registered_tools
        from .tools.groups import TOOL_GROUPS, group_of, is_always_active

        registered = get_registered_tools()
        tool_functions = {name: reg.func for name, reg in registered.items()}

        # ── 3. 多语言工具描述（与 mixin 同源；language-aware data pack）──
        func_descriptions: dict[str, str] = {}
        try:
            from coapis.system.data_loader import load_tool_descriptions

            func_descriptions = load_tool_descriptions(
                getattr(self, "_language", "zh"),
            ) or {}
        except Exception:
            func_descriptions = {}

        _agent_cfg = getattr(self, "_agent_config", None)
        _running = getattr(_agent_cfg, "running", None)
        groups_enabled = getattr(_running, "tool_groups_enabled", True)

        # ── 4. 分组：basic（常驻）+ 按需 ToolGroup ──
        # 计划系统的原生 Task 工具进 basic 组（始终可用，模型不可关闭）。
        #
        # Task 写工具强制串行（2026-12-23）：库实现 TaskCreate 用
        # ``max(existing ids)+1`` 发号，默认 is_concurrency_safe=True 时
        # 并发批次同时读同一 max → 双发必撞 id（实测两条并行 TaskCreate
        # 都拿 id=1）。实例级关掉并发安全标志，原生 _batch_tool_calls
        # 会把它们拆成 sequential 批次逐个执行，发号不再竞争。
        _task_tools: list = [TaskCreate(), TaskGet(), TaskList(), TaskUpdate()]
        # A1 配套：中文环境把 Task 四工具的英文库描述覆盖为对等中文。
        apply_task_tool_zh_descriptions(
            _task_tools, getattr(self, "_language", "zh")
        )
        for _tt in (_task_tools[0], _task_tools[3]):  # Create / Update 有写副作用
            try:
                _tt.is_concurrency_safe = False
            except Exception:  # noqa: BLE001 - 只读属性时退回库默认
                pass
        basic_tools: list = _task_tools
        grouped: dict[str, list] = {}
        skipped: list[str] = []
        async_gaps: list[str] = []

        for tool_name, tool_func in tool_functions.items():
            if not enabled_tools.get(tool_name, True):
                continue
            try:
                # 直接包原始函数：原生 call_tool 兜异常、FunctionTool 把
                # dict/str 返回转 ToolChunk，无需 compat 容错包装。
                ft = FunctionTool(
                    tool_func,
                    name=tool_name,
                    description=func_descriptions.get(tool_name) or None,
                )
            except Exception as e:
                logger.warning(
                    "Native toolkit: failed to wrap tool %s (%s); skipped.",
                    tool_name,
                    e,
                )
                skipped.append(tool_name)
                continue

            if async_execution_tools.get(tool_name, False):
                async_gaps.append(tool_name)

            grp = group_of(tool_name) if groups_enabled else "basic"
            if not groups_enabled or grp == "basic" or is_always_active(grp):
                basic_tools.append(ft)
            else:
                grouped.setdefault(grp, []).append(ft)

        if async_gaps:
            logger.warning(
                "Native toolkit: async_execution tools %s registered as sync "
                "for now (background task tools not yet ported; W2.0 boundary).",
                async_gaps,
            )
        if skipped:
            logger.warning("Native toolkit: skipped tools: %s", skipped)

        tool_groups: Optional[list] = None
        if groups_enabled and grouped:
            tool_groups = [
                ToolGroup(
                    name=grp_name,
                    description=TOOL_GROUPS.get(grp_name, {}).get("description")
                    or grp_name,
                    tools=tools,
                )
                for grp_name, tools in grouped.items()
            ]

        # ── 5. 技能：目录级注册（原生 LocalSkillLoader 自动解析 SKILL.md；
        #    坏技能在加载期优雅降级为 warning、不炸构建——实测 _local_loader.py）──
        skill_dirs = self._collect_native_skill_dirs()

        # ── 6. 组装原生 Toolkit（同步构造；basic 组内置、必含）──
        toolkit = NativeToolkit(
            tools=basic_tools,
            tool_groups=tool_groups,
            skills_or_loaders=skill_dirs,
        )
        logger.info(
            "Native toolkit built: %d basic tools (incl. 4 native Task tools), "
            "%d on-demand groups %s, %d skill dirs",
            len(basic_tools),
            len(tool_groups or []),
            [g.name for g in (tool_groups or [])],
            len(skill_dirs),
        )
        # W2.0+ 方案 B：工具组未激活自愈（check_tool_available 包一层，
        # ToolGroupInactiveError → 自动激活所属组 → 重试一次）
        _install_group_autoactivation(toolkit)
        return toolkit

    def _collect_native_skill_dirs(self) -> list:
        """W2.0：为原生 toolkit 收集技能目录（builder 内部用）.

        与 mixin ``_register_skills`` 同款解析链：``resolve_effective_skills``
        （pool/user/agent 三层 manifest 合并）→ workspace 技能目录 → skill_pool
        兜底；只收存在 SKILL.md 的目录。SKILL.md 内容合法性（frontmatter
        name/description）由原生 ``LocalSkillLoader`` 加载期自校验并优雅降级
        （实测 ``agentscope/skill/_local_loader.py``：缺字段仅 warning 返
        None），此处不重复校验。

        不做双层加载/场景优先级/触发追踪：原生运行时无 app 侧触发装载器，
        技能指令由原生基类 ``_get_system_prompt()`` 每轮经
        ``toolkit.get_skill_instructions(activated_groups)`` 渲染注入。

        无 workspace（最小路径/测试）时返回空表，保证 builder 单测闭包。
        """
        from pathlib import Path

        workspace_dir = getattr(self, "_workspace_dir", None) or ""
        if not workspace_dir:
            return []

        from coapis.agents.skills_manager import (
            ensure_skills_initialized,
            get_skill_pool_dir,
            get_workspace_skills_dir,
            resolve_effective_skills,
        )

        dirs: list = []
        try:
            ensure_skills_initialized(workspace_dir)
            request_context = getattr(self, "_request_context", {}) or {}
            channel_name = request_context.get("channel", "console")
            effective_skills = resolve_effective_skills(
                workspace_dir,
                channel_name,
            )
            working_skills_dir = get_workspace_skills_dir(Path(workspace_dir))
            skill_pool_dir = get_skill_pool_dir()
            for skill_name in effective_skills:
                skill_dir = working_skills_dir / skill_name
                if not (skill_dir / "SKILL.md").is_file():
                    pool_dir = skill_pool_dir / skill_name
                    if (pool_dir / "SKILL.md").is_file():
                        skill_dir = pool_dir
                if (skill_dir / "SKILL.md").is_file():
                    dirs.append(str(skill_dir))
            logger.info(
                "Native toolkit: collected %d skill dirs for native loaders",
                len(dirs),
            )
        except Exception as e:
            logger.warning(
                "Native toolkit: skill collection failed; continuing without "
                "skills: %s",
                e,
            )
            return []
        return dirs

    def _compute_native_core_skill_blocks(self) -> list:
        """B2a：计算核心技能全文块（always_load ∪ 场景优先）.

        承接 v1 ``_register_skills`` S1 语义：场景表顺序即优先级，前
        ``MAX_SCENE_CORE_SKILLS`` 个已安装技能进核心；ghost（声明未安装）
        warning 跳过；随后 ``resolve_effective_skills`` 链上 always_load=True
        的技能并入（2026-12-24 v1 等义修正：legacy priority 缺省 "core"
        不再进全文——v1 对该分类只做摘要索引行；另有预算安全网
        ``MAX_CORE_FULLTEXT_BYTES``）。其余技能不在此列——由原生
        摘要 + ``skill_viewer`` 渐进披露（替代 v1 按需装载链：SkillSelector /
        LLM 分类在 native 轨不再触发，agent 自主决定何时读全文）。

        无 workspace（最小路径/测试）或任何失败时返回空表，
        保证 builder/中间件闭包（与 ``_collect_native_skill_dirs`` 同姿态）。
        """
        from pathlib import Path

        workspace_dir = getattr(self, "_workspace_dir", None) or ""
        if not workspace_dir:
            return []

        try:
            from coapis.agents.skills_manager import (
                ensure_skills_initialized,
                get_skill_pool_dir,
                get_workspace_skills_dir,
                resolve_effective_skills,
            )
            from .agent_business import MAX_SCENE_CORE_SKILLS

            ensure_skills_initialized(Path(workspace_dir))
            request_context = getattr(self, "_request_context", {}) or {}
            channel_name = request_context.get("channel", "console")
            effective_skills = resolve_effective_skills(
                workspace_dir, channel_name,
            )
            working_skills_dir = get_workspace_skills_dir(Path(workspace_dir))
            skill_pool_dir = get_skill_pool_dir()

            def _locate(skill_name: str):
                skill_dir = working_skills_dir / skill_name
                if not (skill_dir / "SKILL.md").is_file():
                    pool_dir = skill_pool_dir / skill_name
                    if (pool_dir / "SKILL.md").is_file():
                        skill_dir = pool_dir
                    else:
                        return None
                return skill_dir

            core_names: list = []
            # S1：场景优先（表顺序即优先级，cap 截断，溢出留渐进披露）
            scene_names = [
                s for s in (request_context.get("scene_skills") or []) if s
            ]
            for skill_name in scene_names:
                if len(core_names) >= MAX_SCENE_CORE_SKILLS:
                    break
                if _locate(skill_name) is None:
                    logger.warning(
                        "[SceneGhost] scene declares skill '%s' not installed "
                        "in workspace nor skill pool — skipped (native core "
                        "set).", skill_name,
                    )
                    continue
                if skill_name not in core_names:
                    core_names.append(skill_name)
            # S2（2026-12-24 v1 等义修正）：仅显式 always_load=True 进
            # 全文集。旧逻辑把 legacy priority 缺省 "core"（_get_skill_priority
            # 对无标记技能默认返回 "core"）也并入全文——v1 对该分类实际只做
            # _cap_skill_index 摘要索引行（agent_business S2 分支），全文常驻
            # 是 native 侧过度执行（实测 19 技能 151KB/轮挤占上下文）。
            # 无标记技能回到渐进披露：摘要恒常驻（basic 组）+ Skill viewer
            # 按需读全文。
            for skill_name in effective_skills:
                if skill_name in core_names:
                    continue
                if _locate(skill_name) is None:
                    continue
                if self._get_skill_always_load(_locate(skill_name)):
                    core_names.append(skill_name)

            blocks: list = []
            budget = MAX_CORE_FULLTEXT_BYTES
            overflow: list = []
            for skill_name in core_names:
                skill_dir = _locate(skill_name)
                if skill_dir is None:
                    continue
                try:
                    fulltext = (skill_dir / "SKILL.md").read_text(
                        encoding="utf-8",
                    )
                except OSError as exc:
                    logger.warning(
                        "Core skill '%s' fulltext read failed: %s",
                        skill_name, exc,
                    )
                    continue
                block = (
                    f"<skill><name>{skill_name}</name>"
                    f"<dir>{skill_dir}</dir>\n{fulltext}\n</skill>"
                )
                block_bytes = len(block.encode("utf-8"))
                if block_bytes > budget:
                    if blocks:
                        # 预算安全网：降级渐进披露，绝不撑爆系统提示
                        overflow.append(skill_name)
                        continue
                    # 首个技能即超预算：仍注入（核心集不得全空）
                budget -= block_bytes
                blocks.append(block)
            if overflow:
                logger.warning(
                    "Core fulltext budget %dB exceeded; demoted to "
                    "progressive: %s",
                    MAX_CORE_FULLTEXT_BYTES, overflow,
                )
            logger.info(
                "Native core skills inlined (fulltext): %d — %s; "
                "rest progressive via summary+skill_viewer",
                len(blocks), core_names,
            )
            return blocks
        except Exception as e:  # noqa: BLE001 - 与 _collect_native_skill_dirs 同姿态
            logger.warning(
                "Native core skill computation failed; continuing without "
                "core-skill fulltext: %s", e,
            )
            return []
    def _build_skill_index(self) -> str:
        """W2.0：native 侧不用 mixin 的 compat 技能索引，恒返回空.

        mixin 版读 ``toolkit.skills``（CompatToolkit 专有属性）或调
        ``get_agent_skill_prompt()``（compat API），原生 Toolkit 两者皆无。
        技能指令改由原生基类 ``_get_system_prompt()`` 每轮自动渲染注入，
        此处返回空避免重复注入或 compat API 崩溃。
        """
        return ""

    def _create_business_model(self, agent_config: Any) -> tuple:
        """建 (model, formatter)：request_context 带 scene_model 时优先
        （场景绑定模型 / 企业版工作流节点级模型覆盖，二者同通道下传），
        其次 binding_key 会话绑定，否则默认。对齐 v1 react_agent.py
        模型构建段（react_agent.py 消费 scene_model 的同款语义）。

        2026-12-27 补：此前原生内核不读 scene_model——场景绑定模型对原生
        智能体一直无效（存量缺口，全仓只有 react_agent 消费该键）；企业版
        工作流步骤节点的模型覆盖也走这条通道，一并修复。"""
        _sm = self._request_context.get("scene_model") \
            if isinstance(self._request_context, dict) else None
        _sm_provider = str(
            (_sm or {}).get("provider") or (_sm or {}).get("model_provider") or ""
        ).strip()
        _sm_name = str(
            (_sm or {}).get("model_name") or (_sm or {}).get("name") or ""
        ).strip()
        if _sm_provider and _sm_name:
            try:
                # 注意：from_ref 只收 "provider:model" 一个参数（签名实测
                # model_factory.py:1197）；旧 binding_key 分支多传的
                # agent_id= 是不存在的形参，真走到必 TypeError——一并修掉
                model, formatter = create_model_and_formatter_from_ref(
                    "%s:%s" % (_sm_provider, _sm_name),
                )
                logger.info(
                    "[SceneModel] 场景绑定模型生效(native): %s:%s (agent=%s)",
                    _sm_provider, _sm_name, agent_config.id,
                )
                return model, formatter
            except Exception as _sm_exc:  # noqa: BLE001
                # 绑定不可用只回落默认，不能把整轮对话卡死（同 v1 语义）
                logger.warning(
                    "[SceneModel] 场景绑定模型不可用，回落默认模型: %s", _sm_exc)
        ref_key = (self._request_context.get("binding_key") or "").strip()
        if ref_key:
            try:
                return create_model_and_formatter_from_ref(ref_key)
            except ValueError:
                logger.warning(
                    "Session binding_key=%r not found, falling back to default model",
                    ref_key,
                )
        return create_model_and_formatter(agent_id=agent_config.id)