"""agentscope 2.x 智能体兼容层 —— ``ReActAgent`` 家族的收口处.

现状（实测 2026-12-02，agentscope 2.0.12）
----------------------------------------
2.x 把 ``ReActAgent`` **整个类删了**，换成 ``Agent`` + ``ReActConfig`` +
middleware；``agentscope.agent`` 的导出面只剩 ``Agent / A2AAgent /
ContextConfig / InjectionConfig / ModelConfig / ReActConfig / ...``。

而我方 ``CoApisAgent`` 是**直接继承 v1 ``ReActAgent``** 并覆写
``_reasoning / _acting / _summarizing / print / reply`` 这几个内部钩子
（实测 react_agent.py 3524 行、``self._reasoning`` 18 处、
``self._acting`` 15 处），所以内核接线是 as2 里最重的一批（细则 B5b），
会落在这个文件里。这里**先不放 ``ReActAgent``**——在没有真实现之前放一个
占位类，只会把"导入即报错"伪装成"运行到才报错"，属于自欺。

本文件目前只提供 ``CompressionConfig``：v1 它是 ``ReActAgent`` 的嵌套
pydantic 模型（实测 ``agent/_react_agent.py:106``），2.x 无对应物；而我方
``light_context_manager.py`` 会在运行时构造它，所以必须先有一份字段等价的
实现，否则连类型标注都接不上。B5b 落地内核后，v2 侧会把它接到
``Agent.compress_context`` 上。
"""
from __future__ import annotations

from typing import Any

__all__ = [
    "CompressionConfig",
    "IS_NATIVE_AGENT",
    "IS_V1_AGENT",
    "ReActAgent",
]


def _load_react_agent() -> tuple[Any, bool]:
    """v1 取上游真品 ``ReActAgent``；v2 取内迁实现。

    实测依据（as2-lab / agentscope 2.0.12）：2.x 只有事件流式的
    ``agentscope.agent.Agent``，其 ``_reasoning`` / ``_acting`` 是
    ``AsyncGenerator``，而 ``CoApisAgent`` 的四个覆写点是
    ``await super()._reasoning(...)`` 这种**协程**契约（实测 react_agent.py
    L3596/L3634 等），且 2.x 没有 ``print``。包装 v2 ``Agent`` 会逼着把
    react_agent.py 里约 600 行覆写体全部改写数据流，风险与规模都不可控；
    所以这里选择**内迁 v1 回环**（``_v1_impl/v1_react_agent.py``），
    保住协程契约、``print`` 钩子与 memory/toolkit 语义，让业务侧只需改
    一行 import。内迁件对块类型只做构造、不做 isinstance，该不变量由
    ``scripts/as2_b2_invariants_check.py`` 锁死。
    """
    try:
        from agentscope.agent import ReActAgent  # type: ignore[import-not-found]

        return ReActAgent, True
    except ImportError:
        from ._v1_impl.v1_react_agent import ReActAgent  # type: ignore[assignment]

        return ReActAgent, False


ReActAgent, IS_V1_REACT_AGENT = _load_react_agent()


def _native_agent_enabled() -> bool:
    """W1.8：是否让 ``CoApisAgent`` 走原生 2.x ``Agent`` 轨道.

    判据取自环境变量 ``COAPIS_AGENT_NATIVE=1``，**默认关闭**。

    默认关闭是刻意的：原生轨道（``CoApisAgentNative``）的 W1.7 reply 级接线
    在 agentscope 2.0.12 下命中蓝图停手判据、尚未补齐，且 B5c 的上下文组装
    仍未随迁。在双轨并行期内，生产与 dev 必须继续跑已验证的
    ``CoApisBusinessMixin`` 轨道，只有显式打开开关才切原生。

    该开关只影响 ``coapis.agents.CoApisAgent`` 的解析结果；
    ``ReActAgent`` / ``CompressionConfig`` 等符号仍按各自的版本判据加载，
    以免一处开关牵动全局符号（实测：容器内 IS_V1_AGENT=False，
    说明 compat 的符号选择已走 2.x 分支，与本开关互不干扰）。
    """
    import os

    return os.environ.get("COAPIS_AGENT_NATIVE", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


IS_NATIVE_AGENT = _native_agent_enabled()


def _load_compression_config() -> tuple[Any, bool]:
    """v1 取上游真品；v2 取字段等价的本地实现."""
    try:
        from agentscope.agent import ReActAgent  # type: ignore[import-not-found]

        return ReActAgent.CompressionConfig, True
    except (ImportError, AttributeError):
        pass

    from pydantic import BaseModel, Field

    class CompressionConfig(BaseModel):  # type: ignore[no-redef]
        """上下文自动压缩配置（字段与 agentscope 1.x 逐一对齐）.

        v1 里这个模型挂在 ``ReActAgent`` 下面；2.x 删了 ``ReActAgent``，
        由 compat 提供同名同字段的实现，供 ``light_context_manager`` 构造，
        实际压缩动作在 B5b 接到 ``Agent.compress_context``。
        """

        model_config = {"arbitrary_types_allowed": True}

        enable: bool
        """是否启用自动压缩。"""

        agent_token_counter: Any
        """token 计数尺子，必须与 agent 用的模型一致（v2 侧由 compat.token 提供）。"""

        trigger_threshold: int
        """内存总 token 超过该阈值就触发压缩。"""

        keep_recent: int = 3
        """最近多少条消息保持不压缩。"""

        compression_prompt: str = (
            "<system-hint>You have been working on the task described above "
            "but have not yet completed it. "
            "Now write a continuation summary that will allow you to resume "
            "work efficiently in a future context window where the "
            "conversation history will be replaced with this summary. "
            "Your summary should be structured, concise, and actionable."
            "</system-hint>"
        )
        """引导压缩模型生成摘要的提示词。"""

        compression_model: Any = None
        """压缩用的模型；为 None 时用 agent 自己的模型。"""

        compression_formatter: Any = None
        """压缩用的 formatter；为 None 时用 agent 自己的 formatter。"""

        summary_template: str = Field(
            default=(
                "<system-info>Here is a summary of your previous work\n"
                "# Task Overview\n"
                "{task_overview}\n\n"
                "# Current State\n"
                "{current_state}\n\n"
                "# Important Discoveries\n"
                "{important_discoveries}\n\n"
                "# Next Steps\n"
                "{next_steps}\n\n"
                "# Context to Preserve\n"
                "{context_to_preserve}</system-info>"
            ),
        )
        """把结构化摘要套进上下文时用的模板（与 1.x 默认文案一致）。"""

        summary_schema: dict = Field(default_factory=dict)
        """压缩模型输出结构化摘要所遵循的 schema。"""

    return CompressionConfig, False


CompressionConfig, IS_V1_AGENT = _load_compression_config()
