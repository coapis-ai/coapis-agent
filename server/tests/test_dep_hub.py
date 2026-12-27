# -*- coding: utf-8 -*-
"""dep_hub 统一安装器测试（2026-12-27 扩展运行时安装机制 P0/P1）。

覆盖：spec 解析 / 源解析链（镜像、离线）/ 命令构造 / 白名单三态 /
状态表与审计落盘 / 频道路由聚合 / export-import manifest / sys.path 注入。
所有外部副作用（subprocess、探测）一律 monkeypatch，不打真网络。
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from coapis.utils import dep_hub


@pytest.fixture()
def shared(tmp_path, monkeypatch):
    """把共享运行时钉到临时目录，隔离状态/锁/日志。"""
    root = tmp_path / "shared"
    root.mkdir()
    monkeypatch.setenv("COAPIS_SHARED_RUNTIME_DIR", str(root))
    # 清掉可能影响解析链的环境变量
    for var in (
        "COAPIS_OFFLINE", "COAPIS_OFFLINE_DIR",
        "COAPIS_PIP_INDEX_URL", "COAPIS_NPM_REGISTRY",
        "COAPIS_DEP_WHITELIST", "COAPIS_DEP_WHITELIST_MODE",
        "PYTHONUSERBASE", "NPM_CONFIG_PREFIX", "NPM_CONFIG_CACHE",
    ):
        monkeypatch.delenv(var, raising=False)
    return root


class _FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _patch_run(monkeypatch, calls: list, proc: _FakeProc | None = None):
    """拦截 dep_hub 内的 subprocess.run 并记录命令。"""
    result = proc or _FakeProc()

    def fake_run(cmd, *args, **kwargs):
        calls.append(cmd)
        return result

    monkeypatch.setattr(dep_hub.subprocess, "run", fake_run)
    return calls


# ---------------------------------------------------------------------------
# spec 解析
# ---------------------------------------------------------------------------

class TestDistName:
    def test_pip_plain(self):
        assert dep_hub.dist_name_from_spec("requests") == "requests"

    def test_pip_versioned(self):
        assert dep_hub.dist_name_from_spec("wecom-aibot-python-sdk>=1.0.0") == "wecom-aibot-python-sdk"

    def test_pip_extras(self):
        assert dep_hub.dist_name_from_spec("pkg[extra]==1.2") == "pkg"

    def test_npm_plain_versioned(self):
        assert dep_hub.dist_name_from_spec("some-pkg@1.2.3") == "some-pkg"

    def test_npm_scoped(self):
        assert dep_hub.dist_name_from_spec("@gitee/mcp-server-gitee@1.1.0") == "@gitee/mcp-server-gitee"

    def test_npm_scoped_no_version(self):
        assert dep_hub.dist_name_from_spec("@modelcontextprotocol/server-filesystem") == "@modelcontextprotocol/server-filesystem"


# ---------------------------------------------------------------------------
# 子进程环境与命令构造
# ---------------------------------------------------------------------------

class TestEnvAndCmd:
    def test_pip_env_pins_userbase_to_shared(self, shared):
        # 对齐 entrypoint.sh 约定：$SHARED/python
        env = dep_hub._subprocess_env("pip")
        assert Path(env["PYTHONUSERBASE"]) == shared / "python"
        assert env["PIP_USER"] == "1"

    def test_npm_env_pins_prefix_and_cache(self, shared):
        # 对齐 entrypoint.sh 约定：prefix=$SHARED/node、cache=$SHARED/cache/npm
        env = dep_hub._subprocess_env("npm")
        assert Path(env["NPM_CONFIG_PREFIX"]) == shared / "node"
        assert Path(env["npm_config_cache"]) == shared / "cache" / "npm"

    def test_pip_cmd_with_mirror(self, shared, monkeypatch):
        monkeypatch.setenv("COAPIS_PIP_INDEX_URL", "https://mirror.internal/simple")
        source, extra, hit = dep_hub._resolve_source("pip", "requests>=2.31")
        assert source == "mirror:https://mirror.internal/simple"
        assert extra == ["--index-url", "https://mirror.internal/simple"]
        assert hit is None
        cmd, _ = dep_hub._build_install_cmd("pip", "requests>=2.31", extra, hit)
        assert "--index-url" in cmd and "requests>=2.31" in cmd
        assert "--user" in cmd

    def test_npm_cmd_with_registry(self, shared, monkeypatch):
        monkeypatch.setenv("COAPIS_NPM_REGISTRY", "https://registry.npmmirror.com")
        source, extra, hit = dep_hub._resolve_source("npm", "@scope/pkg@1.0.0")
        assert source == "mirror:https://registry.npmmirror.com"
        cmd, _ = dep_hub._build_install_cmd("npm", "@scope/pkg@1.0.0", extra, hit)
        assert "--registry" in cmd and "@scope/pkg@1.0.0" in cmd

    def test_offline_hit_uses_find_links(self, shared, monkeypatch, tmp_path):
        odir = tmp_path / "bundle" / "pip"
        odir.mkdir(parents=True)
        wheel = odir / "some_pkg-1.0.0-py3-none-any.whl"
        wheel.write_bytes(b"fake")
        monkeypatch.setenv("COAPIS_OFFLINE_DIR", str(tmp_path / "bundle"))
        source, extra, hit = dep_hub._resolve_source("pip", "some-pkg>=1.0")
        assert source == "offline_dir"
        assert hit == wheel
        cmd, _ = dep_hub._build_install_cmd("pip", "some-pkg", extra, hit)
        assert "--no-index" in cmd and "--find-links" in cmd
        assert str(wheel) in cmd

    def test_offline_mode_npm_uses_offline_flag(self, shared, monkeypatch):
        monkeypatch.setenv("COAPIS_OFFLINE", "1")
        cmd, _ = dep_hub._build_install_cmd("npm", "some-pkg", None, None)
        assert "--offline" in cmd


# ---------------------------------------------------------------------------
# 安装入口行为
# ---------------------------------------------------------------------------

class TestInstallSync:
    def test_invalid_manager(self, shared):
        r = dep_hub.install_package_sync("requests", manager="cargo")
        assert r["ok"] is False and r["status"] == "invalid"

    def test_invalid_spec_rejected(self, shared):
        r = dep_hub.install_package_sync("rm -rf /; evil")
        assert r["ok"] is False and r["status"] == "invalid"

    def test_already_installed_skips(self, shared, monkeypatch):
        monkeypatch.setattr(dep_hub, "is_dist_installed", lambda m, s: True)
        calls: list = []
        _patch_run(monkeypatch, calls)
        r = dep_hub.install_package_sync("requests")
        assert r["ok"] is True and r["status"] == "already_installed"
        assert calls == []  # 不应触达 subprocess

    def test_offline_missing_package_reports_list(self, shared, monkeypatch, tmp_path):
        monkeypatch.setenv("COAPIS_OFFLINE", "1")
        monkeypatch.setenv("COAPIS_OFFLINE_DIR", str(tmp_path / "empty-bundle"))
        (tmp_path / "empty-bundle").mkdir()
        monkeypatch.setattr(dep_hub, "is_dist_installed", lambda m, s: False)
        calls: list = []
        _patch_run(monkeypatch, calls)
        r = dep_hub.install_package_sync("wecom-aibot-python-sdk>=1.0.0")
        assert r["ok"] is False
        assert r["status"] == "missing_offline"
        assert "coapis deps export" in r["detail"]
        assert calls == []  # 离线模式绝不打公网

    def test_offline_mode_without_dir_never_hits_network(self, shared, monkeypatch):
        # 2026-12-27 真流量抓到的回归：COAPIS_OFFLINE=1 但未配 OFFLINE_DIR
        # 时旧实现漏到 pypi 源；离线模式必须无条件返回 missing_offline
        monkeypatch.setenv("COAPIS_OFFLINE", "1")
        monkeypatch.setattr(dep_hub, "is_dist_installed", lambda m, s: False)
        calls: list = []
        _patch_run(monkeypatch, calls)
        r = dep_hub.install_package_sync("any-pkg-not-local")
        assert r["ok"] is False
        assert r["status"] == "missing_offline"
        assert calls == []

    def test_successful_install_records_state(self, shared, monkeypatch):
        monkeypatch.setattr(dep_hub, "is_dist_installed", lambda m, s: False)
        calls: list = []
        _patch_run(monkeypatch, calls, _FakeProc(0, stdout="Successfully installed"))
        r = dep_hub.install_package_sync("requests>=2.31", actor="test")
        assert r["ok"] is True and r["status"] == "installed"
        assert len(calls) == 1 and "--user" in calls[0]
        state = dep_hub.load_install_state()
        entry = state["packages"]["pip:requests>=2.31"]
        assert entry["status"] == "installed"
        assert entry["actor"] == "test"
        assert entry["installed_at"]
        # 审计日志存在
        assert (shared / "state" / "install.log").is_file()

    def test_failed_install_records_detail(self, shared, monkeypatch):
        monkeypatch.setattr(dep_hub, "is_dist_installed", lambda m, s: False)
        calls: list = []
        _patch_run(monkeypatch, calls, _FakeProc(1, stderr="boom"))
        r = dep_hub.install_package_sync("no-such-pkg-xyz")
        assert r["ok"] is False and r["status"] == "failed"
        assert "boom" in r["detail"]
        state = dep_hub.load_install_state()
        assert state["packages"]["pip:no-such-pkg-xyz"]["status"] == "failed"

    def test_lock_file_created(self, shared, monkeypatch):
        monkeypatch.setattr(dep_hub, "is_dist_installed", lambda m, s: False)
        calls: list = []
        _patch_run(monkeypatch, calls)
        dep_hub.install_package_sync("requests")
        locks = list((shared / "state" / "locks").glob("*.lock"))
        assert len(locks) == 1


# ---------------------------------------------------------------------------
# 白名单治理
# ---------------------------------------------------------------------------

class TestWhitelist:
    def test_off_allows_silently(self, shared, monkeypatch):
        monkeypatch.setenv("COAPIS_DEP_WHITELIST_MODE", "off")
        allowed, reason = dep_hub.check_whitelist("pip", "anything")
        assert allowed and reason == ""

    def test_default_mode_is_audit(self, shared):
        # 拍板 2026-12-27：不配任何环境变量，默认 audit
        assert dep_hub.whitelist_mode() == "audit"

    def test_declared_dep_in_patterns(self, shared):
        pats = dep_hub._whitelist_patterns()
        assert any("wecom-aibot" in p for p in pats)

    def test_enforce_allows_declared_channel_dep(self, shared, monkeypatch):
        # 白名单 enforce 下，声明清单内的频道依赖天然放行
        monkeypatch.setenv("COAPIS_DEP_WHITELIST_MODE", "enforce")
        monkeypatch.setenv("COAPIS_DEP_WHITELIST", "requests")
        allowed, _ = dep_hub.check_whitelist("pip", "wecom-aibot-python-sdk>=1.0.0")
        assert allowed is True

    def test_audit_allows_but_records(self, shared, monkeypatch):
        monkeypatch.setenv("COAPIS_DEP_WHITELIST_MODE", "audit")
        allowed, _ = dep_hub.check_whitelist("pip", "sneaky-pkg", actor="t")
        assert allowed is True
        state = dep_hub.load_install_state()
        assert state["packages"]["pip:sneaky-pkg"]["status"] == "audit_violation"

    def test_enforce_rejects_offlist(self, shared, monkeypatch):
        monkeypatch.setenv("COAPIS_DEP_WHITELIST_MODE", "enforce")
        monkeypatch.setenv("COAPIS_DEP_WHITELIST", "requests, @scope/*")
        r = dep_hub.install_package_sync("evil-pkg", actor="t")
        assert r["ok"] is False and r["status"] == "rejected"
        assert "白名单" in r["detail"]

    def test_enforce_allows_onlist_glob(self, shared, monkeypatch):
        monkeypatch.setenv("COAPIS_DEP_WHITELIST_MODE", "enforce")
        monkeypatch.setenv("COAPIS_DEP_WHITELIST", "requests")
        monkeypatch.setattr(dep_hub, "is_dist_installed", lambda m, s: True)
        r = dep_hub.install_package_sync("requests>=2.31")
        assert r["status"] == "already_installed"  # 过了白名单闸


# ---------------------------------------------------------------------------
# MCP stdio 预检（P0-4）
# ---------------------------------------------------------------------------

class TestMcpPreflight:
    def test_missing_command_recorded(self, shared, tmp_path, monkeypatch):
        from coapis.app.mcp.manager import MCPClientManager

        cfg = SimpleNamespace(
            transport="stdio", command="definitely-not-a-real-cmd", args=[],
        )
        MCPClientManager._preflight_stdio("bad-client", cfg)
        state = dep_hub.load_install_state()
        entry = state["packages"].get("mcp:bad-client")
        assert entry and entry["status"] == "preflight_failed"
        assert "definitely-not-a-real-cmd" in entry["detail"]

    def test_existing_command_no_record(self, shared):
        from coapis.app.mcp.manager import MCPClientManager

        cfg = SimpleNamespace(transport="stdio", command="sh", args=[])
        MCPClientManager._preflight_stdio("ok-client", cfg)
        state = dep_hub.load_install_state()
        assert "mcp:ok-client" not in state.get("packages", {})

    def test_http_transport_skipped(self, shared):
        from coapis.app.mcp.manager import MCPClientManager

        cfg = SimpleNamespace(transport="streamable_http", command="", args=[])
        MCPClientManager._preflight_stdio("http-client", cfg)
        state = dep_hub.load_install_state()
        assert "packages" not in dep_hub.load_install_state() or \
            "mcp:http-client" not in dep_hub.load_install_state()["packages"]


# ---------------------------------------------------------------------------
# 频道路由聚合
# ---------------------------------------------------------------------------

class TestChannelRoutes:
    def test_status_structure(self, shared, monkeypatch):
        monkeypatch.setattr(
            dep_hub, "is_dist_installed",
            lambda m, s: "wechatpy" in s,
        )
        data = dep_hub.get_channels_deps_status()
        assert "wecom" in data["channels"]
        weixin = data["channels"]["weixin"]
        assert weixin["all_installed"] is True
        assert weixin["missing"] == []
        discord = data["channels"]["discord"]
        assert discord["all_installed"] is False
        assert len(discord["missing"]) >= 1
        assert data["shared_runtime"] == str(shared)
        assert data["offline_mode"] is False

    def test_install_channel_unknown(self, shared):
        r = dep_hub.install_channel_deps_sync("no-such-channel")
        assert r["ok"] is False and "未知频道" in r["error"]

    def test_install_channel_iterates_deps(self, shared, monkeypatch):
        seen: list = []

        def fake_install(spec, manager="pip", timeout=300, actor="api", version=None):
            seen.append(spec)
            return {"ok": True, "manager": manager, "spec": spec,
                    "status": "installed", "detail": "", "source": "pypi"}

        monkeypatch.setattr(dep_hub, "install_package_sync", fake_install)
        r = dep_hub.install_channel_deps_sync("wecom", actor="t")
        assert r["ok"] is True
        assert seen == dep_hub._channel_dependencies()["wecom"]


# ---------------------------------------------------------------------------
# 离线 bundle：export / import
# ---------------------------------------------------------------------------

class TestBundle:
    def test_export_writes_manifest_and_files(self, shared, monkeypatch, tmp_path):
        out = tmp_path / "bundle"

        def fake_run(cmd, *args, **kwargs):
            # 模拟 pip download / npm pack 的产物落盘
            if cmd[1:3] == ["-m", "pip"] or "download" in cmd:
                d = Path(cmd[cmd.index("-d") + 1])
                (d / "requests-2.31.0-py3-none-any.whl").write_bytes(b"x")
            elif "pack" in cmd:
                d = Path(cmd[cmd.index("--pack-destination") + 1])
                (d / "some-pkg-1.0.0.tgz").write_bytes(b"y")
            return _FakeProc(0)

        monkeypatch.setattr(dep_hub.subprocess, "run", fake_run)
        r = dep_hub.export_deps_sync(str(out), [
            {"manager": "pip", "spec": "requests>=2.31", "channel": "console"},
            {"manager": "npm", "spec": "some-pkg@1.0.0"},
        ])
        assert r["ok"] is True and r["exported"] == 2
        manifest = json.loads((out / "manifest.json").read_text())
        assert len(manifest["entries"]) == 2
        pip_entry = manifest["entries"][0]
        assert pip_entry["ok"] and pip_entry["channel"] == "console"
        assert pip_entry["files"][0]["sha256"]

    def test_import_filters_by_channel(self, shared, monkeypatch, tmp_path):
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        (bundle / "manifest.json").write_text(json.dumps({
            "entries": [
                {"manager": "pip", "spec": "pkg-a", "ok": True, "channel": "wecom"},
                {"manager": "pip", "spec": "pkg-b", "ok": True, "channel": "discord"},
                {"manager": "pip", "spec": "pkg-bad", "ok": False},
            ],
        }))
        seen: list = []

        def fake_install(spec, manager="pip", timeout=300, actor="api", version=None):
            seen.append(spec)
            return {"ok": True, "manager": manager, "spec": spec,
                    "status": "installed", "detail": "", "source": "offline_dir"}

        monkeypatch.setattr(dep_hub, "install_package_sync", fake_install)
        r = dep_hub.import_deps_sync(str(bundle), only_channel="wecom")
        assert seen == ["pkg-a"]
        assert r["ok"] is True and r["imported"] == 1

    def test_import_requires_manifest(self, shared, tmp_path):
        r = dep_hub.import_deps_sync(str(tmp_path))
        assert r["ok"] is False and "manifest" in r["error"]


# ---------------------------------------------------------------------------
# sys.path 注入
# ---------------------------------------------------------------------------

class TestPathInjection:
    def test_injects_shared_site_packages(self, shared, monkeypatch):
        sp = (
            shared / "lib" / f"python{__import__('sys').version_info.major}"
            f".{__import__('sys').version_info.minor}" / "site-packages"
        )
        sp.mkdir(parents=True)
        marker = str(sp)
        monkeypatch.setattr("sys.path", [p for p in __import__("sys").path if p != marker])
        dep_hub._ensure_shared_on_path()
        assert marker in __import__("sys").path

    def test_noop_when_dir_missing(self, shared, monkeypatch):
        before = list(__import__("sys").path)
        dep_hub._ensure_shared_on_path()
        assert __import__("sys").path == before