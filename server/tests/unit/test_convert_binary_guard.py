# -*- coding: utf-8 -*-
"""二进制源文件防呆测试：md→docx/pdf 转换必须拒收二进制文档。

背景（2026-12-10 文档全格式体检抓到）：
1. 低危——docx/pptx/xlsx 是 ZIP 容器（PK\x03\x04），旧实现直接
   ``read_text(errors="replace")`` 喂给转换器，产出一个"成功"的
   乱码 PDF 且不报任何错。
2. 中危——系统提示词声称可转 xlsx，镜像里没有 LibreOffice，
   实际必失败。提示词已改为只承诺 docx/pdf。

本测试锁死：转换入口对二进制源前置报错（不落任何产物），
纯文本/Markdown 源照常通过，提示词不再谎称支持 xlsx。
"""
import pytest

from coapis.utils.md_converter import (
    MdConversionError,
    SUPPORTED_TARGETS,
    convert_file,
)

MD_OK = "# 标题\n\n正文段落。\n"


def _write(tmp_path, name: str, data: bytes):
    p = tmp_path / name
    p.write_bytes(data)
    return p


# ---------------------------------------------------------------------------
# 二进制源必须拒收，且不得留下产物
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,data",
    [
        # ZIP 容器：docx / xlsx / pptx 同签名
        ("report.docx", b"PK\x03\x04" + b"\x00" * 32 + b"fake docx body"),
        ("book.xlsx", b"PK\x03\x04" + b"\x00" * 32 + b"fake xlsx body"),
        ("deck.pptx", b"PK\x03\x04" + b"\x00" * 32 + b"fake pptx body"),
        # PDF 自身
        ("old.pdf", b"%PDF-1.7\n% fake pdf\n"),
        # OLE2 复合文档：旧版 .doc / .xls
        ("legacy.doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 24),
        # 含 NUL 的任意二进制
        ("blob.bin", b"\x00\x01\x02\x03" + bytes(range(256))),
    ],
)
@pytest.mark.parametrize("target", ["pdf", "docx"])
def test_binary_source_rejected(tmp_path, name, data, target):
    src = _write(tmp_path, name, data)
    before = sorted(p.name for p in tmp_path.iterdir())
    before_mtime = src.stat().st_mtime_ns
    with pytest.raises(MdConversionError) as ei:
        convert_file(src, target)
    msg = str(ei.value)
    assert "二进制文档" in msg
    assert "markdown" in msg
    # 源文件原样保留（未被改写），且目录里不得新增任何"转换成功"的产物
    assert src.stat().st_mtime_ns == before_mtime
    after = sorted(p.name for p in tmp_path.iterdir())
    assert after == before


def test_rejected_before_output_written(tmp_path):
    """显式指定 out_path 时同样不落盘。"""
    src = _write(tmp_path, "deck.pptx", b"PK\x03\x04" + b"\x00" * 16)
    out = tmp_path / "should-not-exist.pdf"
    with pytest.raises(MdConversionError):
        convert_file(src, "pdf", out)
    assert not out.exists()


# ---------------------------------------------------------------------------
# 正常文本源不受影响（防呆不误伤）
# ---------------------------------------------------------------------------


def test_markdown_source_still_converts(tmp_path):
    src = _write(tmp_path, "note.md", MD_OK.encode("utf-8"))
    result = convert_file(src, "docx")
    assert result.name == "note.docx"
    assert result.read_bytes()[:2] == b"PK"


def test_markdown_to_pdf_still_converts(tmp_path):
    pytest.importorskip("reportlab")
    src = _write(tmp_path, "note.md", MD_OK.encode("utf-8"))
    result = convert_file(src, "pdf")
    assert result.name == "note.pdf"
    assert result.read_bytes()[:4] == b"%PDF"


# ---------------------------------------------------------------------------
# 工具层描述与系统提示词不得再谎称支持 xlsx→pdf
# ---------------------------------------------------------------------------


def test_convert_tool_description_no_false_claim():
    import coapis.agents.tools.file_convert  # noqa: F401  (trigger registration)
    from coapis.agents.tools.registry import _registry

    reg = _registry["convert_file"]
    desc = reg.description
    assert "源文件须为 markdown/文本" in desc
    assert "docx/pdf/xlsx" not in desc


@pytest.mark.parametrize(
    "const_name",
    [
        "_FILE_OPERATION_DIRECTIVE_ZH",
        "_FILE_OPERATION_DIRECTIVE_EN",
        "_FILE_OPERATION_DIRECTIVE_RU",
    ],
)
def test_prompt_directives_only_promise_docx_pdf(const_name):
    import coapis.agents.prompt as prompt_mod

    text = getattr(prompt_mod, const_name)
    assert "docx/pdf" in text  # zh 用全角括号、en/ru 用半角，只核格式对
    assert "docx/pdf/xlsx" not in text


def test_supported_targets_unchanged():
    assert SUPPORTED_TARGETS == ("docx", "pdf")