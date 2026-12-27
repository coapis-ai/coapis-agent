# -*- coding: utf-8 -*-
# Copyright 2026 蜜蜂 & CoApis Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""CLI `coapis deps` — offline bundle export/import + install status.

设计文档：``analysis/2026-12-27-扩展运行时安装机制方案设计.md``。

    coapis deps status                          查看各频道依赖安装状态
    coapis deps export --out DIR [--enabled-only|--channel K]... [--npm-pkg S]...
                                                有网机器：打包离线 bundle
    coapis deps import --dir DIR [--channel K]  内网机器：从 bundle 安装
"""

from __future__ import annotations

import json

import click


def _channel_deps() -> dict:
    from coapis.app.channels.dependencies import CHANNEL_DEPENDENCIES

    return dict(CHANNEL_DEPENDENCIES)


def _enabled_channels() -> set[str] | None:
    """读全局 config.json 的 channels.enabled；读不到返回 None（=不过滤）。"""
    try:
        from coapis.config import load_config

        cfg = load_config()
        raw = cfg.get("channels", {}) if isinstance(cfg, dict) else {}
        if not isinstance(raw, dict) or not raw:
            return None
        enabled = {k for k, v in raw.items() if isinstance(v, dict) and v.get("enabled")}
        return enabled or None
    except Exception:
        return None


@click.group("deps")
def deps_group() -> None:
    """扩展依赖管理：状态查看、离线 bundle 导出/导入。"""


@deps_group.command("status")
def deps_status() -> None:
    """显示各频道依赖的安装状态与当前源配置。"""
    from coapis.utils.dep_hub import get_channels_deps_status

    data = get_channels_deps_status()
    click.echo(f"shared_runtime : {data['shared_runtime']}")
    click.echo(f"offline_mode   : {data['offline_mode']}")
    click.echo(f"offline_dir    : {data['offline_dir'] or '-'}")
    click.echo(f"pip index      : {data['pip_index_url'] or '(default pypi)'}")
    click.echo(f"npm registry   : {data['npm_registry'] or '(default npmjs)'}")
    click.echo("")
    for key, info in sorted(data["channels"].items()):
        mark = "OK " if info["all_installed"] else "MISS"
        click.echo(f"[{mark}] {key}")
        for dep in info["deps"]:
            flag = "✓" if dep["installed"] else "✗"
            click.echo(f"    {flag} {dep['spec']}")


@deps_group.command("export")
@click.option("--out", required=True, type=click.Path(), help="bundle 输出目录")
@click.option("--enabled-only", is_flag=True, help="只导出已启用频道（默认导出全部）")
@click.option("--channel", "channels", multiple=True, help="只导出指定频道（可重复）")
@click.option("--npm-pkg", "npm_pkgs", multiple=True, help="额外打包的 npm 包（如 MCP 服务器）")
def deps_export(out: str, enabled_only: bool, channels: tuple, npm_pkgs: tuple) -> None:
    """在有网机器上把依赖打包成离线 bundle（拷到内网后 import）。"""
    from coapis.utils.dep_hub import export_deps_sync

    all_deps = _channel_deps()
    specs: list[dict] = []
    if channels:
        keys = list(channels)
    elif enabled_only:
        enabled = _enabled_channels()
        keys = [k for k in all_deps if enabled is None or k in enabled]
    else:
        keys = list(all_deps)
    for key in keys:
        for dep in all_deps.get(key, []):
            specs.append({"manager": "pip", "spec": dep, "channel": key})
    for pkg in npm_pkgs:
        specs.append({"manager": "npm", "spec": pkg})
    if not specs:
        click.echo("没有可导出的依赖（检查 --channel/--enabled-only）", err=True)
        raise SystemExit(1)
    click.echo(f"导出 {len(specs)} 个依赖 → {out} ...")
    result = export_deps_sync(out, specs)
    click.echo(f"完成：{result['exported']}/{result['total']} 成功，manifest: {result['manifest']}")
    if not result["ok"]:
        for entry in json.loads(open(result["manifest"], encoding="utf-8").read())["entries"]:
            if not entry.get("ok"):
                click.echo(f"  ✗ {entry.get('manager')}:{entry.get('spec')} — {entry.get('error', '')[:200]}")
        raise SystemExit(1)


@deps_group.command("archive")
def deps_archive() -> None:
    """查看乙模式自动归档（安装成功产物已自动落 shared_runtime/offline_archive）。"""
    from coapis.utils.dep_hub import archive_dir

    a = archive_dir()
    click.echo(f"归档目录：{a}")
    if not a.is_dir():
        click.echo("（目录尚不存在，尚无自动归档产物）")
        return
    files = [p for p in a.rglob("*") if p.is_file()]
    click.echo(f"自动归档产物 {len(files)} 个")
    for p in sorted(files)[:20]:
        click.echo(f"  {p.relative_to(a)}")


@deps_group.command("import")
@click.option("--dir", "src", required=True, type=click.Path(exists=True), help="bundle 目录（含 manifest.json）")
@click.option("--channel", "channel", default=None, help="只安装指定频道的依赖")
def deps_import(src: str, channel: str | None) -> None:
    """从离线 bundle 安装依赖（COAPIS_OFFLINE=1 时也走这里）。"""
    from coapis.utils.dep_hub import import_deps_sync

    click.echo(f"从 {src} 安装依赖 ...")
    result = import_deps_sync(src, only_channel=channel, actor="cli")
    if not result.get("ok") and result.get("error"):
        click.echo(f"失败：{result['error']}", err=True)
        raise SystemExit(1)
    click.echo(f"完成：{result.get('imported', 0)}/{result.get('total', 0)} 成功")
    for r in result.get("results", []):
        flag = "✓" if r.get("ok") else "✗"
        click.echo(f"  {flag} {r.get('manager')}:{r.get('spec')} [{r.get('status')}]")
        if not r.get("ok"):
            click.echo(f"    {str(r.get('detail', ''))[:300]}")
    if not result.get("ok"):
        raise SystemExit(1)