"""Preflight → dep_hub offline probe locks (2026-12-29 audit phase-2 #8).

Baseline: _preflight_stdio only checked ``shutil.which(command)``; an npx
client whose package was nowhere on an offline host passed preflight and then
died at connect timeout with a bare log line.
"""
import shutil

import pytest

from coapis.app.mcp.manager import MCPClientManager
from coapis.config.config import MCPClientConfig
from coapis.utils import dep_hub


@pytest.fixture()
def shared(monkeypatch, tmp_path):
    monkeypatch.setenv("COAPIS_SHARED_RUNTIME_DIR", str(tmp_path / "shared"))
    monkeypatch.delenv("COAPIS_OFFLINE", raising=False)
    monkeypatch.delenv("COAPIS_OFFLINE_DIR", raising=False)
    # 确定性：npx 二进制在场，把变量隔离到"包解析"这一层
    monkeypatch.setattr(shutil, "which", lambda c: "/usr/bin/npx")
    return tmp_path


def test_npx_pkg_unresolvable_records_event(shared):
    cfg = MCPClientConfig(name="t", command="npx", args=["-y", "yxbj-mcp"])
    MCPClientManager._preflight_stdio("t_key", cfg)
    state = dep_hub.load_install_state()
    e = state["packages"].get("mcp:t_key")
    assert e is not None
    assert e["status"] == "preflight_failed"
    assert "yxbj-mcp" in e["detail"]
    assert "deps import" in e["detail"]


def test_npx_pkg_installed_records_no_event(shared):
    nm = shared / "shared" / "node" / "lib" / "node_modules" / "yxbj-mcp"
    nm.mkdir(parents=True)
    cfg = MCPClientConfig(name="t", command="npx", args=["yxbj-mcp"])
    MCPClientManager._preflight_stdio("t_key2", cfg)
    state = dep_hub.load_install_state()
    assert "mcp:t_key2" not in state["packages"]


def test_probe_hits_archive(shared):
    arc = shared / "shared" / "offline_archive"
    arc.mkdir(parents=True)
    (arc / "yxbj-mcp-1.0.1.tgz").write_bytes(b"x")
    assert dep_hub.probe_npm_package("yxbj-mcp") == "archive"


def test_probe_none_when_nowhere(shared):
    assert dep_hub.probe_npm_package("definitely-not-a-pkg") is None


def test_probe_installed_shared_first(shared):
    nm = shared / "shared" / "node" / "lib" / "node_modules" / "foo-mcp"
    nm.mkdir(parents=True)
    assert dep_hub.probe_npm_package("foo-mcp") == "installed"


def test_probe_hits_image_archive(shared, monkeypatch):
    img = shared / "img_archive"
    img.mkdir()
    (img / "yxbj-mcp-1.0.1.tgz").write_bytes(b"x")
    monkeypatch.setattr(dep_hub, "IMAGE_OFFLINE_ARCHIVE", img)
    assert dep_hub.probe_npm_package("yxbj-mcp") == "image_archive"


def test_resolve_npm_bin_from_shared_tree(shared):
    base = shared / "shared" / "node" / "lib" / "node_modules" / "yxbj-mcp"
    (base / "dist").mkdir(parents=True)
    (base / "package.json").write_text(
        '{"name": "yxbj-mcp", "bin": {"yxbj-mcp": "dist/cli.js"}}',
        encoding="utf-8",
    )
    (base / "dist" / "cli.js").write_text("#!/usr/bin/env node", encoding="utf-8")
    assert dep_hub.resolve_npm_bin("yxbj-mcp") == str(base / "dist" / "cli.js")


def test_resolve_npm_bin_missing_returns_none(shared):
    assert dep_hub.resolve_npm_bin("no-such-pkg") is None


def test_effective_stdio_spec_rewrites_when_resolvable(shared, monkeypatch):
    from coapis.app.mcp.manager import MCPClientManager

    monkeypatch.setattr(
        dep_hub, "resolve_npm_bin", lambda p: "/opt/bin/yxbj-mcp",
    )
    cfg = MCPClientConfig(name="t", command="npx", args=["-y", "yxbj-mcp"])
    cmd, args = MCPClientManager._effective_stdio_spec(cfg)
    assert cmd == "/opt/bin/yxbj-mcp"
    assert args == []  # -y 与包名都摘掉


def test_effective_stdio_spec_keeps_config_when_unresolvable(shared, monkeypatch):
    from coapis.app.mcp.manager import MCPClientManager

    monkeypatch.setattr(dep_hub, "resolve_npm_bin", lambda p: None)
    cfg = MCPClientConfig(name="t", command="npx", args=["yxbj-mcp"])
    cmd, args = MCPClientManager._effective_stdio_spec(cfg)
    assert cmd == "npx"
    assert args == ["yxbj-mcp"]


def test_effective_stdio_spec_non_npx_untouched(shared):
    from coapis.app.mcp.manager import MCPClientManager

    cfg = MCPClientConfig(name="t", command="node", args=["server.js"])
    cmd, args = MCPClientManager._effective_stdio_spec(cfg)
    assert cmd == "node"
    assert args == ["server.js"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))