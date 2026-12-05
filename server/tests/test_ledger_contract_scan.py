# -*- coding: utf-8 -*-
"""台账契约扫描：所有 write_ledger(...) 调用点只能传签名里存在的参数。

为什么需要这条测试（2026-11-16 实锤）：
``loop_gates._write_ledger`` 传了签名里不存在的 ``complexity=""``，
``write_ledger`` 抛 TypeError，被调用方 ``except Exception: pass`` 吞掉，
于是"循环闸在岗、台账 0 行"持续数日无人察觉。单测当时用
``fake_write_ledger(**kwargs)`` 兜底，任何参数都收，同样测不出来。

本扫描把"参数名拼错/签名漂移"这一整类静默故障变成显式失败。
"""
from __future__ import annotations

import ast
import inspect
import os

from coapis.decision import ledger_contract

# 扫描根不能用"从包文件往上数几层"推导：镜像里包在 /app/coapis（源码树另在
# /repo/server 且镜像不携带 tests/），层数一错就爬到别处，只剩生产代码那 5 个
# 调用点，闸门会报假失败。这里按身份取根：
#   根1 = 包（coapis/）的上一层 → 工作区是 server/，镜像是 /app/，生产调用点都在里面
#   根2 = 本测试文件所在目录 → 测试调用点（镜像不带 tests/ 时自动缺席，不报错）
_PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(ledger_contract.__file__)))
_SCAN_ROOTS = [os.path.dirname(_PKG_DIR)]
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if os.path.isdir(_TESTS_DIR) and not os.path.realpath(_TESTS_DIR).startswith(
    os.path.realpath(_SCAN_ROOTS[0]) + os.sep
):
    _SCAN_ROOTS.append(_TESTS_DIR)

# 下限只锁生产代码：实测生产调用点 5 处（工作区 server/coapis 与镜像 /app 一致），
# 工作区还扫到 tests/ 时合计 29 处。低于 5 说明根本没扫到包，才是路径推导错了。
_MIN_CALL_SITES = 5


def _iter_scan_files():
    """跨扫描根遍历 .py，按 realpath 去重，返回 (文件路径, 所属根)。"""
    seen = set()
    for base in _SCAN_ROOTS:
        for path in _iter_py_files(base):
            real = os.path.realpath(path)
            if real in seen:
                continue
            seen.add(real)
            yield path, base


def _iter_py_files(root: str):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames if d not in ("__pycache__", "node_modules", ".git")
        ]
        for fn in filenames:
            if fn.endswith(".py"):
                yield os.path.join(dirpath, fn)


def test_write_ledger_signature_is_keyword_only_and_closed():
    """签名必须收口（无 **kwargs），否则本扫描失去意义。"""
    params = inspect.signature(ledger_contract.write_ledger).parameters
    assert not any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    ), "write_ledger 一旦加 **kwargs，调用点错参将重新变成静默故障"


def test_all_write_ledger_call_sites_match_signature():
    valid = set(inspect.signature(ledger_contract.write_ledger).parameters)
    offenders: list[str] = []
    scanned = 0

    for path, base in _iter_scan_files():
        try:
            tree = ast.parse(open(path, encoding="utf-8").read())
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else (
                fn.id if isinstance(fn, ast.Name) else ""
            )
            if name != "write_ledger":
                continue
            scanned += 1
            rel = os.path.relpath(path, base)
            for kw in node.keywords:
                if kw.arg is None:
                    continue  # **dict 展开：交给运行时 bind 校验
                if kw.arg not in valid:
                    offenders.append(
                        "%s:%d 未知参数 %s=（write_ledger 不支持）"
                        % (rel, node.lineno, kw.arg)
                    )

    assert scanned >= _MIN_CALL_SITES, "扫描到的调用点过少（%d），可能路径推导错了" % scanned
    assert not offenders, "write_ledger 调用点存在签名外参数：\n" + "\n".join(
        offenders
    )
