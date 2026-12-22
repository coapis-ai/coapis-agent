# -*- coding: utf-8 -*-
"""B5b W1.6 压缩接线测试：CoApis 压缩口径 → 原生 ContextConfig.

实测背景（2026-12-22）：agentscope 2.0.12 的 ``Agent`` 只认 ``ContextConfig``，
而 CoApis 侧 ``_build_compression_config`` 产出的是 **v1 形状的
``CompressionConfig``**（``trigger_threshold`` 字符阈值 / ``keep_recent`` 消息组数），
字段集完全不同。把老对象直接塞进 ``context_config`` 不会报错（pydantic 忽略未知键），
只会让全部配置静默落回原生默认值 —— 即「配了压缩但永不触发」。

故本测试锁两件事：
  1. 翻译层的映射正确性 + 缺口显式化（不可表达的旋钮必须被承认，不许假装等价）。
  2. 降级姿态：压缩关闭 / 配置缺失 / 翻译出错 → 返回 ``None``，agent 照常构造
     （压缩是增强项，不得让它不可用就把 agent 搞挂）。
"""
from __future__ import annotations

import pytest
from agentscope.agent import ContextConfig

from coapis.agents.native_assembly import (
    NATIVE_COMPRESSION_FIELD_GAPS,
    build_native_context_config,
)


class _Compact:
    def __init__(self, **overrides):
        self.enabled = overrides.get("enabled", True)
        self.compact_threshold_ratio = overrides.get("compact_threshold_ratio", 0.8)
        self.reserve_threshold_ratio = overrides.get("reserve_threshold_ratio", 0.1)
        self.keep_recent_default = overrides.get("keep_recent_default", 12)
        self.compaction_model_id = overrides.get("compaction_model_id", None)
        self.formatted_chars_per_token = overrides.get(
            "formatted_chars_per_token", 3.5,
        )


class _LightContextConfig:
    def __init__(self, compact):
        self.context_compact_config = compact


class _Running:
    def __init__(self, compact):
        self.light_context_config = _LightContextConfig(compact)


class _AgentConfig:
    """与产品调用方一致：native_agent 传的是 ``agent_config.running``."""

    def __init__(self, compact):
        self.running = _Running(compact)


def _cfg(compact):
    """取 native_agent 实际传入翻译层的那一层（running_config）."""
    return _AgentConfig(compact).running


def test_maps_ratios_to_native_context_config():
    """核心映射：compact_threshold_ratio→trigger_ratio、reserve→reserve."""
    cfg = _Compact(compact_threshold_ratio=0.75, reserve_threshold_ratio=0.2)
    result = build_native_context_config(_cfg(cfg), model=None)

    assert isinstance(result, ContextConfig)
    assert result.trigger_ratio == pytest.approx(0.75)
    assert result.reserve_ratio == pytest.approx(0.2)


def test_default_compact_config_maps_to_valid_native_config():
    """默认口径（0.8/0.1）翻译后必须是原生合法的（原生有 gt/le 约束）."""
    result = build_native_context_config(_cfg(_Compact()), model=None)

    assert isinstance(result, ContextConfig)
    assert 0 < result.trigger_ratio <= 0.9
    assert 0 < result.reserve_ratio < 0.9


def test_disabled_compaction_returns_none():
    """压缩显式关闭 → 不配原生压缩，返回 None（而非配一个错的）."""
    cfg = _Compact(enabled=False)
    assert build_native_context_config(_cfg(cfg), model=None) is None


def test_missing_context_config_returns_none_instead_of_raising():
    """配置树缺 light_context_config → 降级为 None，绝不抛."""

    class _Broken:
        running = object()

    assert build_native_context_config(_Broken(), model=None) is None


def test_out_of_range_ratio_degrades_to_none():
    """比值越界（原生会校验失败）→ 降级为 None，不让构造失败."""
    cfg = _Compact(compact_threshold_ratio=1.5, reserve_threshold_ratio=0.95)
    assert build_native_context_config(_cfg(cfg), model=None) is None


def test_unsupported_knobs_are_declared_not_faked():
    """已知缺口必须被显式承认：keep_recent/压缩专用模型等原生无对应字段.

    这些不是「忘了映射」，而是原生 ContextConfig 确实没有该能力；本测试防止
    后来者误以为缺口已补齐，或悄悄往 ContextConfig 里塞不存在的字段。
    """
    native_fields = set(ContextConfig.model_fields.keys())
    for knob in NATIVE_COMPRESSION_FIELD_GAPS:
        assert knob not in native_fields, (
            f"{knob} 已被原生支持，请更新翻译层与缺口清单"
        )


def test_does_not_pass_v1_shaped_config_to_native():
    """回归闸：绝不把 v1 形状的 CompressionConfig 当原生配置传出.

    这正是「静默失效」的成因。原生 ContextConfig 必须只由本翻译层产出，
    且不得携带 trigger_threshold / keep_recent 这类 v1 专有字段。
    """
    result = build_native_context_config(_cfg(_Compact()), model=None)

    assert type(result) is ContextConfig
    for forbidden in ("trigger_threshold", "keep_recent", "agent_token_counter"):
        assert forbidden not in type(result).model_fields


def test_model_argument_is_optional():
    """model 参数可省（原生压缩复用 agent 自身模型，当前不接专用模型）."""
    assert isinstance(
        build_native_context_config(_cfg(_Compact())), ContextConfig,
    )