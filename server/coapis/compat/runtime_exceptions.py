# -*- coding: utf-8 -*-
"""agentscope_runtime 异常树的唯一入口（B1：去 runtime 硬依赖）。

背景（实测 2026-12-02）
------------
把 ``agentscope_runtime`` 挡掉之后，105 个测试文件在 collection 阶段就挂，
根节点只有一个 ``coapis/exceptions.py``：业务侧 13 个异常符号全部从这里
出去。runtime 已经停更、还钉着 agentscope 1.x，这条链子不能一直挂在业务
代码里。

做法
----
``coapis/compat/_vendor/runtime_exception.py`` 里有一份上游异常定义的
原样搬运。本模块按运行环境挑一份生效：

* runtime 在 → 用 runtime 的类；
* runtime 不在 → 用搬运进来的那份。

任一时刻**只有一个类对象在生效**，所以"runtime 抛出的实例"和"我们抛出的
实例"天然共用同一条 isinstance 链——不需要双继承。双继承反而让两种来源的
实例混进同一 MRO，出异常时更难判断是谁抛的。

后续 B1 收尾：业务侧 ``from coapis.compat.runtime_exceptions
import X`` 全部改指本模块，``agentscope_runtime`` 只留 compat 这一处触点。
"""

from __future__ import annotations

from typing import Final

from coapis.compat._vendor.runtime_exception import (
    AgentException as _V_AgentException,
)
from coapis.compat._vendor.runtime_exception import (
    AgentRuntimeErrorException as _V_AgentRuntimeErrorException,
)
from coapis.compat._vendor.runtime_exception import (
    AppBaseException as _V_AppBaseException,
)
from coapis.compat._vendor.runtime_exception import (
    ConfigurationException as _V_ConfigurationException,
)
from coapis.compat._vendor.runtime_exception import (
    ExternalServiceException as _V_ExternalServiceException,
)
from coapis.compat._vendor.runtime_exception import (
    ModelContextLengthExceededException as _V_ModelContextLengthExceededException,
)
from coapis.compat._vendor.runtime_exception import (
    ModelExecutionException as _V_ModelExecutionException,
)
from coapis.compat._vendor.runtime_exception import (
    ModelNotFoundException as _V_ModelNotFoundException,
)
from coapis.compat._vendor.runtime_exception import (
    ModelQuotaExceededException as _V_ModelQuotaExceededException,
)
from coapis.compat._vendor.runtime_exception import (
    ModelTimeoutException as _V_ModelTimeoutException,
)
from coapis.compat._vendor.runtime_exception import (
    RateLimitExceededException as _V_RateLimitExceededException,
)
from coapis.compat._vendor.runtime_exception import (
    UnauthorizedModelAccessException as _V_UnauthorizedModelAccessException,
)
from coapis.compat._vendor.runtime_exception import (
    UnknownAgentException as _V_UnknownAgentException,
)

# 上游名字 -> 兜底类。业务侧要哪个就从本模块 import 哪个。
_VENDORED: Final = {
    "AgentException": _V_AgentException,
    "AgentRuntimeErrorException": _V_AgentRuntimeErrorException,
    "AppBaseException": _V_AppBaseException,
    "ConfigurationException": _V_ConfigurationException,
    "ExternalServiceException": _V_ExternalServiceException,
    "ModelContextLengthExceededException": _V_ModelContextLengthExceededException,
    "ModelExecutionException": _V_ModelExecutionException,
    "ModelNotFoundException": _V_ModelNotFoundException,
    "ModelQuotaExceededException": _V_ModelQuotaExceededException,
    "ModelTimeoutException": _V_ModelTimeoutException,
    "RateLimitExceededException": _V_RateLimitExceededException,
    "UnauthorizedModelAccessException": _V_UnauthorizedModelAccessException,
    "UnknownAgentException": _V_UnknownAgentException,
}

_runtime_module = None
try:  # pragma: no cover - 取决于环境里装没装 runtime
    from agentscope_runtime.engine.schemas import (  # type: ignore
        exception as _runtime_module,
    )
except Exception:  # ImportError，或 runtime 自身导入失败
    _runtime_module = None


def _pick(name: str):
    """挑一个生效类：runtime 有就用它，没有用搬运的那份。"""
    if _runtime_module is not None:
        cls = getattr(_runtime_module, name, None)
        if cls is not None:
            return cls
    return _VENDORED[name]


HAVE_RUNTIME: Final = _runtime_module is not None

AgentException = _pick("AgentException")
AgentRuntimeErrorException = _pick("AgentRuntimeErrorException")
AppBaseException = _pick("AppBaseException")
ConfigurationException = _pick("ConfigurationException")
ExternalServiceException = _pick("ExternalServiceException")
ModelContextLengthExceededException = _pick("ModelContextLengthExceededException")
ModelExecutionException = _pick("ModelExecutionException")
ModelNotFoundException = _pick("ModelNotFoundException")
ModelQuotaExceededException = _pick("ModelQuotaExceededException")
ModelTimeoutException = _pick("ModelTimeoutException")
RateLimitExceededException = _pick("RateLimitExceededException")
UnauthorizedModelAccessException = _pick("UnauthorizedModelAccessException")
UnknownAgentException = _pick("UnknownAgentException")

__all__ = [
    "HAVE_RUNTIME",
    "AgentException",
    "AgentRuntimeErrorException",
    "AppBaseException",
    "ConfigurationException",
    "ExternalServiceException",
    "ModelContextLengthExceededException",
    "ModelExecutionException",
    "ModelNotFoundException",
    "ModelQuotaExceededException",
    "ModelTimeoutException",
    "RateLimitExceededException",
    "UnauthorizedModelAccessException",
    "UnknownAgentException",
]
