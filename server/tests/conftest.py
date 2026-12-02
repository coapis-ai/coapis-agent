# -*- coding: utf-8 -*-
"""测试期 CWD 污染哨兵。

背景：``sqlite3.connect(path)`` 的默认语义是「文件不存在就建一个 0 字节库」。
测试若把相对路径交给它，就会在**进程 CWD**（开发机上是仓库根，生产容器里是
数据根）留下孤儿 ``*.db``。这类文件既不会被清理，也会让下一次启动/探测
「看起来又误建了」。

本 fixture 不阻止创建（不改 CWD，避免影响依赖相对路径的用例），而是：
每个用例结束后比对 CWD 下的 ``*.db`` 集合，**新增即失败**，并把新增文件
搬到该用例的 ``tmp_path`` 里，避免污染在多次运行间累积。
"""
from __future__ import annotations

import shutil
from pathlib import Path

# 运行时 import coapis 会装载 agentscope 兼容层(把 v1 的 Toolkit/Msg/plan 等接面
# 补回来)。测试里大量用例直接用这些 v1 接面, 所以测试环境必须和运行时一样装载
# 一次; 否则单独跑某个测试文件会假红 —— 全量跑时又常被"别的用例先 import 了
# coapis"这种偶然顺序掩盖。
import coapis  # noqa: E402,F401

import pytest


def _cwd_dbs() -> dict[str, Path]:
    cwd = Path.cwd()
    return {p.name: p for p in cwd.glob("*.db")}


@pytest.fixture(autouse=True)
def cwd_db_pollution_guard(tmp_path: Path) -> None:
    """用例期间在 CWD 新建的 ``*.db`` 视为缺陷，立即失败并移出 CWD。"""
    before = _cwd_dbs()
    yield
    new = {k: v for k, v in _cwd_dbs().items() if k not in before}
    if not new:
        return
    dump = tmp_path / "cwd_db_pollution"
    dump.mkdir(parents=True, exist_ok=True)
    moved = []
    for name, path in sorted(new.items()):
        target = dump / name
        try:
            shutil.move(str(path), str(target))
            moved.append(f"{name} -> {target}")
        except OSError as exc:  # CWD 只读挂载时搬不动，如实报告
            moved.append(f"{name} (CWD={path.parent}，搬移失败: {exc})")
    pytest.fail(
        "测试在进程 CWD 里创建了 SQLite 库（sqlite3.connect 对不存在的文件会"
        "静默建 0 字节库）：\n  "
        + "\n  ".join(moved)
        + f"\nCWD={Path.cwd()}\n"
        "修法：测试用 tmp_path 拼绝对路径；诊断脚本用 scripts/_probe_db.connect_ro。"
    )


@pytest.fixture(autouse=True, name="legacy_self_approval_keeps_old_locks")
def _legacy_self_approval_keeps_old_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    """既有审批测试锁的是"属主可以自批"这条 D7 之前的现状。

    D7（方案 §13）拍板**禁止自批**，默认态已翻转为 ``forbid``。这些既有
    锁的真正对象是身份边界与越权拒绝，继续在 ``allow`` 态下测它们 ——
    回退态本身也是产品承诺之一。

    D7 新行为由 ``server/tests/contract/test_contract_approvals.py`` 里的
    ``test_self_approval_is_forbidden_by_default`` 与
    ``test_admin_override_is_traced`` 显式锁住。
    """

    monkeypatch.setenv("COAPIS_APPROVAL_SELF_APPROVAL", "allow")
