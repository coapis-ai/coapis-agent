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

"""Extension dependency hub — unified runtime installer for all extension types.

设计文档：``analysis/2026-12-27-扩展运行时安装机制方案设计.md``（2026-12-27 拍板全面修复）。

四类扩展（频道 / 工具 / 技能 / MCP）的依赖安装统一走这里，解决五个断层：

1. **持久化**：对齐 ``entrypoint.sh`` 的 Shared Runtime Pool 约定——pip
   ``--user`` 落 ``$SHARED/python/lib/pythonX.Y/site-packages``、npm 落
   ``$SHARED/node``、缓存落 ``$SHARED/cache``（均为持久卷；进程已继承
   entrypoint 注入时 setdefault 不覆盖）。容器重建不丢。
2. **源解析链**：离线包仓库（``COAPIS_OFFLINE_DIR``）→ 内网镜像
   （``COAPIS_PIP_INDEX_URL`` / ``COAPIS_NPM_REGISTRY``）→ 公共源。
3. **离线模式**：``COAPIS_OFFLINE=1`` 时只走本地；缺包返回
   ``status="missing_offline"`` + 明确缺包清单（可拿到有网机器 export）。
4. **状态可见**：结构化状态表 ``$SHARED/state/install_state.json``，
   控制台面板经 ``/api/deps/*`` 读取。
5. **治理**：per-package 文件锁防并发撞 pip/npm；白名单
   （``COAPIS_DEP_WHITELIST`` + ``COAPIS_DEP_WHITELIST_MODE=off|audit|enforce``，
   默认 ``audit``；声明依赖清单内的包天然放行）；成功安装产物自动归档进
   ``$SHARED/offline_archive``（离线供给乙模式，2026-12-27 拍板）；
   ``install.log`` 审计续写。
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import importlib.metadata
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

__all__ = [
    "shared_runtime_dir",
    "install_package_sync",
    "install_package",
    "is_dist_installed",
    "get_channels_deps_status",
    "install_channel_deps_sync",
    "install_channel_deps",
    "load_install_state",
    "record_event",
    "check_whitelist",
    "export_deps_sync",
    "import_deps_sync",
]

# spec 里允许的安全字符（包名 + 版本约束），防命令注入
_SPEC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-/@\[\],<>=!~*+]*$")


# ---------------------------------------------------------------------------
# 路径与环境
# ---------------------------------------------------------------------------

def shared_runtime_dir() -> Path:
    """共享运行时根目录（持久卷，容器重建不丢）。"""
    return Path(os.environ.get("COAPIS_SHARED_RUNTIME_DIR", "/opt/coapis/shared_runtime"))


def _state_dir() -> Path:
    return shared_runtime_dir() / "state"


def _locks_dir() -> Path:
    return _state_dir() / "locks"


def offline_dir() -> Optional[Path]:
    """离线包仓库目录；未配置或不存在返回 None。"""
    raw = os.environ.get("COAPIS_OFFLINE_DIR", "").strip()
    if not raw:
        return None
    p = Path(raw)
    return p if p.is_dir() else None


def is_offline_mode() -> bool:
    return os.environ.get("COAPIS_OFFLINE", "0").strip() in ("1", "true", "True", "yes")


def archive_dir() -> Path:
    """乙模式归档目录：安装成功产物自动落这里（拍板 2026-12-27）。"""
    return shared_runtime_dir() / "offline_archive"


def _ensure_dirs() -> None:
    for d in (_state_dir(), _locks_dir(), archive_dir()):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception as e:  # pragma: no cover - fs 异常不阻断主流程
            logger.warning("dep_hub: cannot create %s: %s", d, e)


# ---------------------------------------------------------------------------
# 结构化状态表
# ---------------------------------------------------------------------------

def _state_path() -> Path:
    return _state_dir() / "install_state.json"


def load_install_state() -> dict[str, Any]:
    """读取安装状态表（损坏时返回空表，不抛）。"""
    try:
        p = _state_path()
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception as e:
        logger.debug("dep_hub: load state failed: %s", e)
    return {"packages": {}}


def _save_state(state: dict[str, Any]) -> None:
    _ensure_dirs()
    p = _state_path()
    try:
        fd, tmp = tempfile.mkstemp(dir=str(p.parent), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)
    except Exception as e:
        logger.warning("dep_hub: save state failed: %s", e)


def record_event(
    manager: str,
    spec: str,
    status: str,
    detail: str = "",
    version: Optional[str] = None,
    source: Optional[str] = None,
    actor: str = "system",
) -> None:
    """记录一次安装事件：状态表 + install.log 审计双写。"""
    key = f"{manager}:{spec}"
    now = datetime.now(timezone.utc).isoformat()
    entry: dict[str, Any] = {
        "manager": manager,
        "spec": spec,
        "status": status,
        "detail": detail[-2000:],
        "version": version,
        "source": source,
        "actor": actor,
        "updated_at": now,
    }
    try:
        state = load_install_state()
        packages = state.setdefault("packages", {})
        old = packages.get(key)
        prev_installed = old.get("installed_at") if isinstance(old, dict) else None
        if status in ("installed", "already_installed"):
            # 保留首次安装时间，重复安装只刷新 updated_at
            entry["installed_at"] = prev_installed or now
        else:
            entry["installed_at"] = prev_installed
        packages[key] = entry
        _save_state(state)
    except Exception as e:
        logger.debug("dep_hub: record_event state failed: %s", e)
    # install.log 审计（沿用 install_dependency 的格式约定）
    try:
        _ensure_dirs()
        log_file = _state_dir() / "install.log"
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(
                f"{datetime.now().isoformat()} [{status}] "
                f"{manager}: {spec} (actor={actor}"
                + (f", source={source}" if source else "")
                + f")\n{detail[-1000:]}\n---\n",
            )
    except Exception as e:
        logger.debug("dep_hub: install.log write failed: %s", e)


# ---------------------------------------------------------------------------
# 白名单治理
# ---------------------------------------------------------------------------

def _declared_patterns() -> list[str]:
    """声明依赖清单（频道 CHANNEL_DEPENDENCIES）→ 白名单条目。

    拍板（2026-12-27）：白名单默认开——清单内的包天然放行，
    ``COAPIS_DEP_WHITELIST`` 环境变量只做增量。
    """
    pats: list[str] = []
    try:
        for deps in _channel_dependencies().values():
            for spec in deps:
                pats.append(dist_name_from_spec(spec))
    except Exception:
        pass
    return pats


def _whitelist_patterns() -> list[str]:
    raw = os.environ.get("COAPIS_DEP_WHITELIST", "")
    extra = [p.strip() for p in raw.split(",") if p.strip()]
    return _declared_patterns() + extra


def whitelist_mode() -> str:
    # 默认 audit（2026-12-27 拍板：白名单默认开，enforce 需显式配置）
    mode = os.environ.get("COAPIS_DEP_WHITELIST_MODE", "audit").strip().lower()
    return mode if mode in ("off", "audit", "enforce") else "off"


def check_whitelist(manager: str, spec: str, actor: str = "system") -> tuple[bool, str]:
    """返回 (allowed, reason)。off=全放行；audit=放行但记录；enforce=清单外拒绝。"""
    mode = whitelist_mode()
    if mode == "off":
        return True, ""
    patterns = _whitelist_patterns()
    name = dist_name_from_spec(spec)
    allowed = any(
        fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(f"{manager}:{name}", pat)
        for pat in patterns
    )
    if allowed:
        return True, ""
    reason = f"包 {name} 不在安装白名单内（mode={mode}）"
    if mode == "enforce":
        record_event(manager, spec, "rejected", reason, actor=actor)
        return False, reason
    # audit：放行但留痕
    record_event(manager, spec, "audit_violation", reason, actor=actor)
    logger.warning("dep_hub whitelist[audit]: %s", reason)
    return True, reason


# ---------------------------------------------------------------------------
# 安装状态探测
# ---------------------------------------------------------------------------

def dist_name_from_spec(spec: str) -> str:
    """从 pip/npm spec 提取分发包名。

    pip:   "wecom-aibot-python-sdk>=1.0.0" / "pkg[extra]==1.2" → "wecom-aibot-python-sdk"
    npm:   "@scope/name@1.2.3" → "@scope/name"；"name@1.2.3" → "name"
    """
    s = str(spec or "").strip()
    if s.startswith("@"):
        return _npm_scoped_name(s)
    for sep in (">=", "<=", "==", "!=", "~=", ">", "<", "[", "@"):
        idx = s.find(sep)
        if idx > 0:
            s = s[:idx]
    return s.strip()


def _npm_scoped_name(spec: str) -> str:
    # "@scope/name@1.2.3" → "@scope/name"；"@scope/name" → 原样
    body = spec[1:]
    idx = body.find("@")
    return "@" + (body[:idx] if idx > 0 else body)


def _ensure_shared_on_path() -> None:
    """把可能生效的共享卷 site-packages 注入当前进程 sys.path。

    pip --user 的落点在共享卷里，不像 ~/.local 天然在 site 搜索路径中；
    不注入的话：装完同进程 import 不到、状态探测恒 miss。候选按约定
    收集（当前进程 user-site、$PYTHONUSERBASE、entrypoint 的 $SHARED/python、
    兜底 $SHARED/lib），存在者注入。
    """
    candidates: list[Path] = []
    try:
        import site as _site

        us = _site.getusersitepackages()
        if us:
            candidates.append(Path(us))
    except Exception:
        pass
    ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    shared = shared_runtime_dir()
    for base in (
        os.environ.get("PYTHONUSERBASE", ""),
        str(shared / "python"),
        str(shared),
    ):
        if base:
            candidates.append(Path(base) / "lib" / ver / "site-packages")
    injected = False
    for c in candidates:
        try:
            if c.is_dir() and str(c) not in sys.path:
                sys.path.insert(0, str(c))
                injected = True
        except Exception:
            continue
    if injected:
        logger.debug("dep_hub: injected shared site-packages into sys.path")



def probe_npm_package(name: str) -> Optional[str]:
    """只读探针：npm 包当前能否离线拿到（2026-12-29 审计阶段二 #8）。

    返回命中位置：``"installed"``（shared_runtime / 全局 prefix 已装）、
    ``"archive"``（乙模式离线归档命中）、``"image_archive"``（镜像内置
    离线归档命中，2026-12-29 MCP 内置落地）、``"offline_dir"``（离线 bundle
    命中）、``None``（拿不到 → 调用方应记 ``preflight_failed``）。
    只做目录/glob 检查，不起 npm 子命令（preflight 在启动路径上，必须快）。
    """
    if not name:
        return None
    shared = shared_runtime_dir()
    installed_roots = [
        shared / "node" / "lib" / "node_modules" / name,
        shared / "npm" / "lib" / "node_modules" / name,
        Path("/usr/lib/node_modules") / name,
    ]
    if any(p.exists() for p in installed_roots):
        return "installed"
    if _find_offline_artifact("npm", name, archive_dir()) is not None:
        return "archive"
    if _find_offline_artifact("npm", name, IMAGE_OFFLINE_ARCHIVE) is not None:
        return "image_archive"
    od = offline_dir()
    if od is not None and _find_offline_artifact("npm", name, od) is not None:
        return "offline_dir"
    return None


IMAGE_OFFLINE_ARCHIVE = Path("/opt/coapis-offline-archive")


def resolve_npm_bin(pkg: str) -> Optional[str]:
    """把 npm 包的 bin 入口解析成绝对路径（2026-12-29 MCP 内置落地）。

    用途：``npx <pkg>`` 改直启本地 bin，绕开 npx 联网现拉；shared_runtime
    优先于镜像全局层。未安装或 package.json 无 bin 返回 None。
    """
    if not pkg:
        return None
    base_name = pkg.rsplit("/", 1)[-1]
    shared = shared_runtime_dir()
    bases = [
        shared / "node" / "lib" / "node_modules" / pkg,
        shared / "npm" / "lib" / "node_modules" / pkg,
        Path("/usr/lib/node_modules") / pkg,
    ]
    for base in bases:
        pj = base / "package.json"
        if not pj.exists():
            continue
        try:
            data = json.loads(pj.read_text(encoding="utf-8"))
        except Exception:
            continue
        bin_field = data.get("bin")
        if isinstance(bin_field, str):
            bin_field = {base_name: bin_field}
        if not isinstance(bin_field, dict) or not bin_field:
            continue
        rel = (
            bin_field.get(pkg)
            or bin_field.get(base_name)
            or next(iter(bin_field.values()))
        )
        cand = base / rel
        if cand.exists():
            return str(cand)
    return None


def is_dist_installed(manager: str, spec: str) -> bool:
    """按分发名探测是否已装（pip 用 importlib.metadata，npm 查 prefix 目录）。"""
    name = dist_name_from_spec(spec)
    if not name:
        return False
    if manager == "pip":
        _ensure_shared_on_path()
        try:
            importlib.metadata.version(name)
            return True
        except importlib.metadata.PackageNotFoundError:
            return False
        except Exception:
            return False
    if manager == "npm":
        roots = [
            shared_runtime_dir() / "node" / "lib" / "node_modules" / name,
            shared_runtime_dir() / "npm" / "lib" / "node_modules" / name,
        ]
        if any(r.exists() for r in roots):
            return True
        # 兜底：全局默认 prefix（容器层已装的也算在）
        try:
            r = subprocess.run(
                ["npm", "ls", "-g", "--depth=0", "--json", name],
                capture_output=True, text=True, timeout=20, check=False,
            )
            if r.returncode == 0 and name in (r.stdout or ""):
                return True
        except Exception:
            pass
        return False
    return False


# ---------------------------------------------------------------------------
# 命令构造（源解析链的核心）
# ---------------------------------------------------------------------------

def _subprocess_env(manager: str) -> dict[str, str]:
    env = dict(os.environ)
    shared = shared_runtime_dir()
    if manager == "pip":
        # 对齐 entrypoint.sh「Shared Runtime Pool」约定：$SHARED/python
        # （server 进程已继承 entrypoint 注入时 setdefault 不覆盖）
        env.setdefault("PYTHONUSERBASE", str(shared / "python"))
        env.setdefault("PIP_USER", "1")
    else:
        # 同约定：npm prefix $SHARED/node、缓存 $SHARED/cache/npm
        env.setdefault("NPM_CONFIG_PREFIX", str(shared / "node"))
        env.setdefault("npm_config_cache", str(shared / "cache" / "npm"))
    return env


def _resolve_source(manager: str, spec: str) -> tuple[Optional[str], Optional[list[str]], Optional[Path]]:
    """为一次安装解析来源。

    Returns:
        (source_label, extra_args, offline_artifact_path)
        extra_args 追加到安装命令；offline_artifact 非空表示从离线目录装。
    """
    odir = offline_dir()
    if odir is not None:
        hit = _find_offline_artifact(manager, spec, odir)
        if hit is not None:
            return "offline_dir", None, hit
    if is_offline_mode():
        # 离线模式（无论是否配置了目录）绝不打公网
        return None, None, None
    # 在线：内网镜像优先
    if manager == "pip":
        index_url = os.environ.get("COAPIS_PIP_INDEX_URL", "").strip()
        if index_url:
            return f"mirror:{index_url}", ["--index-url", index_url], None
        return "pypi", None, None
    registry = os.environ.get("COAPIS_NPM_REGISTRY", "").strip()
    if registry:
        return f"mirror:{registry}", ["--registry", registry], None
    return "npmjs", None, None


def _find_offline_artifact(
    manager: str, spec: str, odir: Optional[Path],
) -> Optional[Path]:
    """在离线目录里找匹配该包的 wheel/sdist/tarball。"""
    if odir is None or not odir.is_dir():
        return None
    if manager == "pip":
        name = dist_name_from_spec(spec).lower().replace("-", "_")
        pats = {name + "*.whl", name + "*.tar.gz", name + "*.zip"}
        pats.add(name.replace("_", "-") + "*.whl")
        pats.add(name.replace("_", "-") + "*.tar.gz")
    else:
        # npm pack 产物：scope-name-1.0.0.tgz（@ 去掉、/ 换成 -）
        flat = dist_name_from_spec(spec).lstrip("@").replace("/", "-").lower()
        pats = {flat + "*.tgz", flat + "*.tar.gz"}
    for pat in sorted(pats):
        for c in odir.rglob(pat):
            if c.is_file():
                return c
    return None


def _build_install_cmd(
    manager: str,
    spec: str,
    extra_args: Optional[list[str]],
    offline_hit: Optional[Path],
) -> tuple[list[str], dict[str, str]]:
    env = _subprocess_env(manager)
    if manager == "pip":
        cmd = [sys.executable, "-m", "pip", "install", "--user"]
        if offline_hit is not None:
            cmd += ["--no-index", "--find-links", str(offline_hit.parent)]
        elif extra_args:
            cmd += extra_args
        cmd.append(str(offline_hit) if offline_hit is not None else spec)
        return cmd, env
    # npm
    cmd = ["npm", "install", "-g"]
    if offline_hit is not None:
        cmd.append(str(offline_hit))
    else:
        if extra_args:
            cmd += extra_args
        if is_offline_mode():
            cmd.append("--offline")  # 只用卷内 npm 缓存，绝不打公网
        cmd.append(spec)
    return cmd, env


def _result(
    ok: bool, manager: str, spec: str, status: str, detail: str,
    source: Optional[str] = None,
) -> dict[str, Any]:
    return {
        "ok": ok, "manager": manager, "spec": spec,
        "status": status, "detail": detail, "source": source,
    }


def _lock_file(lock_f) -> None:  # pragma: no cover - 平台相关
    try:
        import fcntl

        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
    except Exception:
        pass


def _unlock_file(lock_f) -> None:  # pragma: no cover - 平台相关
    try:
        import fcntl

        fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass


def install_package_sync(
    spec: str,
    manager: str = "pip",
    timeout: int = 300,
    actor: str = "api",
    version: Optional[str] = None,
) -> dict[str, Any]:
    """统一安装入口（同步）。频道/工具/技能/API/CLI 全部走这里。

    Returns:
        {ok, manager, spec, status, detail, source}
        status ∈ installed | already_installed | missing_offline |
                 rejected | failed | timeout | invalid
    """
    manager = (manager or "pip").strip().lower()
    if manager not in ("pip", "npm"):
        return _result(False, manager, spec, "invalid", f"不支持的包管理器: {manager}")
    spec = (spec or "").strip()
    if version and manager == "pip" and "==" not in spec:
        spec = f"{spec}=={version}"
    if not spec or not _SPEC_RE.match(spec):
        return _result(False, manager, spec, "invalid", f"非法包名: {spec!r}")

    allowed, reason = check_whitelist(manager, spec, actor)
    if not allowed:
        return _result(False, manager, spec, "rejected", reason)

    if is_dist_installed(manager, spec):
        record_event(manager, spec, "already_installed", actor=actor)
        return _result(True, manager, spec, "already_installed", "已安装，跳过")

    _ensure_dirs()
    source, extra_args, offline_hit = _resolve_source(manager, spec)

    # 离线模式且本地无货 → 明确的缺包清单
    if is_offline_mode() and source is None:
        detail = (
            f"离线模式（COAPIS_OFFLINE=1）下未找到本地包：{manager} {spec}。"
            f"请在有网机器执行 `coapis deps export` 生成离线包，"
            f"放入 {os.environ.get('COAPIS_OFFLINE_DIR') or '<COAPIS_OFFLINE_DIR>'} 后重试。"
        )
        record_event(manager, spec, "missing_offline", detail, actor=actor)
        return _result(False, manager, spec, "missing_offline", detail)

    cmd, env = _build_install_cmd(manager, spec, extra_args, offline_hit)
    lock_path = _locks_dir() / (
        hashlib.sha1(f"{manager}:{spec}".encode()).hexdigest()[:16] + ".lock"
    )
    t0 = time.monotonic()
    try:
        with open(lock_path, "w") as lock_f:
            _lock_file(lock_f)  # 阻塞式 flock：同包并发安装串行化
            try:
                proc = subprocess.run(
                    cmd, capture_output=True, text=True,
                    timeout=timeout, check=False, env=env,
                )
            finally:
                _unlock_file(lock_f)
    except subprocess.TimeoutExpired:
        detail = f"安装超时（{timeout}s）: {manager} {spec}"
        record_event(manager, spec, "timeout", detail, source=source, actor=actor)
        return _result(False, manager, spec, "timeout", detail)
    except Exception as e:
        detail = f"安装异常: {e!s}"
        record_event(manager, spec, "failed", detail, source=source, actor=actor)
        return _result(False, manager, spec, "failed", detail)

    stdout = (proc.stdout or "")[-1500:]
    stderr = (proc.stderr or "")[-1500:]
    output = f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    if proc.returncode == 0:
        _archive_artifact(manager, spec, offline_hit)
        record_event(manager, spec, "installed", output, source=source, actor=actor)
        _ensure_shared_on_path()
        logger.info(
            "dep_hub: installed %s %s via %s in %.1fs",
            manager, spec, source, time.monotonic() - t0,
        )
        return _result(True, manager, spec, "installed", output, source)
    detail = f"安装失败（exit={proc.returncode}）: {manager} {spec}\n{output}"
    record_event(manager, spec, "failed", detail, source=source, actor=actor)
    return _result(False, manager, spec, "failed", detail, source)


async def install_package(
    spec: str,
    manager: str = "pip",
    timeout: int = 300,
    actor: str = "api",
    version: Optional[str] = None,
) -> dict[str, Any]:
    """异步包装（供 API / agent 工具调用）。"""
    return await asyncio.to_thread(
        install_package_sync, spec, manager, timeout, actor, version,
    )


# ---------------------------------------------------------------------------
# 频道依赖：状态聚合与批量安装
# ---------------------------------------------------------------------------

def _channel_dependencies() -> dict[str, list[str]]:
    from coapis.app.channels.dependencies import CHANNEL_DEPENDENCIES

    return CHANNEL_DEPENDENCIES


def get_channels_deps_status() -> dict[str, Any]:
    """所有内置频道的依赖安装状态（探测级，毫秒~秒级）。"""
    channels: dict[str, Any] = {}
    for key, deps in _channel_dependencies().items():
        entries = []
        for dep in deps:
            installed = is_dist_installed("pip", dep)
            entries.append({"spec": dep, "installed": installed})
        missing = [e["spec"] for e in entries if not e["installed"]]
        channels[key] = {
            "deps": entries,
            "all_installed": not missing,
            "missing": missing,
        }
    return {
        "channels": channels,
        "offline_mode": is_offline_mode(),
        "offline_dir": os.environ.get("COAPIS_OFFLINE_DIR") or None,
        "pip_index_url": os.environ.get("COAPIS_PIP_INDEX_URL") or None,
        "npm_registry": os.environ.get("COAPIS_NPM_REGISTRY") or None,
        "shared_runtime": str(shared_runtime_dir()),
    }


def install_channel_deps_sync(channel_key: str, actor: str = "api") -> dict[str, Any]:
    """安装某频道的全部缺失依赖。"""
    deps = _channel_dependencies().get(channel_key)
    if deps is None:
        return {"ok": False, "channel": channel_key, "error": f"未知频道: {channel_key}", "results": []}
    results = []
    all_ok = True
    for dep in deps:
        r = install_package_sync(dep, "pip", actor=actor)
        results.append(r)
        if not r["ok"]:
            all_ok = False
    return {"ok": all_ok, "channel": channel_key, "results": results}


async def install_channel_deps(channel_key: str, actor: str = "api") -> dict[str, Any]:
    return await asyncio.to_thread(install_channel_deps_sync, channel_key, actor)


# ---------------------------------------------------------------------------
# 离线 bundle：export / import（CLI 与 API 共用）
# ---------------------------------------------------------------------------

def export_deps_sync(
    out_dir: str,
    specs: list[dict[str, str]],
    timeout: int = 600,
) -> dict[str, Any]:
    """把依赖清单下载成离线 bundle。

    Args:
        out_dir: 输出目录（其下自动分 pip/ npm/ 子目录）
        specs: [{"manager": "pip"|"npm", "spec": "...", "channel"?: "..."}]

    pip 走 ``pip download -d``（含传递依赖树）；npm 走 ``npm pack``。
    同时写 manifest.json（包名+产物文件+sha256），import 端可校验。
    """
    out = Path(out_dir)
    (out / "pip").mkdir(parents=True, exist_ok=True)
    (out / "npm").mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "entries": [],
    }
    for item in specs:
        manager = str(item.get("manager", "pip"))
        spec = str(item.get("spec", ""))
        if not spec:
            continue
        if manager == "pip":
            cmd = [sys.executable, "-m", "pip", "download", "-d", str(out / "pip"), spec]
        else:
            cmd = ["npm", "pack", spec, "--pack-destination", str(out / "npm")]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            manifest["entries"].append({"manager": manager, "spec": spec, "ok": False, "error": "timeout"})
            continue
        except Exception as e:
            manifest["entries"].append({"manager": manager, "spec": spec, "ok": False, "error": str(e)})
            continue
        if proc.returncode != 0:
            manifest["entries"].append({
                "manager": manager, "spec": spec, "ok": False,
                "error": (proc.stderr or proc.stdout or "")[-500:],
            })
            continue
        files = _newest_artifacts(out / ("pip" if manager == "pip" else "npm"), spec)
        manifest["entries"].append({
            "manager": manager, "spec": spec, "ok": True,
            "channel": item.get("channel"),
            "files": [{"name": f.name, "sha256": _sha256(f)} for f in files],
        })
    manifest_path = out / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    ok_count = sum(1 for e in manifest["entries"] if e.get("ok"))
    return {
        "ok": ok_count == len(manifest["entries"]) and manifest["entries"] != [],
        "manifest": str(manifest_path),
        "exported": ok_count,
        "total": len(manifest["entries"]),
    }


def import_deps_sync(
    src_dir: str,
    only_channel: Optional[str] = None,
    timeout: int = 600,
    actor: str = "cli",
) -> dict[str, Any]:
    """从离线 bundle 目录安装（--no-index / 本地 tarball）。"""
    src = Path(src_dir)
    manifest_path = src / "manifest.json"
    if not manifest_path.is_file():
        return {"ok": False, "error": f"缺少 manifest.json: {manifest_path}"}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as e:
        return {"ok": False, "error": f"manifest 解析失败: {e}"}
    # 把 bundle 目录临时认定为离线目录，走统一入口（离线优先、缺了仍可回退在线）
    prev_offline = os.environ.get("COAPIS_OFFLINE_DIR")
    os.environ["COAPIS_OFFLINE_DIR"] = str(src)
    try:
        results = []
        for entry in manifest.get("entries", []):
            if not entry.get("ok"):
                continue
            if only_channel and entry.get("channel") != only_channel:
                continue
            r = install_package_sync(
                str(entry.get("spec", "")), str(entry.get("manager", "pip")),
                timeout=timeout, actor=actor,
            )
            results.append(r)
        ok = all(r["ok"] for r in results) if results else False
        return {
            "ok": ok,
            "imported": sum(1 for r in results if r["ok"]),
            "total": len(results),
            "results": results,
        }
    finally:
        if prev_offline is None:
            os.environ.pop("COAPIS_OFFLINE_DIR", None)
        else:
            os.environ["COAPIS_OFFLINE_DIR"] = prev_offline


def _archive_artifact(manager: str, spec: str, offline_hit: Optional[Path]) -> None:
    """乙模式：成功安装的产物自动归档进 offline_archive（best-effort）。

    - 离线命中安装：把原始包文件复制进归档（有网 export 的等价补充）。
    - 在线安装：pip 无法可靠拿到刚下载的 wheel，跳过（export 走
      pip download 全量）；npm 在缓存里找刚解包的 tgz 复制。
    """
    try:
        adir = archive_dir() / manager
        adir.mkdir(parents=True, exist_ok=True)
        if offline_hit is not None and offline_hit.is_file():
            dst = adir / offline_hit.name
            if not dst.exists():
                shutil.copy2(offline_hit, dst)
            return
        if manager != "npm":
            return
        # npm：缓存 _cacache 里按包名找最新 tgz（content-addressed，尽力而为）
        name = dist_name_from_spec(spec).lstrip("@").replace("/", "-")
        cache = Path(os.environ.get("npm_config_cache") or "")
        if not cache.is_dir():
            return
        hits = sorted(cache.rglob(name + "*"), key=lambda p: p.stat().st_mtime,
                      reverse=True)[:1]
        for h in hits:
            if h.is_file() and h.suffix in (".tgz", ".gz"):
                dst = adir / h.name
                if not dst.exists():
                    shutil.copy2(h, dst)
    except Exception as e:  # 归档失败不影响安装结果
        logger.debug("dep_hub: archive artifact failed: %s", e)


def _newest_artifacts(directory: Path, spec: str) -> list[Path]:
    name = dist_name_from_spec(spec).lower().replace("-", "_")
    is_pip = directory.name == "pip"
    exts = ("*.whl", "*.tar.gz", "*.zip") if is_pip else ("*.tgz", "*.tar.gz")
    needles = {name, name.replace("_", "-")}
    found: list[Path] = []
    for ext in exts:
        for p in directory.glob(ext):
            flat = p.name.lower()
            if any(n in flat for n in needles):
                found.append(p)
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)[:20]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""