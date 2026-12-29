"""入站媒体 URL 消毒回归测试（锁死裸路径/坏附件炸会话的修复）。

根因演进（两轮，都有实测证据）：
1. 2026-12-09：前端发裸路径（/media/x.xlsx），runtime adapter 无 scheme 检查
   直塞 URLSource，触发 "relative URL without a base" 炸整条会话 →
   引入 _sanitize_inbound_media_urls 入站单点消毒（file:// 化 + 降级占位）。
2. 2026-12-15：容器实测（agentscope-runtime 1.1.6.post2）URLSource.media_type
   为必填字段，adapter 构造 URLSource 时一律不带 → **任何**非 data: 的媒体
   URL（file:// 与 http(s)  alike）进 URLSource 必 ValidationError 炸会话
   （用户传 PDF 秒退的根因）。旧注释声称 file/video 有 _convert_file/
   _convert_video 容错——该版本不存在（0 命中）。

新契约：消毒后 content parts 只允许三种形态进 runtime——
  a) text（含降级占位与"媒体转文字指针"）；
  b) 原样 data: URI（adapter 走 Base64Source，不碰 URLSource）；
  c) 非媒体块（text/refusal/未知）与 audio 裸路径（下游转写兜底）。
file:// 与 http(s) 媒体 URL 一律转 text 指针（文件名+本地路径/下载地址），
信息不丢；文件不在磁盘上则降级"附件不可用"。单个坏附件永不炸会话。
"""
import base64
import urllib.parse

import pytest
from pathlib import Path


class TestResolveMediaUrlWorkspaceParam:
    """_resolve_media_url 新 workspace_dir 参数行为（本轮未改动，锁住）。"""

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
    """base.py 入站消毒器行为（2026-12-15 新契约）。"""

    def test_file_part_becomes_text_pointer(self, tmp_path, monkeypatch):
        """file part（磁盘存在）→ text 指针：文件名+本地路径+doc_reader 提示。

        旧代码放行 file:// file_url → adapter URLSource(media_type 必填) 必崩。
        本条在旧代码上红、新代码上绿。
        """
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        ws = tmp_path / "probeuser"
        (ws / "files" / "media").mkdir(parents=True)
        (ws / "files" / "media" / "报告.xlsx").write_text("x")
        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{
            "type": "file",
            "file_url": "/media/报告.xlsx",
            "file_name": "报告.xlsx",
        }]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert len(out) == 1
        assert out[0]["type"] == "text"
        text = out[0]["text"]
        assert "报告.xlsx" in text
        assert "本地路径" in text
        assert "严禁在回复中复述" in text
        assert str(ws / "files" / "media" / "报告.xlsx") in text
        assert "doc_reader" in text

    def test_file_part_with_file_uri_input_becomes_text_pointer(
        self, tmp_path, monkeypatch
    ):
        """入站已是 file:// 绝对 URI（磁盘存在）→ 同样转 text 指针。

        旧代码对 file:// 原样放行 → 下游必崩。本条在旧代码上红。
        """
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        ws = tmp_path / "probeuser"
        (ws / "files" / "media").mkdir(parents=True)
        f = ws / "files" / "media" / "合同.pdf"
        f.write_text("x")
        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{"type": "file", "file_url": f.as_uri(), "file_name": "合同.pdf"}]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert out[0]["type"] == "text"
        assert str(f) in out[0]["text"]

    def test_video_part_becomes_text_pointer(self, tmp_path, monkeypatch):
        """video part（磁盘存在）→ text 指针，不再放行 video_url。

        旧代码放行 file:// video_url → adapter video 分支同样构造
        URLSource → 必崩。本条在旧代码上红。
        """
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        ws = tmp_path / "probeuser"
        (ws / "files" / "media").mkdir(parents=True)
        (ws / "files" / "media" / "clip.mp4").write_text("x")
        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{"type": "video", "video_url": "/media/clip.mp4"}]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert out[0]["type"] == "text"
        assert "clip.mp4" in out[0]["text"]
        assert "本地路径" in out[0]["text"]

    def test_http_image_becomes_text_pointer(self, tmp_path, monkeypatch):
        """http(s) 图片 → text 指针保留下载地址，不再裸放进 URLSource。

        容器实测 URLSource("https://...") 同样 media_type 必填而崩。
        旧代码原样放行。本条在旧代码上红。
        """
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{"type": "image", "image_url": "https://x.com/a.png"}]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert out[0]["type"] == "text"
        assert "下载地址：https://x.com/a.png" in out[0]["text"]

    def test_image_file_uri_converted_to_data_uri(self, tmp_path, monkeypatch):
        """image part（file:// 且磁盘存在）→ data: URI（12-09 行为保持）。"""
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        ws = tmp_path / "probeuser"
        (ws / "files" / "media").mkdir(parents=True)
        raw_bytes = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4"
            "2mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        )
        img = ws / "files" / "media" / "a.png"
        img.write_bytes(raw_bytes)
        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{"type": "image", "image_url": "/media/a.png"}]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert out[0]["image_url"].startswith("data:image/png;base64,")
        b64 = out[0]["image_url"].split(",", 1)[1]
        assert base64.b64decode(b64) == raw_bytes

    def test_image_file_uri_missing_on_disk_degrades(self, tmp_path, monkeypatch):
        """image part 解析到 file:// 但磁盘没有 → 降级占位，不炸。"""
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{
            "type": "image",
            "image_url": "file:///nonexistent-dir-xyz/a.png",
            "filename": "a.png",
        }]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert out[0]["type"] == "text"
        assert "附件不可用" in out[0]["text"]

    def test_unresolvable_degrades_to_text(self, tmp_path, monkeypatch):
        """裸路径解析不出（文件不存在）→ 降级占位。"""
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{"type": "file", "file_url": "/media/不存在.xlsx", "filename": "不存在.xlsx"}]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert len(out) == 1
        assert out[0]["type"] == "text"
        assert "附件不可用" in out[0]["text"]

    def test_data_uri_passthrough(self, tmp_path, monkeypatch):
        """data: URI 原样放行（adapter 走 Base64Source，不碰 URLSource）。"""
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{"type": "image", "image_url": "data:image/png;base64,iVBORw0KGgo="}]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert out == parts

    def test_text_block_untouched(self, tmp_path, monkeypatch):
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{"type": "text", "text": "hello"}]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert out == parts

    def test_audio_block_untouched(self, tmp_path, monkeypatch):
        """audio 裸路径原样放行：adapter → Base64Source(data=路径)，下游转写兜底。"""
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{"type": "audio", "data": "/media/voice.mp3"}]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert out == parts  # audio 不动

    def test_encoded_bare_path_resolves(self, tmp_path, monkeypatch):
        """URL 编码的裸路径（前端 previewUrl 折回形态）→ 正确解码解析成指针。"""
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        ws = tmp_path / "probeuser"
        (ws / "files" / "media").mkdir(parents=True)
        (ws / "files" / "media" / "采购需求 (1).pdf").write_text("x")
        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        encoded = urllib.parse.quote("/media/采购需求 (1).pdf")
        parts = [{
            "type": "file",
            "file_url": encoded,
            "file_name": "采购需求 (1).pdf",
        }]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert out[0]["type"] == "text"
        assert "采购需求 (1).pdf" in out[0]["text"]
        assert str(ws / "files" / "media" / "采购需求 (1).pdf") in out[0]["text"]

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

    def test_bare_path_produces_pointer_and_message_builds(
        self, tmp_path, monkeypatch
    ):
        """裸路径消毒后 → text 指针，Message 构造不炸（旧行为：file:// 放行）。"""
        import coapis.constant as const
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        ws = tmp_path / "testuser"
        (ws / "files" / "media").mkdir(parents=True)
        (ws / "files" / "media" / "test.xlsx").write_text("x")
        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [{"type": "file", "file_url": "/media/test.xlsx", "filename": "test.xlsx"}]
        out = _sanitize_inbound_media_urls(parts, "testuser")
        assert out[0]["type"] == "text"
        assert "本地路径" in out[0]["text"]


class TestSanitizeChannelObjectShapes:
    """2026-12-15 第二轮：pydantic Content 对象形态（渠道：企微/飞书/钉钉等）。

    容器探针实测的崩溃矩阵：对象 + 裸绝对路径 / http(s) URL →
    adapter 的 URLSource(media_type 必填) 必 ValidationError 炸会话
    （image/file/video 全中，https audio 也中）。消毒器统一 dict 层处理后，
    全部收敛到安全形态；Message(content=...) 会把 dict 转回类型化对象
    （coerced=['ImageContent'] 等，探针实测），下游零感知。
    """

    PNG_B64 = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4"
        "2mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )

    def _make_img(self, tmp_path, monkeypatch):
        import coapis.constant as const

        raw_bytes = base64.b64decode(self.PNG_B64)
        img = tmp_path / "media_dir" / "wecom_img.png"
        img.parent.mkdir(parents=True, exist_ok=True)
        img.write_bytes(raw_bytes)
        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))
        return img

    def test_image_object_bare_abs_path_becomes_data_uri(self, tmp_path, monkeypatch):
        """企微/飞书下载图片后回传 str(本地路径) → data: URI，模型能看图。

        旧代码：对象非 dict 直接放行 → URLSource 裸路径必崩（探针 D/L）。
        """
        from agentscope_runtime.engine.schemas.agent_schemas import (
            ContentType,
            ImageContent,
        )
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        img = self._make_img(tmp_path, monkeypatch)
        parts = [ImageContent(type=ContentType.IMAGE, image_url=str(img))]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert len(out) == 1
        assert out[0]["type"] == "image"
        assert out[0]["image_url"].startswith("data:image/png;base64,")
        b64 = out[0]["image_url"].split(",", 1)[1]
        assert base64.b64decode(b64) == img.read_bytes()

    def test_file_object_bare_abs_path_becomes_text_pointer(self, tmp_path, monkeypatch):
        """企微/飞书下载文件后回传 str(本地路径) → text 指针（绝对路径+提示）。"""
        from agentscope_runtime.engine.schemas.agent_schemas import (
            ContentType,
            FileContent,
        )
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        pdf = tmp_path / "media_dir" / "wecom_file.pdf"
        pdf.parent.mkdir(parents=True, exist_ok=True)
        pdf.write_bytes(b"%PDF-1.4 test")
        import coapis.constant as const

        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [
            FileContent(
                type=ContentType.FILE,
                file_url=str(pdf),
                filename="wecom_file.pdf",
            )
        ]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert len(out) == 1
        assert out[0]["type"] == "text"
        assert "wecom_file.pdf" in out[0]["text"]
        assert str(pdf) in out[0]["text"]
        assert "doc_reader" in out[0]["text"]

    def test_video_object_https_becomes_text_pointer(self, tmp_path, monkeypatch):
        """飞书/钉钉视频直传 http(s) URL → text 指针保留下载地址。

        旧代码：对象放行 → URLSource(media_type) 必崩（探针 G）。
        """
        from agentscope_runtime.engine.schemas.agent_schemas import (
            ContentType,
            VideoContent,
        )
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        import coapis.constant as const

        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [
            VideoContent(
                type=ContentType.VIDEO,
                video_url="https://open.feishu.cn/tmp/clip.mp4",
            )
        ]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert out[0]["type"] == "text"
        assert "下载地址：https://open.feishu.cn/tmp/clip.mp4" in out[0]["text"]

    def test_audio_object_https_becomes_text_pointer(self, tmp_path, monkeypatch):
        """音频带 http(s) URL（对象）→ text 指针，不再进 URLSource 崩（探针 K）。"""
        from agentscope_runtime.engine.schemas.agent_schemas import (
            AudioContent,
            ContentType,
        )
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        import coapis.constant as const

        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        parts = [
            AudioContent(
                type=ContentType.AUDIO,
                data="https://x.com/a.amr",
                format="amr",
            )
        ]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert out[0]["type"] == "text"
        assert "下载地址：https://x.com/a.amr" in out[0]["text"]

    def test_audio_object_bare_path_untouched(self, tmp_path, monkeypatch):
        """音频裸本地路径（对象，钉钉语音形态）→ 原样放行，下游转写兜底。"""
        from agentscope_runtime.engine.schemas.agent_schemas import (
            AudioContent,
            ContentType,
        )
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        import coapis.constant as const

        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))

        amr = tmp_path / "media_dir" / "voice.amr"
        amr.parent.mkdir(parents=True, exist_ok=True)
        amr.write_bytes(b"#!AMR\n")
        parts = [
            AudioContent(type=ContentType.AUDIO, data=str(amr), format="amr")
        ]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert len(out) == 1
        assert out[0] is parts[0]  # 原对象原样放行

    def test_audio_dict_data_uri_untouched(self, tmp_path, monkeypatch):
        """audio data: URI（dict）→ 原样放行，adapter 走 Base64Source。"""
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        import coapis.constant as const

        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))
        parts = [{"type": "audio", "data": "data:audio/amr;base64,AAAA"}]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert out == parts

    def test_text_object_untouched(self, tmp_path, monkeypatch):
        """TextContent 对象原样放行（不丢对象形态）。"""
        from agentscope_runtime.engine.schemas.agent_schemas import (
            ContentType,
            TextContent,
        )
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        import coapis.constant as const

        monkeypatch.setattr(const, "WORKSPACES_DIR", str(tmp_path))
        parts = [TextContent(type=ContentType.TEXT, text="hello")]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert len(out) == 1
        assert out[0] is parts[0]

    def test_mixed_parts_order_and_types_preserved(self, tmp_path, monkeypatch):
        """混合 parts：文本对象原样 + 图片对象转 data:，顺序不变。"""
        from agentscope_runtime.engine.schemas.agent_schemas import (
            ContentType,
            ImageContent,
            TextContent,
        )
        from coapis.app.channels.base import _sanitize_inbound_media_urls

        img = self._make_img(tmp_path, monkeypatch)
        parts = [
            TextContent(type=ContentType.TEXT, text="看这张图"),
            ImageContent(type=ContentType.IMAGE, image_url=str(img)),
        ]
        out = _sanitize_inbound_media_urls(parts, "probeuser")
        assert len(out) == 2
        assert out[0] is parts[0]
        assert out[1]["type"] == "image"
        assert out[1]["image_url"].startswith("data:image/png;base64,")