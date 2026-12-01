# -*- coding: utf-8 -*-
"""StateModule 承接件（agentscope 2.x 已删 ``agentscope.module``）。

真现在 ``_v1_impl/v1_state_module.py``（纯 Python、不依赖 agentscope，v1/v2
两侧都可用），本文件只做稳定入口转发，避免移植文件依赖内迁文件的私有名。
"""
from __future__ import annotations

from .v1_state_module import StateModule

__all__ = ["StateModule"]
