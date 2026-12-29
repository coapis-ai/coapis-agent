# -*- coding: utf-8 -*-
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

"""Simplified plan mode for CoApis."""

# 注意：这里不能急切 ``from .hints import ...``。hints.py 在模块级回头导入
# coapis.compat.plan（取 DefaultPlanToHint 作 SimplePlanToHint 基类），而
# compat.plan 的 v2 分支又导入 coapis.plan.models、反过来拉起本 __init__。
# 急切导入即成环：compat.plan（未载完）→ coapis.plan.models → 本 __init__ →
# hints → 回头 compat.plan，此时 DefaultPlanToHint 尚未赋值 → hints 把
# ImportError 吞掉 → _HAS_DEFAULT_HINT=False → SimplePlanToHint 退化成 None
# （2026-12-25 test_plan_cross_turn 实锤）。改用文件末尾的 PEP 562 惰性
# __getattr__：仅在有人访问包级符号时才真正导入 hints，彼时 compat.plan 已
# 加载完毕。（实测无任何代码从包级导这些符号、一律走 coapis.plan.hints
# 子模块；__getattr__ 只为保留公共 API 与 ``import *`` 语义。）

__all__ = [
    "SimplePlanToHint",
    "set_plan_gate",
    "check_plan_tool_gate",
    "should_skip_auto_continue",
]


def __getattr__(name: str):
    """PEP 562 惰性加载：访问包级符号时才导入 hints。"""
    if name in __all__:
        from . import hints

        return getattr(hints, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")