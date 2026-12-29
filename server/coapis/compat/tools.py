"""agentscope 2.x 函数式工具兼容层.

2.x 把 v1 的三个函数式工具换成了类式工具（``Bash``/``Read``/``Write``/``Edit``…），
``execute_python_code`` / ``view_text_file`` / ``write_text_file`` 这三个名字不再存在。

策略：**v1 透传真品；v2 用 vendoring 的 v1 实现**（见 ``_v1_impl/``）。
不自行重写语义 —— v1 实现自带若干细节行为（例如 ``ranges`` 遇到不存在的文件时
会忽略 ranges 且**不写盘**却返回成功），自己复刻极易产生静默分歧。
"""
from __future__ import annotations

from typing import Any

from .agentscope_v2 import V2

__all__ = ["execute_python_code", "view_text_file", "write_text_file"]

if V2:  # pragma: no cover - 由 as2-lab 容器覆盖
    from ._v1_impl.v1_python_code import execute_python_code
    from ._v1_impl.v1_view_text_file import view_text_file
    from ._v1_impl.v1_write_text_file import write_text_file
else:  # pragma: no cover - v1 分支: 透传真品
    from agentscope.tool import (  # type: ignore
        execute_python_code,
        view_text_file,
        write_text_file,
    )


def get_default_func_tools() -> list[Any]:
    """v1 ``agentscope.tool`` 提供的默认函数式工具集合。"""
    return [execute_python_code, view_text_file, write_text_file]
