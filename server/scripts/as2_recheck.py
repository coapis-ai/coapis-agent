"""as2 尺子：在当前 agentscope 环境下实测「文件级导入」与「compat 符号出口」两把尺。

用法（两套环境都要跑，产出 JSON 供对账）：
  # v1 参考环境
  cd server && ../../.venv-test/bin/python scripts/as2_recheck.py --label v1
  # 2.x 靶场（容器内）
  cd /work/server && python scripts/as2_recheck.py --label v2

退出码：0 = 无回归；1 = 出现"基线之外"的新失败（即本迁移引入的回归）。
基线（与迁移无关的环境缺依赖/上游变更）见 coapis/compat/_baseline.py。
"""
from __future__ import annotations

import argparse
import ast
import importlib
import json
import pathlib
import sys
from collections import Counter

SERVER = pathlib.Path(__file__).resolve().parents[1]
REPO = SERVER.parent
AFFECTED_DOC = REPO / "tech_docs" / "as2-affected-files.md"
COMPAT_INIT = SERVER / "coapis" / "compat" / "__init__.py"
OUTDIR = REPO / "tmp" / "as2-recheck"

sys.path.insert(0, str(SERVER))
try:
    from coapis.compat._baseline import BASELINE_V1_IMPORT_ERRORS as BASELINE
except Exception:  # noqa: BLE001 - 基线文件缺失时按空集处理
    BASELINE = set()

#: 可选依赖缺失的特征串：命中即判为基线（与迁移无关），两环境口径一致。
OPTIONAL_DEP_MARKERS = (
    "browser_use",
    "dingtalk_stream",
    "nio",
    "telegram",
    "aibot",
)


def _is_baseline(rel: str, error: str) -> bool:
    if rel in BASELINE:
        return True
    head = error.split(":", 1)[-1]
    return any(m in head for m in OPTIONAL_DEP_MARKERS)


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
    parts = rel_path[:-3].split("/")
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
                "status": "BASELINE" if _is_baseline(rel, f"{type(exc).__name__}: {exc}") else "BROKEN",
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
                if alias.name != "*":
                    names.append(alias.asname or alias.name)
    seen: set[str] = set()
    return [n for n in names if not (n in seen or seen.add(n))]


def check_symbols() -> list[dict]:
    try:
        compat = importlib.import_module("coapis.compat")
    except Exception as exc:  # noqa: BLE001
        return [{"symbol": "<coapis.compat>", "status": "BROKEN",
                 "error": f"{type(exc).__name__}: {exc}".splitlines()[0][:200]}]
    return [
        {"symbol": n, "status": "OK" if hasattr(compat, n) else "MISSING",
         "error": "" if hasattr(compat, n) else "compat 未导出"}
        for n in _compat_exports()
    ]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="cur")
    args = ap.parse_args()

    import agentscope

    file_rows = check_files(_affected_files())
    sym_rows = check_symbols()

    result = {
        "label": args.label,
        "python": sys.version.split()[0],
        "agentscope": getattr(agentscope, "__version__", "?"),
        "files": {"total": len(file_rows),
                  **dict(Counter(r["status"] for r in file_rows))},
        "symbols": {"total": len(sym_rows),
                    **dict(Counter(r["status"] for r in sym_rows))},
        "file_rows": file_rows,
        "symbol_rows": sym_rows,
    }

    OUTDIR.mkdir(parents=True, exist_ok=True)
    out = OUTDIR / f"{args.label}.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    broken = [r for r in file_rows if r["status"] == "BROKEN"]
    baseline = [r for r in file_rows if r["status"] == "BASELINE"]
    missing = [r["symbol"] for r in sym_rows if r["status"] != "OK"]

    print(f"[as2-recheck] label={args.label} agentscope={result['agentscope']}")
    print(f"  文件尺: total={len(file_rows)} {result['files']}")
    print(f"  符号尺: total={len(sym_rows)} {result['symbols']}")
    print(f"  基线内失败(不计回归): {len(baseline)}")
    print(f"  真回归 {len(broken)} 处:")
    for r in broken[:30]:
        print(f"    {r['file']}: {r['error']}")
    if missing:
        print("  缺失符号:", ", ".join(missing[:30]))
    print(f"  写入: {out}")
    return 1 if (broken or missing) else 0


if __name__ == "__main__":
    sys.exit(main())
