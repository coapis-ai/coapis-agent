"""as2 迁移棘轮闸门: agentscope v1 专用接面的使用面只许缩短.

背景 (2026-12-01 实测复核, 权威口径见 tech_docs/as2-b0-recheck.md):
    agentscope 2.0.12 + mcp 2.3.0 实测 (容器 as2-lab, 代码挂载 /work):
        · 测试可收集 1259 条 / main 侧 2507 条 -> 84 个测试文件 import 即崩
        · 根因收敛为 8 组 v1 专用接面, 不是此前粗测的 "52 个模块"
        · agentscope 2.0.12 硬要求 mcp>=2.0.0, mcp 必须一起上 2.x
        · 我方对 mcp SDK 的直接引用 (7 个符号) 在 2.3.0 下全部可解析
    84 个测试文件连 import 都过不去. 根因收敛为 8 处 v1 专用接面:

        agentscope.memory / .plan / .session / .token   (模块在 2.0 已删除)
        agentscope.agent._react_agent                    (私有路径消失)
        agentscope.agent.ReActAgent                      (类改名 Agent, 签名全变)
        agentscope.tool.{execute_python_code,view_text_file,write_text_file}
        agentscope.pipeline.stream_printing_messages
        agentscope.message.{ToolUseBlock,ImageBlock,AudioBlock,VideoBlock}
        agentscope.mcp.StatefulClientBase

    B1~B8 的每一步都必须让下面这个清单变短或不变; 变长即回归.
    清单清空 = 迁移完成, 届时连同本文件一起删除.

尺子: 只认 AST 里的真实导入 (module 前缀 + 符号名), 不认文本猜测.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
SERVER = HERE.parent
PRODUCT = SERVER / "coapis"
ALLOWLIST = HERE / "as2_v1_surface_allowlist.json"

# 2.0.12 里确认已消失的 v1 专用接面 (实测: import 必报 ImportError)
GONE_MODULES = {
    "agentscope.memory",
    "agentscope.plan",
    "agentscope.session",
    "agentscope.token",
    "agentscope.agent._react_agent",
}
GONE_NAMES = {
    "agentscope.agent": {"ReActAgent"},
    "agentscope.tool": {"execute_python_code", "view_text_file", "write_text_file"},
    "agentscope.pipeline": {"stream_printing_messages"},
    "agentscope.message": {"ToolUseBlock", "ImageBlock", "AudioBlock", "VideoBlock"},
    "agentscope.mcp": {"StatefulClientBase"},
}


EXEMPT_DIRS = ("coapis/compat/",)  # 适配层的职责就是直连各版本符号, 不计入违规


def _scan(root: Path) -> dict[str, list[str]]:
    """返回 {相对路径: [命中的 v1 接面, ...]}, 相对路径以 server/ 为基准."""
    hits: dict[str, list[str]] = {}
    for path in sorted(root.rglob("*.py")):
        if str(path.relative_to(SERVER)).replace("\\", "/").startswith(EXEMPT_DIRS):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        found: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod in GONE_MODULES:
                    found.add(mod)
                names = GONE_NAMES.get(mod)
                if names:
                    for a in node.names:
                        if a.name in names:
                            found.add(f"{mod}.{a.name}")
            elif isinstance(node, ast.Import):
                for a in node.names:
                    if a.name in GONE_MODULES:
                        found.add(a.name)
        if found:
            hits[str(path.relative_to(SERVER))] = sorted(found)
    return hits


def _load_allowlist() -> dict[str, list[str]]:
    return json.loads(ALLOWLIST.read_text(encoding="utf-8"))


def test_v1_surface_is_subset_of_allowlist():
    """新文件不得引入 v1 专用接面."""
    measured = _scan(PRODUCT)
    allowed = set(_load_allowlist())
    new = sorted(set(measured) - allowed)
    assert not new, (
        "以下文件引入了 agentscope v1 专用接面 (2.0.12 已不存在), 请先迁到 2.0 原生接面: "
        + "; ".join(f"{f}({','.join(measured[f])})" for f in new)
    )


def test_v1_surface_ratchet_only_shrinks():
    """清单只能变短: 每批迁移后必须同步删项, 不允许持平以外变差."""
    allowlist = _load_allowlist()
    measured = _scan(PRODUCT)
    stale = sorted(set(allowlist) - set(measured))
    assert not stale, (
        f"{len(stale)} 个文件已迁完但仍挂在清单里, 请删除以收紧棘轮: {stale}"
    )
    assert len(measured) <= len(allowlist)


def test_allowlist_baseline_is_measured_not_handwritten():
    """基线必须由实测生成, 防止有人手写一个假的'已完成'."""
    measured = _scan(PRODUCT)
    allowlist = _load_allowlist()
    for rel, symbols in allowlist.items():
        if rel in measured:
            assert set(measured[rel]) <= set(symbols), (
                f"{rel} 的接面记录与实际不符: allowlist={sorted(symbols)} measured={measured[rel]}"
            )
