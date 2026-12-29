# -*- coding: utf-8 -*-
# B7 Stage2 阶段1（2026-12-25）：模型定义已迁往中立的 ``coapis/plan/models.py``
# —— 原生 Task 底座（tasks_adapter）、前端计划卡契约、runner 广播链都消费
# 那套模型，不应再依赖 v1 隔离区。本文件现仅做 re-export，供 ``_v1_impl``
# 内部消费方（v1_plan_notebook / v1_plan_storage / v1_in_memory_storage）
# 保持原 import 路径不变；B7 Stage2 阶段6 全隔离区归档时随之删除。
#
# 注意：全链路（含 compat/plan.py 出口）拿到的 Plan/SubTask 都是
# ``coapis.plan.models`` 里的同一批类对象，pydantic 类型身份不分裂。
"""The models used in the plan module. (re-export shim → coapis.plan.models)"""
from coapis.plan.models import Plan, SubTask  # noqa: F401

__all__ = ["Plan", "SubTask"]