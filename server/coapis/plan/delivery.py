# -*- coding: utf-8 -*-
"""工具软失败签名与交付新鲜度校验（B7 stage1，2026-12-25 迁自 react_agent）。

从 ``coapis/agents/react_agent.py``（v1 专属模块，B7 stage2 归档）原样搬出：
native 轨 acting_middleware 与 v1 共用这组纯规则判据——不依赖决策模型/网络，
可单测（2026-12-18 拍板）。字节级搬移，仅适配一处相对导入。
"""

from __future__ import annotations

import re as _re

# 工具"软失败"签名：工具正常返回、但内容是错误文本。
# _wrap_tool_for_fault_tolerance 会把异常吞成 "[Tool Error] ..." 后正常返回，
# 因此 _acting 的 except 分支永远抓不到，台账 success 恒真（实测真实失败
# 12.1%，台账只记 1.7%）。
#
# 分两档以免误判正常输出：
#   前缀档 —— 错误文本必然在开头（读日志/读代码时正文里出现同名字样不算失败）
#   包含档 —— agentscope/工具特有的错误句式，正常输出里几乎不会出现
_SOFT_FAILURE_PREFIXES: tuple[tuple[str, str], ...] = (
    ("[Tool Error]", "tool_exception"),
    ("Traceback (most recent call last)", "traceback"),
    ("Error:", "error_text"),
)

_SOFT_FAILURE_NEEDLES: tuple[tuple[str, str], ...] = (
    ("The current plan is None", "no_active_plan"),
    ("Invalid subtask_idx", "bad_subtask_idx"),
    ("not found in the plan", "bad_subtask_idx"),
    ("got an unexpected keyword argument", "bad_tool_arguments"),
    ("missing 1 required positional argument", "bad_tool_arguments"),
    ("所有搜索后端均无结果", "no_search_backend"),
    ("Tool execution failed", "tool_execution_failed"),
)

def _detect_soft_failure(text: str) -> str | None:
    """命中返回失败原因码，未命中返回 None。"""
    if not text:
        return None
    head = text.lstrip()
    for needle, code in _SOFT_FAILURE_PREFIXES:
        if head.startswith(needle):
            return code
    window = text[:400]
    for needle, code in _SOFT_FAILURE_NEEDLES:
        if needle in window:
            return code
    return None

# ── P0-2/P0-3 纯规则辅助（2026-12-18 拍板）：不依赖决策模型/网络，可单测 ──
_DELIVERABLE_EXT_RE = _re.compile(
    r"[\w一-鿿./-]*[.](?:xlsx|xls|docx|doc|pdf|pptx|ppt|csv|zip)",
    _re.IGNORECASE,
)

def _verify_delivery_freshness(outcome: str, workspace, cutoff) -> list:
    """P0-2：校验 outcome 引用的交付文件是否本会话真实产出。

    返回违规说明列表（空列表=通过）。两条判据：引用路径不存在/不在工作区
    → 违规；文件存在但 mtime 早于本会话 cutoff（最早计划创建时间）→ 违规
    （引用旧文件不算交付）。
    """
    if cutoff is None or not outcome:
        return []
    from datetime import datetime as _dt
    from pathlib import Path as _P

    from ..agents.context.reference_collector import _normalize_file_path

    if isinstance(cutoff, (int, float)):  # 测试/调用方给 epoch 秒也兼容
        cutoff = _dt.fromtimestamp(float(cutoff))

    ws = _P(str(workspace))
    viols: list = []
    seen = set()
    for m in _DELIVERABLE_EXT_RE.finditer(outcome):
        tok = m.group(0)
        if tok in seen:
            continue
        seen.add(tok)
        rel = _normalize_file_path(tok, ws)
        if not rel:
            viols.append("引用的文件不存在或不在工作区内: %s" % tok)
            continue
        try:
            mt = _dt.fromtimestamp((ws / rel).stat().st_mtime)
        except Exception:  # noqa: BLE001
            viols.append("引用的文件无法读取: %s" % rel)
            continue
        if mt < cutoff:
            viols.append(
                "引用的文件不是本会话产出: %s (mtime=%s)"
                % (rel, mt.isoformat(timespec="seconds"))
            )
    return viols
