# -*- coding: utf-8 -*-
# Copyright 2026 蜜蜂 & CoApis Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""W1.6：CoApis 压缩口径 → agentscope 2.x 原生 ``ContextConfig`` 的翻译层.

为什么需要这一层（实测 2026-12-22，勿凭记忆默写）
------------------------------------------------
原生 2.0.12 ``Agent`` 只认 ``ContextConfig``（构造参数 ``context_config``），
而 CoApis 的压缩口径挂在自研 ``ContextCompactConfig`` 上、并由
``CoApisBusinessMixin._build_compression_config`` 产出 **v1 形状的
``CompressionConfig``**（``enable / agent_token_counter / trigger_threshold``
（**字符**阈值）/ ``keep_recent``（**消息组数**）/ ``compression_model`` ...）。
两者的字段集**完全不同**，把老对象直接塞进 ``context_config`` 不会报错——
pydantic 会忽略未知键，于是压缩配置全部落回原生默认值，表现为
「配了压缩但永不触发」的静默失效。故必须显式翻译。

字段映射（逐项，右列均为实测 2.0.12 语义）
--------------------------------------------
===================================  =================================
CoApis ``ContextCompactConfig``      原生 ``ContextConfig``
===================================  =================================
``compact_threshold_ratio`` (0.8)    ``trigger_ratio`` (0.8)
``reserve_threshold_ratio`` (0.1)    ``reserve_ratio`` (0.1)
—— 无对应项 ——                      ``context_buffer_ratio`` 保持原生
``compaction_input_ratio`` (0.7)     丢弃（原生无「压缩请求预算」概念）
``keep_recent_default`` (12 组)      **无法表达**，见下方「已知缺口」
``compaction_model_id``              **无法表达**，见下方「已知缺口」
``formatted_chars_per_token``        **无法表达**（原生自估 token）
``tool_result_limit``                保持原生默认 50000
``compression_fallback_to_truncation`` 保持原生默认 True
===================================  =================================

⚠️ 数值相同 ≠ 语义相同：``compact_threshold_ratio`` 与 ``trigger_ratio``
默认都是 0.8，但前者是「CoApis 字符阈值 / 窗口」的比值、后者是
「原生 token 计数 / 原生最大上下文长度」的比值，且原生计数走它自己的
token 尺子而非 CoApis 的 ``formatted_chars_per_token`` 标定值。所以这是
**近似搬运**而非精确等价，别把它当成已验证无损。

已知缺口（原生无对应旋钮，本层不伪造，留给 B5c）
------------------------------------------------
1. ``keep_recent`` 的「消息组数」语义原生不存在（只有 token 比例的
   ``reserve_ratio``）；v1 侧 ``LightContextManager.pre_reasoning`` 还会
   逐轮按实时 token 预算重算它，原生没有等价挂载点。
2. ``compaction_model_id``（压缩专用模型）原生 ``ContextConfig`` 无字段；
   原生压缩固定复用 agent 自己的模型。

因此 ``build_native_context_config`` 返回 ``None`` 的两种情况是**有意的**：
压缩被显式关闭，或翻译过程出错（此时降级为「不配压缩」而不是配一个错的）。
两种情况都只记日志、绝不抛异常——压缩是增强项，不得因为它不可用而让
agent 起不来（决策模型依赖铁律的同款保守姿态）。
"""
from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)

__all__ = [
    "NATIVE_COMPRESSION_FIELD_GAPS",
    "build_native_context_config",
    "build_native_injection_config",
    "apply_native_context_size",
]

#: 翻译过程中被丢弃/无法表达的原生缺口，供测试与排障直接引用（避免各处
#: 手抄字段名手抖）。这里的每一项都是「CoApis 有、原生 ContextConfig 没有」。
NATIVE_COMPRESSION_FIELD_GAPS: tuple[str, ...] = (
    "keep_recent",
    "compaction_model_id",
    "formatted_chars_per_token",
    "compaction_input_ratio",
)


def build_native_context_config(
    running_config: Any,
    model: Any = None,
) -> Optional[Any]:
    """把 CoApis 压缩口径翻译成原生 ``ContextConfig``；不可用时返回 ``None``.

    Args:
        running_config: agent 的运行配置（``agent_config.running``），需带
            ``light_context_config.context_compact_config``。
        model: 会话模型。原生压缩固定复用它，保留参数只为与
            ``_build_compression_config`` 的签名对齐、便于日后接专用模型。

    Returns:
        ``ContextConfig`` 实例；压缩关闭或翻译失败时 ``None``（调用方据此
        不传 ``context_config``，让原生走它自己的默认行为）。
    """
    try:
        from agentscope.agent import ContextConfig
    except Exception as exc:  # noqa: BLE001 - 原生不可用则不配压缩
        logger.warning(
            "agentscope ContextConfig unavailable (%s); native agent runs "
            "without explicit compression config",
            exc,
        )
        return None

    try:
        lcc = running_config.light_context_config
        ccc = lcc.context_compact_config
    except Exception as exc:  # noqa: BLE001 - 配置缺失不阻断构造
        logger.warning(
            "CoApis context config unavailable (%s); native agent runs "
            "without explicit compression config",
            exc,
        )
        return None

    if not getattr(ccc, "enabled", True):
        logger.debug("Context compaction disabled in config; no native ContextConfig")
        return None

    try:
        config = ContextConfig(
            trigger_ratio=float(ccc.compact_threshold_ratio),
            reserve_ratio=float(ccc.reserve_threshold_ratio),
        )
    except Exception as exc:  # noqa: BLE001 - 比值越界等一律降级
        logger.warning(
            "Failed to build native ContextConfig from CoApis compact config "
            "(%s: %s); native agent runs without explicit compression config",
            type(exc).__name__,
            exc,
        )
        return None

    logger.info(
        "Native ContextConfig built: trigger_ratio=%.2f reserve_ratio=%.2f "
        "(approximate port from CoApis compact config; unsupported knobs %s "
        "left to native defaults)",
        config.trigger_ratio,
        config.reserve_ratio,
        ", ".join(NATIVE_COMPRESSION_FIELD_GAPS),
    )
    return config

def build_native_injection_config() -> Any:
    """B2b：CoApis 口径的原生 ``InjectionConfig``（重复工具失败检测）.

    v1 自建 ``_get_repeated_tool_error``（react_agent.py）检测"同工具同参
    连续失败"；原生 2.x 的 ``InjectionConfig.tool_retries_limit``（默认 3，
    ``agent/_config.py:289``）+ ``tool_retries_hint`` 是同语义内建，且默认
    即启用（Agent 构造缺省 ``InjectionConfig()``，``_agent.py:192``）。
    本函数只做一件事：把英文缺省 hint 换成中文口径并显式钉住 limit，
    **不自建**平行检测机制（B2 计划工作项 3 的决策）。
    """
    from agentscope.agent import InjectionConfig

    return InjectionConfig(
        tool_retries_limit=3,
        tool_retries_hint=(
            "最近 {count} 次以相同参数调用 '{tool_name}' 全部失败。"
            "请停止原样重试，检查错误信息并换一种方法。"
        ),
    )


def apply_native_context_size(model: Any, running_config: Any = None) -> Optional[int]:
    """把原生模型的 ``context_size`` 用 window_source 的权威窗口回填。

    原因：原生压缩触发 = ``context_config.trigger_ratio × model.context_size``
    （agentscope 2.0.12 ``_agent.py``），而 CoApis 模型工厂（model_factory /
    各 provider）从不传 ``context_size``，包装层 ``v1_base_kwargs_to_v2``
    也不透传 → 原生默认 32768。2026-12-23 dev 实锤：会话提示
    「context 已有 54483 tokens，到 26214（0.8×32768）就压缩」，每轮误触发。

    口径与 v1 一致：``resolve_window`` 产出的 effective_tokens =
    reported（provider 注册表 max_sequence_length）× safety_factor（默认
    0.7），受 ``max_input_length`` 封顶；v1 压缩触发同样是
    ``compact_threshold_ratio × effective_tokens``，回填后两轨触发点对齐。

    无权威信息时（reported 为 None 且无 configured）``resolve_window``
    返回 512 硬底——那是裁剪兜底值而非模型真实窗口，此时**不回填**，
    保持原生默认。任何异常只告警，绝不阻断装配。

    Returns:
        回填后的 effective context_size；``None`` 表示未回填。
    """
    try:
        from .context.window_source import (
            model_slot_of,
            reported_window_for,
            resolve_window,
        )

        provider_id, model_name = model_slot_of(model)
        reported = reported_window_for(provider_id, model_name)

        class _Reported:
            max_sequence_length = reported

        window = resolve_window(_Reported(), running_config)
        if window.source == "hard_floor":
            logger.debug(
                "No authoritative window for %s/%s; keeping native "
                "context_size default",
                provider_id,
                model_name,
            )
            return None
        before = getattr(model, "context_size", None)
        model.context_size = window.effective_tokens
        logger.info(
            "Native model context_size: %s -> %s (reported=%s, source=%s)",
            before,
            window.effective_tokens,
            reported,
            window.source,
        )
        return window.effective_tokens
    except Exception as exc:  # noqa: BLE001 - 窗口解析失败不阻断装配
        logger.warning(
            "Native context_size backfill failed (%s); keeping model default",
            exc,
        )
        return None
