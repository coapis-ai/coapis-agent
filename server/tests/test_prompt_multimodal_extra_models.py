"""回归：agentscope 2.x 废弃 provider.extra_models 后多模态判定不得静默失效。

背景（2026-12-09 实锤）：`_get_active_model_info` 旧写法
`for m in provider.models + provider.extra_models` 在 agentscope>=2.0.11 上
于 for 头抛 AttributeError、被 except 吞掉返回 (None, None)，导致
`get_active_model_supports_multimodal()` 恒 False → 用户图片块被剥 →
附件图片链路"解析失败"。

本测试用假 provider（无 extra_models 属性、models 条目自带
supports_multimodal=True）锁住修复：解析必须命中 model 条目。
"""
from types import SimpleNamespace

import pytest


@pytest.fixture
def fake_manager(monkeypatch):
    """ProviderManager.get_instance 返回假 manager：dashscope + Q3 多模态模型"""
    from coapis.providers.provider_manager import ProviderManager

    model_entry = SimpleNamespace(
        id="Q3",
        supports_multimodal=True,
        multimodal=None,
    )
    provider = SimpleNamespace(models=[model_entry])
    # 关键：provider 没有 extra_models 属性（模拟 agentscope 2.x 真实形态）
    assert not hasattr(provider, "extra_models")

    manager = SimpleNamespace(
        get_active_model=lambda: SimpleNamespace(
            provider_id="dashscope", model="Q3",
        ),
        get_provider=lambda pid: provider if pid == "dashscope" else None,
    )
    monkeypatch.setattr(
        ProviderManager, "get_instance", classmethod(lambda cls: manager),
    )
    return manager


def test_active_model_info_resolves_without_extra_models(fake_manager):
    from coapis.agents.prompt import (
        _get_active_model_info,
        get_active_model_supports_multimodal,
    )

    info, name = _get_active_model_info()
    assert info is not None, "extra_models 缺失不得导致解析失败"
    assert name == "Q3"
    assert info.supports_multimodal is True
    assert get_active_model_supports_multimodal() is True


def test_active_model_info_none_when_model_not_found(fake_manager, monkeypatch):
    """找不到模型条目时仍优雅返回 (None, None)，不抛异常"""
    from coapis.providers.provider_manager import ProviderManager
    from coapis.agents.prompt import _get_active_model_info

    provider = fake_manager.get_provider("dashscope")
    provider.models = []
    info, name = _get_active_model_info()
    assert info is None
    assert name is None