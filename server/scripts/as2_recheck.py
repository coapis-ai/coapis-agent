"""as2 尺子：在当前 agentscope 环境下实测「文件级导入」与「compat 符号出口」两把尺。

用法（两套环境都要跑，产出 JSON 供对账）：
  # v1 参考环境
  cd server && ../.venv-test/bin/python scripts/as2_recheck.py --label v1
  # 2.x 靶场（容器内）
  cd /work/server && python scripts/as2_recheck.py --label v2

产出：tmp/as2-recheck/<label>.json + 控制台摘要。
退出码：0 总是（本尺只测量不判定；判定在 tests/test_as2_import_gate.py 与对账脚本）。
"""
from __future__ import annotations

import argparse
import ast
import importlib
import json
import pathlib
import sys
import traceback
from collections import Counter

SERVER = pathlib.Path(__file__).resolve().parents[1]
REPO = SERVER.parent
AFFECTED_DOC = REPO / "tech_docs" / "as2-affected-files.md"
COMPAT_INIT = SERVER / "coapis" / "compat" / "__init__.py"
OUTDIR = REPO / "tmp" / "as2-recheck"


def _affected_files() -> list[str]:
    """从受影响文件清单表格里解析 server 相对路径（形如 coapis/xxx/yyy.py）。"""
    if not AFFECTED_DOC.exists():
        return []
    out: list[str] = []
    for line in AFFECTED_DOC.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not line.strip().startswith("|"):
            continue
        for cell in [c.strip().strip("`") for c in line.split("|")]:
            if cell.endswith(".py") and cell.startswith("coapis/") and "/" in cell:
                if cell not in out:
                    out.append(cell)
    return out


def _module_of(rel_path: str) -> str:
    parts = rel_path[:-3].split("/")  # 去掉 .py
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def check_files(files: list[str]) -> list[dict]:
    rows = []
    for rel in files:
        mod = _module_of(rel)
        try:
            importlib.import_module(mod)
            rows.append({"file": rel, "module": mod, "status": "OK", "error": ""})
        except Exception as exc:  # noqa: BLE001
            rows.append({
                "file": rel,
                "module": mod,
                "status": "BROKEN",
                "error": f"{type(exc).__name__}: {exc}".splitlines()[0][:200],
            })
    return rows


def _compat_exports() -> list[str]:
    """compat/__init__.py 顶层 import 的名字 = 我们承诺的 v1 接面出口。"""
    tree = ast.parse(COMPAT_INIT.read_text(encoding="utf-8"))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    continue
                names.append(alias.asname or alias.name)
    # 去重保序
    seen: set[str] = set()
    out: list[str] = []
    for n in names:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def check_symbols() -> list[dict]:
    try:
        compat = importlib.import_module("coapis.compat")
    except Exception as exc:  # noqa: BLE001
        return [{"symbol": "<coapis.compat>", "status": "BROKEN",
                 "error": f"{type(exc).__name__}: {exc}".splitlines()[0][:200]}]
    rows = []
    for name in _compat_exports():
        ok = hasattr(compat, name)
        rows.append({"symbol": name, "status": "OK" if ok else "MISSING",
                     "error": "" if ok else "compat 未导出"})
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="cur")
    args = ap.parse_args()

    import agentscope

    files = _affected_files()
    file_rows = check_files(files)
    sym_rows = check_symbols()

    fc = Counter(r["status"] for r in file_rows)
    sc = Counter(r["status"] for r in sym_rows)
    result = {
        "label": args.label,
        "python": sys.version.split()[0],
        "agentscope": getattr(agentscope, "__version__", "?"),
        "files": {"total": len(file_rows), **dict(fc)},
        "symbols": {"total": len(sym_rows), **dict(sc)},
        "file_rows": file_rows,
        "symbol_rows": sym_rows,
    }

    OUTDIR.mkdir(parents=True, exist_ok=True)
    out = OUTDIR / f"{args.label}.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"[as2-recheck] label={args.label} agentscope={result['agentscope']} py={result['python']}")
    print(f"  文件尺: total={len(file_rows)} {dict(fc)}")
    print(f"  符号尺: total={len(sym_rows)} {dict(sc)}")
    print("  失败文件 Top:")
    for r in [r for r in file_rows if r["status"] != "OK"][:25]:
        print(f"    {r['file']}: {r['error']}")
    missing = [r["symbol"] for r in sym_rows if r["status"] != "OK"]
    if missing:
        print("  缺失符号:", ", ".join(missing[:30]))
    print(f"  写入: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
