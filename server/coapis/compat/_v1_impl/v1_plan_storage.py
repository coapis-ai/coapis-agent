# -*- coding: utf-8 -*-
# 内迁自 agentscope 1.x 的 plan 实现（as2 升级，细则 D1/B5c）。
# 2.x 删掉了 agentscope.plan 整个命名空间，而我方 plan 子系统
# （coapis/plan/lifecycle.py 1249 行 + 前端计划卡）完全依赖 PlanNotebook/Plan/SubTask
# 语义，故由我方接管维护。除 import 路径外与 1.x 行为等价。
"""The base class for plan storage."""
from abc import abstractmethod

from .v1_state_module import StateModule
from .v1_plan_model import Plan


class PlanStorageBase(StateModule):
    """The base class for plan storage."""

    @abstractmethod
    async def add_plan(self, plan: Plan) -> None:
        """Add a plan to the storage."""

    @abstractmethod
    async def delete_plan(self, plan_id: str) -> None:
        """Delete a plan from the storage."""

    @abstractmethod
    async def get_plans(self) -> list[Plan]:
        """Get all plans from the storage."""

    @abstractmethod
    async def get_plan(self, plan_id: str) -> Plan | None:
        """Get a plan by its ID."""
