"""agentscope 2.x ChatModel 构造参数适配层。

1.x 的模型构造入参：
    OpenAIChatModel  ->  model_name / api_key / generate_kwargs / client_kwargs
    ChatModelBase    ->  model_name / stream

2.x 的模型构造入参：
    OpenAIChatModel  ->  credential / model / parameters / stream /
                          client_kwargs / extra_body
    ChatModelBase    ->  credential / model / parameters / stream

本模块把 1.x 风格的入参翻成 2.x，供 OpenAIChatModelCompat 与各类
ChatModelBase 包装器复用；1.x 特有、2.x 不认识的参数（如
stream_tool_parsing）在这里静默丢弃，避免冒到 TypeError。

规则：
- ``model_name`` → ``model``
- ``api_key`` / ``client_kwargs[base_url|organization]`` → ``OpenAICredential``
  （base_url 必须从 client_kwargs 摘走，否则 2.x 建 client 时与
  credential 里的 base_url 撞成重复关键字参数）
- ``generate_kwargs`` 里能对上 ``Parameters`` 字段的进 ``parameters``，
  其余进 ``extra_body``（保持 1.x 原样透传给 OpenAI SDK 的语义）
- 1.x 独有参数（``stream_tool_parsing``）丢弃
"""

from __future__ import annotations

import inspect
import os
from typing import Any

from coapis.compat.agentscope_v2 import V2

# 1.x 有、2.x 签名里没有的参数：静默吞掉，不能让它冒到 TypeError
_V1_ONLY_KWARGS = ("stream_tool_parsing",)


def _credential_class():
    from agentscope.credential import OpenAICredential

    return OpenAICredential


def _parameters_class():
    from agentscope.model import OpenAIChatModel

    return OpenAIChatModel.Parameters


def build_credential(
    api_key: str | None = None,
    base_url: str | None = None,
    organization: str | None = None,
) -> Any:
    """2.x 必填 credential；1.x 允许 api_key=None，这里用环境变量兜底。"""
    cls = _credential_class()
    if api_key is None:
        api_key = os.environ.get("OPENAI_API_KEY") or "EMPTY"
    return cls(api_key=api_key, base_url=base_url, organization=organization)


def split_generate_kwargs(
    generate_kwargs: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """把 1.x 的 ``generate_kwargs`` 拆成 (Parameters 字段, extra_body 字段)。"""
    fields = set(getattr(_parameters_class(), "model_fields", {}) or {})
    params: dict[str, Any] = {}
    extra: dict[str, Any] = {}
    for key, value in (generate_kwargs or {}).items():
        if key in fields:
            params[key] = value
        else:
            extra[key] = value
    return params, extra


def v1_openai_init_to_v2(args: tuple, kwargs: dict) -> tuple[tuple, dict]:
    """1.x 风格的 ``OpenAIChatModel`` 构造参数 → 2.x。

    已是 2.x 形态（带 credential 或 model）时原样放行。
    1.x 运行环境（``V2 is False``）下也原样放行——本模块只翻译接面，
    不改变 1.x 的既有语义。
    """
    if not V2:
        return args, kwargs
    if "credential" in kwargs or "model" in kwargs:
        return args, kwargs

    kwargs = dict(kwargs)
    args = list(args)

    model_name = kwargs.pop("model_name", None)
    if model_name is None and args:
        # 1.x 第一个位置参数就是 model_name
        model_name = args.pop(0)

    api_key = kwargs.pop("api_key", None)
    base_url = kwargs.pop("base_url", None)
    organization = kwargs.pop("organization", None)

    client_kwargs = dict(kwargs.pop("client_kwargs", None) or {})
    base_url = base_url or client_kwargs.pop("base_url", None)
    organization = organization or client_kwargs.pop("organization", None)

    generate_kwargs = kwargs.pop("generate_kwargs", None) or {}
    param_fields, extra = split_generate_kwargs(generate_kwargs)
    parameters = kwargs.pop("parameters", None)
    if parameters is None and param_fields:
        parameters = _parameters_class()(**param_fields)

    extra_body = dict(kwargs.pop("extra_body", None) or {})
    extra_body.update(extra)

    for dead in _V1_ONLY_KWARGS:
        kwargs.pop(dead, None)

    allowed = set(inspect.signature(_model_class()).parameters) - {"self"}
    out: dict[str, Any] = {
        "credential": build_credential(api_key, base_url, organization),
        "model": model_name,
        "parameters": parameters,
    }
    if client_kwargs:
        out["client_kwargs"] = client_kwargs
    if extra_body:
        out["extra_body"] = extra_body
    for key, value in kwargs.items():
        if key in allowed:
            out[key] = value

    return tuple(args), out


def v1_base_kwargs_to_v2(
    model_name: str,
    stream: bool = True,
    inner: Any = None,
) -> dict[str, Any]:
    """装饰器/包装类调 ``ChatModelBase.__init__`` 时用的 2.x 参数。

    包装层自己不发消息，credential / parameters 尽量沿用被包装模型的，
    拿不到时用占位值兜住 2.x 的必填校验。

    1.x 运行环境（``V2 is False``）下返回 1.x 的原生入参
    （``model_name`` / ``stream``），调用点无需再判版本。
    """
    if not V2:
        return {"model_name": model_name, "stream": stream}
    credential = getattr(inner, "credential", None)
    if credential is None:
        credential = build_credential(None)
    parameters = getattr(inner, "parameters", None)
    if parameters is None:
        parameters = _parameters_class()()
    return {
        "credential": credential,
        "model": model_name,
        "parameters": parameters,
        "stream": stream,
    }


def _model_class():
    from agentscope.model import OpenAIChatModel

    return OpenAIChatModel


__all__ = [
    "build_credential",
    "split_generate_kwargs",
    "v1_base_kwargs_to_v2",
    "v1_openai_init_to_v2",
]
