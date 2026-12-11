# -*- coding: utf-8 -*-
"""file_preview 中文文件名 500 的回归测试（2026-12-11 根因修复）。

根因：``_content_disposition`` 把原始文件名直接塞进 ``Content-Disposition``，
而 starlette 的 ``init_headers`` 用 latin-1 编码 header 值 → 中文文件名
（如 ``AI_Agent技术总结报告.docx``）直接 ``UnicodeEncodeError`` → 预览接口 500。

修法：RFC 5987/6266 —— ASCII 兜底放 ``filename=``，真名 percent-encode 后放
``filename*=utf-8''``；纯 ASCII 名字保持原样（兼容性最大）。
"""
from __future__ import annotations

from urllib.parse import unquote

from coapis.app.routers.file_preview import (
    _attachment_response,
    _content_disposition,
)

CJK_NAME = "AI_Agent技术总结报告.docx"


class TestContentDisposition:
    def test_inline_returns_empty(self):
        # inline 模式根本不发 Content-Disposition（浏览器内联渲染），中文也安全
        assert _content_disposition("inline", CJK_NAME) == {}

    def test_ascii_name_plain_form(self):
        headers = _content_disposition("download", "report.docx")
        assert headers == {
            "Content-Disposition": 'attachment; filename="report.docx"'
        }

    def test_cjk_name_is_latin1_encodable(self):
        # 原崩溃点：header 值 latin-1 编码。现在必须不抛。
        value = _content_disposition("download", CJK_NAME)["Content-Disposition"]
        value.encode("latin-1")  # 若含非 latin-1 字符这里会抛 UnicodeEncodeError

    def test_cjk_name_rfc5987_form(self):
        value = _content_disposition("download", CJK_NAME)["Content-Disposition"]
        assert value.startswith("attachment; ")
        marker = "filename*=utf-8''"
        assert marker in value
        # 真名可被 percent-decode 无损还原
        assert unquote(value.split(marker, 1)[1]) == CJK_NAME

    def test_cjk_ascii_fallback_present(self):
        value = _content_disposition("download", CJK_NAME)["Content-Disposition"]
        # filename= 兜底段必须纯 ASCII（非 ASCII 字符被 ? 替换）
        fallback = value.split('filename="', 1)[1].split('"', 1)[0]
        fallback.encode("ascii")


class TestAttachmentResponseCjk:
    def test_build_response_with_cjk_filename(self, tmp_path):
        # 集成回归：FileResponse 构造内部就会跑 init_headers——旧代码在这
        # 一步直接 UnicodeEncodeError（线上表现为 500）。现在必须能构造，
        # 且我们给的 RFC 5987 头不会被 starlette 的 setdefault 兜底覆盖。
        f = tmp_path / CJK_NAME
        f.write_bytes(b"fake docx content")
        resp = _attachment_response(f, None)
        cd = resp.headers["content-disposition"]
        assert cd.startswith("attachment")
        marker = "filename*=utf-8''"
        assert marker in cd
        assert unquote(cd.split(marker, 1)[1]) == CJK_NAME

    def test_build_response_with_ascii_filename(self, tmp_path):
        f = tmp_path / "report.docx"
        f.write_bytes(b"x")
        resp = _attachment_response(f, None)
        assert (
            resp.headers["content-disposition"]
            == 'attachment; filename="report.docx"'
        )