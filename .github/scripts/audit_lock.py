#!/usr/bin/env python3
"""依赖审计：把 requirements.lock.txt 交给 pip-audit(OSV)，与已接受风险基线比对。

为什么不是直接 `pip install -r requirements.lock.txt`：
  那份锁是 **PIP_CONSTRAINT 用的约束文件**，不是安装清单。里面除了 PyPI 包，
  还有两个仓内 vendored 包（c2a-protocol / c2a-tools，PyPI 无此名），
  直接交给 pip/pip-audit 解析会在"装不上"这一步炸掉，而不是在"有漏洞"这一步。
  所以这里先按前缀过滤掉 vendored 包，再交给 pip-audit 的 --no-deps 模式。

判定规则：
  基线文件 .github/dependency-audit-baseline.txt 里列出的漏洞 ID = 已接受风险，
  不阻塞；出现任何不在基线里的新 ID => 退出码 1（新漏洞必须有人处置）。

用法：
  pip install "pip-audit>=2.7"
  python3 .github/scripts/audit_lock.py
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
LOCK = REPO_ROOT / "server" / "deploy" / "requirements.lock.txt"
BASELINE = REPO_ROOT / ".github" / "dependency-audit-baseline.txt"

# 仓内 vendored 包前缀：PyPI 上没有，必须从审计目标里剔掉
VENDORED_PREFIXES = ("c2a-",)


def read_lock_targets() -> list[str]:
    """读锁文件，剔掉注释、空行与 vendored 包，返回可审计的包名==版本行。"""
    if not LOCK.is_file():
        sys.exit(f"[audit] 找不到锁文件：{LOCK}")
    targets: list[str] = []
    skipped: list[str] = []
    for raw in LOCK.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name = line.split("==")[0].strip().lower()
        if name.startswith(VENDORED_PREFIXES) or "@ file://" in raw:
            skipped.append(line)
            continue
        targets.append(line)
    if skipped:
        print(f"[audit] 已跳过 {len(skipped)} 个仓内 vendored 包（PyPI 无此名）：")
        for s in skipped:
            print(f"[audit]   - {s}")
    return targets


def read_baseline() -> set[str]:
    """读已接受风险基线；文件缺失视为"无已接受风险"（即任何漏洞都阻塞）。"""
    if not BASELINE.is_file():
        print(f"[audit] 警告：基线文件不存在（{BASELINE}），任何漏洞都会阻塞")
        return set()
    ids: set[str] = set()
    for raw in BASELINE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        ids.add(line)
    return ids


def run_pip_audit(targets: list[str]) -> dict:
    """把审计目标写进临时文件，交给 pip-audit 出 JSON。"""
    with tempfile.NamedTemporaryFile(
        "w", suffix=".txt", delete=False, encoding="utf-8"
    ) as fh:
        fh.write("\n".join(targets) + "\n")
        tmp = fh.name
    cmd = [
        sys.executable,
        "-m",
        "pip_audit",
        "-r",
        tmp,
        "--no-deps",
        "--desc",
        "off",
        "-f",
        "json",
    ]
    # pip-audit 在有漏洞时退出码非 0，这是正常信号，不能让它中断流程
    proc = subprocess.run(cmd, capture_output=True, text=True)
    pathlib.Path(tmp).unlink(missing_ok=True)
    if not proc.stdout.strip():
        sys.exit(
            "[audit] pip-audit 没有输出 JSON。\n"
            f"stdout: {proc.stdout[:2000]}\nstderr: {proc.stderr[:2000]}"
        )
    return json.loads(proc.stdout)


def main() -> int:
    targets = read_lock_targets()
    print(f"[audit] 审计目标 {len(targets)} 个包")

    baseline = read_baseline()
    print(f"[audit] 基线已接受风险 {len(baseline)} 条")

    report = run_pip_audit(targets)
    deps = report.get("dependencies", [])

    found: dict[str, list[str]] = {}
    for entry in deps:
        vulns = entry.get("vulns") or []
        if vulns:
            found[entry["name"]] = [v["id"] for v in vulns]

    all_ids = {i for ids in found.values() for i in ids}
    new_ids = sorted(all_ids - baseline)
    stale_ids = sorted(baseline - all_ids)

    print(f"[audit] 命中漏洞 {len(all_ids)} 条，分布在 {len(found)} 个包：")
    for name in sorted(found):
        print(f"[audit]   {name}: {len(found[name])} 条")

    if stale_ids:
        print(f"[audit] 提示：基线里有 {len(stale_ids)} 条已不再命中，可从基线移除：")
        for i in stale_ids:
            print(f"[audit]   - {i}")

    # 写进 CI 摘要（本地跑时 GITHUB_STEP_SUMMARY 不存在，静默跳过）
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        pathlib.Path(summary).write_text(
            "## 依赖审计\n\n"
            f"- 审计目标：{len(targets)} 个包\n"
            f"- 命中漏洞：{len(all_ids)} 条\n"
            f"- 已接受风险（基线）：{len(baseline)} 条\n"
            f"- **新增未处置：{len(new_ids)} 条**\n",
            encoding="utf-8",
        )

    if new_ids:
        print(f"\n[audit] 失败：发现 {len(new_ids)} 条基线之外的新漏洞：")
        for i in new_ids:
            print(f"[audit]   - {i}")
        print(
            "[audit] 处置方式：能升就升级依赖；确实无解的，把 ID 追加进\n"
            f"        {BASELINE.relative_to(REPO_ROOT)} 并写明为什么无解。"
        )
        return 1

    print(f"\n[audit] 通过：没有基线之外的新漏洞（{len(all_ids)} 条均为已接受风险）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
