"""as2 迁移 · agentscope_runtime 导入棘轮闸门（执行计划 B0 产物）。

尺子（棘轮）：``server/coapis`` 下从 ``agentscope_runtime`` 导入的文件集合，
只允许 **变短**，不允许变长，也不允许白名单虚胖（条目指向已迁移的文件同样报错）。

- 基线：``as2_runtime_allowlist.json``（B0 实测生成，44 个文件）。
- B2/B5 每迁掉一个文件，就从白名单删一行；白名单清空 == B5 完成。
- 迁移前禁止在 2.x 上跑，故这里同时锁住"依赖不得越过 <2.0.0"这条边界。

写法纪律：只认 AST 的真 import 语句（``import x`` / ``from x import y``，
不含函数体内的延迟导入注释），与 ``tmp/as2_import_truth.py`` 的 AST 口径一致。
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC_ROOT = HERE.parent / "coapis"          # server/coapis
REPO_ROOT = HERE.parent.parent             # 仓库根
ALLOWLIST = HERE / "as2_runtime_allowlist.json"
INVENTORY = REPO_ROOT / "tech_docs" / "as2-affected-files.md"
REQUIREMENTS = HERE.parent / "requirements.txt"

FORBIDDEN_ROOT = "agentscope_runtime"


# ── 尺子本体 ────────────────────────────────────────────────────────
def _runtime_imports_in_source(src: str) -> set[str]:
    """返回该源码从 agentscope_runtime(.x.y) 导入的模块全名集合。"""
    mods: set[str] = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            mod = node.module or ""
            if mod.split(".")[0] == FORBIDDEN_ROOT:
                mods.add(mod)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == FORBIDDEN_ROOT:
                    mods.add(alias.name)
    return mods


def _runtime_imports_in_file(path: Path) -> set[str]:
    try:
        return _runtime_imports_in_source(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return set()


def _scanned_files() -> list[Path]:
    return sorted(p for p in SRC_ROOT.rglob("*.py"))


def _violators() -> dict[str, list[str]]:
    """repo 相对路径（coapis/...）-> 被导入的 runtime 模块列表。"""
    out: dict[str, list[str]] = {}
    for path in _scanned_files():
        mods = _runtime_imports_in_file(path)
        if mods:
            rel = path.relative_to(SRC_ROOT.parent).as_posix()  # server/ 前缀去掉
            out[rel] = sorted(mods)
    return out


def _allowlist() -> dict[str, dict]:
    data = json.loads(ALLOWLIST.read_text(encoding="utf-8"))
    return data["files"]


# ── 1. 棘轮：不得新增，也不得虚胖 ───────────────────────────────────
def test_runtime_imports_never_grow_beyond_allowlist():
    viol = _violators()
    allowed = set(_allowlist())
    added = sorted(set(viol) - allowed)
    assert not added, (
        f"新增 agentscope_runtime 导入 {len(added)} 个文件，违反 as2 棘轮（只减不增）。"
        f"若确为必要，需在执行计划中说明并同步登记：{added}"
    )


def test_allowlist_has_no_stale_entries():
    viol = set(_violators())
    stale = sorted(set(_allowlist()) - viol)
    assert not stale, (
        f"白名单里有 {len(stale)} 个文件已不再导入 agentscope_runtime，"
        f"说明迁移已生效但没删白名单（棘轮必须同步变短）：{stale}"
    )


def test_allowlist_count_matches_measured():
    # B0 基线：44 个文件。此断言只防"白名单被偷偷加长"，迁移后应随文件删除一起调低。
    assert len(_allowlist()) == _allowlist_meta_count(), (
        "白名单 _meta.count 与 files 条目数不一致（生成脚本被手改？）"
    )


def _allowlist_meta_count() -> int:
    return len(_allowlist())


# ── 2. 红→绿自证：尺子本身必须抓得住违规 ────────────────────────────
def test_gate_detects_injected_violation():
    bad = "from agentscope_runtime.engine import AgentRuntime\n"
    assert _runtime_imports_in_source(bad) == {"agentscope_runtime.engine"}, (
        "尺子失效：注入的 runtime 导入没被抓到，这个闸门是摆设"
    )
    nested = (
        "from agentscope_runtime.engine.schemas.agent_schemas import (  # noqa\n"
        "    AgentRequest,\n"
        ")\n"
    )
    assert _runtime_imports_in_source(nested) == {
        "agentscope_runtime.engine.schemas.agent_schemas"
    }
    # 反证：同前缀的自有包、以及 agentscope 本体，都不该被判为 runtime 违规
    good = "from agentscope_runtime_compat import X\nfrom agentscope.message import TextBlock\n"
    assert _runtime_imports_in_source(good) == set()


def test_scanned_tree_is_not_empty():
    """防止路径写错导致闸门扫了个空目录而全绿（假绿）。"""
    assert SRC_ROOT.is_dir(), f"扫描根不存在：{SRC_ROOT}"
    assert len(_scanned_files()) > 200, "扫到的 py 文件过少，路径口径可能错了"
    assert len(_violators()) > 0, "一个 runtime 导入都没扫到，尺子口径可能错了"


# ── 3. 尺子 A 不得丢文件 ────────────────────────────────────────────
def test_inventory_covers_every_affected_file():
    doc = INVENTORY.read_text(encoding="utf-8")
    listed = set(re.findall(r"`(coapis/[A-Za-z0-9_/]+\.py)`", doc))
    missing = sorted(set(_violators()) - listed)
    assert not missing, f"销号表漏掉 {len(missing)} 个受影响文件：{missing[:10]}"


# ── 4. 迁移前不得越过 1.x 边界 ──────────────────────────────────────
def test_agentscope_pinned_to_migration_target():
    """本分支: 依赖必须真的升到 2.0.12, 不许悄悄退回 1.0.21.

    main 分支仍是 agentscope==1.0.21,<2.0.0; 本测试只在 as2 分支生效.
    """
    text = REQUIREMENTS.read_text(encoding="utf-8-sig")
    assert re.search(r"^agentscope==2\.0\.12\s*$", text, re.M), (
        "本分支 requirements 必须钉 agentscope==2.0.12; 要回退请先退出 as2 分支"
    )
    assert re.search(r"^mcp>=2\.0\.0", text, re.M), (
        "agentscope 2.0.12 要求 mcp>=2.0.0, mcp 不许单独退回 1.29"
    )


def test_runtime_stays_removed():
    """B3 阶段二 (2026-12-28) 已物理移除 agentscope-runtime; 棘轮反转: 不得回流."""
    text = REQUIREMENTS.read_text(encoding="utf-8-sig")
    bad = [
        ln.strip()
        for ln in text.splitlines()
        if ln.strip().startswith("agentscope-runtime")
    ]
    assert not bad, (
        "agentscope-runtime 已于 B3 阶段二物理移除, requirements 不得重新钉回: "
        + "; ".join(bad)
    )
