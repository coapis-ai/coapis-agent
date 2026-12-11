"""base64 附件落盘后缀嗅探回归测试。

根因：download_file_from_base64 对无 filename 的 base64 块用 file_{md5}
命名（无扩展名），view_image 等工具按扩展名判格式 → 报 "not a supported
image format" → agent 死循环重试。同文件 _guess_suffix_from_file_content
早已存在但 base64 路径没用（URL 路径 download_file_from_url 在用）。

修法：落盘后若仍无后缀，按魔数嗅探补后缀（与 URL 路径同款兜底）。
"""
import base64
import zlib
from pathlib import Path

from coapis.agents.utils.file_handling import download_file_from_base64

# 1x1 透明 PNG（合法魔数 + 完整结构）
PNG_1PX = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)
PNG_B64 = base64.b64encode(PNG_1PX).decode()


class TestBase64SuffixSniff:
    def test_png_gets_suffix(self, tmp_path):
        p = Path(
            __import__("asyncio").run(
                download_file_from_base64(PNG_B64, download_dir=str(tmp_path)),
            ),
        )
        assert p.suffix == ".png", f"PNG 应嗅探出 .png，实际 {p.suffix!r}"
        assert p.name.startswith("file_")
        assert p.read_bytes() == PNG_1PX

    def test_known_filename_not_overridden(self, tmp_path):
        p = Path(
            __import__("asyncio").run(
                download_file_from_base64(
                    PNG_B64,
                    filename="my pic.png",
                    download_dir=str(tmp_path),
                ),
            ),
        )
        assert p.name == "my pic.png"

    def test_unknown_content_keeps_hash_name(self, tmp_path):
        # 无魔数可识别的内容：保持 file_{md5} 原名，不硬塞后缀
        blob = base64.b64encode(zlib.compress(b"random-not-a-known-format")).decode()
        p = Path(
            __import__("asyncio").run(
                download_file_from_base64(blob, download_dir=str(tmp_path)),
            ),
        )
        assert p.suffix == ""
        assert p.name.startswith("file_")

    def test_gif_gets_suffix(self, tmp_path):
        gif = b"GIF89a" + b"\x00" * 32
        p = Path(
            __import__("asyncio").run(
                download_file_from_base64(
                    base64.b64encode(gif).decode(),
                    download_dir=str(tmp_path),
                ),
            ),
        )
        assert p.suffix == ".gif"

    def test_default_dir_is_downloads(self, tmp_path, monkeypatch):
        import coapis.agents.utils.file_handling as fh

        monkeypatch.setattr(fh, "get_current_workspace_dir", lambda: tmp_path)
        p = Path(
            __import__("asyncio").run(download_file_from_base64(PNG_B64)),
        )
        assert p.parent.name == "downloads"
        assert p.parent.parent == tmp_path
        assert p.suffix == ".png"