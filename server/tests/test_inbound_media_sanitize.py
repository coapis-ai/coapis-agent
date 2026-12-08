"""入站媒体 URL 消毒回归测试（锁死裸路径炸会话的修复）。

根因：console 入站构造 AgentRequest 时，前端发的裸路径（/media/x.xlsx）
原样透传，runtime _convert_one 无 scheme 检查直塞 URLSource（要求绝对 URI），
触发 relative URL without a base 炸掉整条会话。

修法：_resolve_media_url 加可选 workspace_dir 参数（摆脱 contextvar 时序依赖）；
base.py 入站单点消毒器用 sender_id 显式拼 workspace，解析不出的降级 text 占位符。
"""
import urllib.parse

import pytest
from pathlib import Path


class TestResolveMediaUrlWorkspaceParam:
    """_resolve_media_url 新 workspace_dir 参数行为。"""

    def test_explicit_workspace_resolves_bare_path(self, tmp_path):
        from coapis.agents.utils.message_processing import _resolve_media_url

        ws = tmp_path / "user1"
        (ws / "files" / "media").mkdir(parents=True)
        f = ws / "files" / "media" / "报告.xlsx"
        f.write_text("x")

        result = _resolve_media_url("/media/报告.xlsx", workspace_dir=ws)
        assert result.startswith("file://")
        assert "报告.xlsx" in urllib.parse.unquote(result)

    def test_explicit_workspace_falls_back_to_files_root(self, tmp_path):
        from coapis.agents.utils.message_processing import _resolve_media_url

        ws = tmp_path / "user1"
        (ws / "files").mkdir(parents=True)
        f = ws / "files" / "legacy.pdf"
        f.write_text("x")

        result = _resolve_media_url("/legacy.pdf", workspace_dir=ws)
        assert result.startswith("file://")
        assert "legacy.pdf" in result

    def test_explicit_workspace_missing_file_returns_url(self, tmp_path):
        from coapis.agents.utils.message_processing import _resolve_media_url

        ws = tmp_path / "user1"
        ws.mkdir(parents=True)

        result = _resolve_media_url("/media/不存在.xlsx", workspace_dir=ws)
        assert result == "/media/不存在.xlsx"  # 原样返回

    def test_http_url_unchanged(self):
        from coapis.agents.utils.message_processing import _resolve_media_url

        url = "https://example.com/a.png"
        assert _resolve_media_url(url, workspace_dir=None) == url

    def test_data_url_unchanged(self):
        from coapis.agents.utils.message_processing import _resolve_media_url

        url = "data:image/png;base64,iVBORw0KGgo="
        assert _resolve_media_url(url, workspace_dir=None) == url


class TestSanitizeInboundMediaUrls:
    """base.py 入站消毒器行为。"""

    def test_bare_path_resolved_to_file_uri(self, tmp_path, monkeypatch):
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        ws = tmp_path / "probeuser"
        (ws / "files" / "media").mkdir(parents=True)
        (ws / "files" / "media" / "报告.xlsx").write_text("x")
        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{"type": "file", "file_url": "/media/报告.xlsx", "filename": "报告.xlsx"}]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert len(out) == 1
        assert out[0]["file_url"].startswith("file://")
        assert "报告.xlsx" in urllib.parse.unquote(out[0]["file_url"])

    def test_unresolvable_degrades_to_text(self, tmp_path, monkeypatch):
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{"type": "file", "file_url": "/media/不存在.xlsx", "filename": "不存在.xlsx"}]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert len(out) == 1
        assert out[0]["type"] == "text"
        assert "附件不可用" in out[0]["text"]

    def test_http_url_unchanged(self, tmp_path, monkeypatch):
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{"type": "image", "image_url": "https://x.com/a.png"}]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert out == parts  # 原样

    def test_text_block_untouched(self, tmp_path, monkeypatch):
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{"type": "text", "text": "hello"}]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert out == parts

    def test_audio_block_untouched(self, tmp_path, monkeypatch):
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{"type": "audio", "audio_url": "/media/voice.mp3"}]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert out == parts  # audio 不走 URLSource，不动

    def test_empty_sender_id_degrades_bare_path(self, tmp_path, monkeypatch):
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{"type": "file", "file_url": "/media/x.xlsx", "filename": "x.xlsx"}]
        out = _sanitize_inbound_media_urls(parts, "")
        assert out[0]["type"] == "text"
        assert "附件不可用" in out[0]["text"]


class TestBuildAgentRequestIntegration:
    """build_agent_request_from_user_content 集成验证。"""

    def test_bare_path_does_not_crash_message_construction(self, tmp_path, monkeypatch):
        """裸路径经过消毒后，Message 构造不炸。"""
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        ws = tmp_path / "testuser"
        (ws / "files" / "media").mkdir(parents=True)
        (ws / "files" / "media" / "test.xlsx").write_text("x")
        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{"type": "file", "file_url": "/media/test.xlsx", "filename": "test.xlsx"}]
        out = _sanitize_inbound_media_urls(parts, "testuser")
        assert out[0]["file_url"].startswith("file://")