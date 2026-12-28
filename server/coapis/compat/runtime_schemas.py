# -*- coding: utf-8 -*-
"""agentscope_runtime wire 协议模型唯一入口（B3 阶段一：schemas 层去 runtime）。

背景（实测 2026-12-27）
----------------------
``agentscope-runtime`` 是钉死在 agentscope 1.x 时代的停更运行时，但全仓 26 个
文件用它的 ``engine.schemas.agent_schemas`` wire 协议模型（AgentRequest /
Message / Event / RunStatus / TextContent ...）做频道、runner 与 CLI 的消息契约。
直接删包会全线崩，故按 B1 ``runtime_exceptions.py`` 的同款模式收口到本模块：

* runtime 在装 → 重导出 runtime 的类对象（**零行为变更**，``is`` 同一）；
* runtime 移除 → 重导出 ``_vendor/agent_schemas.py`` 的原样搬运份。

任一时刻只有一套类对象生效，业务代码与 runtime 内部边界（AgentApp/Runner 的
传参、isinstance、pydantic 校验）永远共享同一套类，不会分裂。

纪律
----
- 业务代码一律 ``from coapis.compat.runtime_schemas import X``，
  禁止直连 ``agentscope_runtime.engine.schemas``（as2 棘轮闸门
  ``tests/test_as2_import_gate.py`` 跟踪，白名单只减不增）。
- B3 阶段二移除 runtime 包后，本模块自动切到 vendored 份，业务代码零改动。
"""
from __future__ import annotations

from typing import Final

_RUNTIME_IMPL = None
try:  # pragma: no cover - 取决于环境里装没装 runtime
    from agentscope_runtime.engine.schemas import agent_schemas as _RUNTIME_IMPL
except Exception:  # ImportError，或 runtime 自身导入失败
    _RUNTIME_IMPL = None

if _RUNTIME_IMPL is None:
    from coapis.compat._vendor import agent_schemas as _RUNTIME_IMPL

_IMPL: Final = _RUNTIME_IMPL

#: 当前生效的是否为 vendored 搬运份（观测/测试用；runtime 移除后恒 True）
USING_VENDORED: Final[bool] = _IMPL.__name__.startswith("coapis")

# 重导出全部公开名（dir 遍历保证完备、零维护；漏网名由下方 __getattr__ 兜底）
for _name in dir(_IMPL):
    if not _name.startswith("_"):
        globals()[_name] = getattr(_IMPL, _name)


def __getattr__(name: str):  # PEP 562 fallback
    """显式拷贝之外的名字（含私有名）一律转发给生效实现。"""
    return getattr(_IMPL, name)
