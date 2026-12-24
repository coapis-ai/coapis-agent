# -*- coding: utf-8 -*-
"""apply_native_context_size 回归（2026-12-23 context_size 误配置修复）。

背景：原生压缩触发 = trigger_ratio × model.context_size；CoApis 模型工厂与
包装层都不传 context_size → 原生默认 32768，dev 实锤每轮误报
"到 26214（0.8×32768）就压缩"。修复：装配时用 window_source 权威窗口
（reported × safety_factor，受 max_input_length 封顶）回填，v1 同口径。
"""
from types import SimpleNamespace

import pytest

from coapis.agents.native_assembly import apply_native_context_size


class _FakeModel:
    def __init__(self, context_size=32768):
        self.context_size = context_size


def _patch_window(monkeypatch, reported, slot=("prov1", "model-x")):
    import coapis.agents.context.window_source as ws

    monkeypatch.setattr(ws, "model_slot_of", lambda model: slot)
    monkeypatch.setattr(ws, "reported_window_for", lambda pid, name: reported)


def test_reported_window_backfilled_with_safety_factor(monkeypatch):
    """模型自报 131072 → effective = int(131072 × 0.7) = 91750。"""
    _patch_window(monkeypatch, 131072)
    running = SimpleNamespace(
        max_input_length=131072,
        context_window_safety_factor=0.7,
        formatted_chars_per_token=2.2,
    )
    model = _FakeModel()
    result = apply_native_context_size(model, running)
    assert result == 91750
    assert model.context_size == 91750


def test_configured_cap_wins_over_larger_report(monkeypatch):
    """运维用 max_input_length 压顶：reported 200000 > configured 65536 → 用 65536。"""
    _patch_window(monkeypatch, 200000)
    running = SimpleNamespace(
        max_input_length=65536,
        context_window_safety_factor=0.7,
        formatted_chars_per_token=2.2,
    )
    model = _FakeModel()
    result = apply_native_context_size(model, running)
    assert result == int(65536 * 0.7)
    assert model.context_size == result


def test_config_fallback_when_provider_reports_nothing(monkeypatch):
    """provider 未报窗口 → configured 兜底（config_fallback），仍回填。"""
    _patch_window(monkeypatch, None)
    running = SimpleNamespace(
        max_input_length=64000,
        context_window_safety_factor=0.7,
        formatted_chars_per_token=2.2,
    )
    model = _FakeModel()
    result = apply_native_context_size(model, running)
    assert result == int(64000 * 0.7)
    assert model.context_size == result


def test_hard_floor_keeps_native_default(monkeypatch):
    """无任何权威信息（reported=None 且无 configured）→ 不回填，保持原生默认。

    resolve_window 此时返回 512 硬底——那是裁剪兜底值，不是模型真实窗口；
    回填它会让压缩触发器荒谬地激进。
    """
    _patch_window(monkeypatch, None, slot=(None, None))
    model = _FakeModel()
    result = apply_native_context_size(model, None)
    assert result is None
    assert model.context_size == 32768


def test_resolution_failure_never_raises(monkeypatch):
    """窗口解析链路任何异常只告警，不改模型、不阻断装配。"""
    import coapis.agents.context.window_source as ws

    def _boom(model):
        raise RuntimeError("provider registry exploded")

    monkeypatch.setattr(ws, "model_slot_of", _boom)
    model = _FakeModel()
    result = apply_native_context_size(model, SimpleNamespace())
    assert result is None
    assert model.context_size == 32768


def test_assembly_calls_backfill_after_model_creation():
    """接线锁：_assemble_business 必须在建模型后调用回填（防回归丢接线）。"""
    import inspect

    from coapis.agents.native_agent import CoApisAgentNative

    src = inspect.getsource(CoApisAgentNative._assemble_business)
    assert "apply_native_context_size" in src, (
        "_assemble_business 丢失 context_size 回填接线"
    )
    call_at = src.index("apply_native_context_size(")
    create_at = src.index("_create_business_model(agent_config)")
    assert create_at < call_at, "回填必须发生在 _create_business_model 之后"