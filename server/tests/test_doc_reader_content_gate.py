# -*- coding: utf-8 -*-
"""doc_reader 内容有效性闸测试（2026-12-26 质量审计补迁）。

缺陷背景：markitdown 0.1.10 遇到"扩展名是 docx/xlsx/pptx 但内容不是
zip"的文件不抛异常，而是把字节流按纯文本 dump——垃圾内容冒充解析成功
喂给模型。PDF 同理。修复 = 入口内容闸（_content_gate_error）。
"""
from __future__ import annotations

import pytest

from coapis.agents.tools.doc_reader import _content_gate_error, _doc_reader_core

GARBAGE = b"this is definitely not a document" * 20


# ── helper 单测 ─────────────────────────────────────────────────────

def test_gate_rejects_non_zip_ooxml(tmp_path):
    for ext in (".docx", ".xlsx", ".pptx"):
        f = tmp_path / f"fake{ext}"
        f.write_bytes(GARBAGE)
        err = _content_gate_error(str(f), ext[1:])
        assert err and "zip" in err, ext


def test_gate_rejects_non_pdf(tmp_path):
    f = tmp_path / "fake.pdf"
    f.write_bytes(b"PDF-1.4 missing-percent garbage" + b"\x00" * 40)
    err = _content_gate_error(str(f), "pdf")
    assert err and "PDF" in err


def test_gate_accepts_real_docx(tmp_path):
    from docx import Document
    d = Document()
    d.add_paragraph("hello gate")
    f = tmp_path / "real.docx"
    d.save(str(f))
    assert _content_gate_error(str(f), "docx") is None


def test_gate_passes_through_text_formats(tmp_path):
    """txt/csv/md 不设闸——纯文本本来就可以是任何字节。"""
    f = tmp_path / "x.txt"
    f.write_bytes(GARBAGE)
    assert _content_gate_error(str(f), "text") is None


def test_gate_skips_unreadable(tmp_path):
    """读不动（如目录）不抢戏，交下游报错。"""
    assert _content_gate_error(str(tmp_path), "docx") is None


# ── 入口集成：read 各模式都被拦 ────────────────────────────────────

@pytest.mark.asyncio
async def test_read_bad_docx_returns_error(tmp_path):
    f = tmp_path / "bad.docx"
    f.write_bytes(GARBAGE)
    r = await _doc_reader_core(action="read", file_path=str(f))
    assert r.get("error") and "zip" in r["error"]
    assert "content" not in r  # 关键：不得把垃圾当 content 返回


@pytest.mark.asyncio
async def test_index_mode_also_gated(tmp_path):
    f = tmp_path / "bad.docx"
    f.write_bytes(GARBAGE)
    r = await _doc_reader_core(action="read", file_path=str(f), mode="index")
    assert r.get("error") and "content" not in r


@pytest.mark.asyncio
async def test_truncated_real_docx_gated(tmp_path):
    """截断的真 docx（EOCD 丢失）同样被拦，不再走到 markitdown dump。"""
    from docx import Document
    d = Document()
    d.add_paragraph("truncated me")
    f = tmp_path / "trunc.docx"
    d.save(str(f))
    raw = f.read_bytes()
    f.write_bytes(raw[:-500])  # 削掉尾部中央目录
    r = await _doc_reader_core(action="read", file_path=str(f))
    assert r.get("error") and "zip" in r["error"]


@pytest.mark.asyncio
async def test_encrypted_like_docx_mentions_password(tmp_path):
    """OLE2 魔数伪装 .docx（加密文档/老格式）→ 提示含"加密"。"""
    f = tmp_path / "enc.docx"
    f.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 200)
    r = await _doc_reader_core(action="read", file_path=str(f))
    assert r.get("error") and "加密" in r["error"]


@pytest.mark.asyncio
async def test_pdf_header_ok_body_broken_blocked(tmp_path):
    """%PDF- 头正确但无 %%EOF 尾标的坏 PDF：入口闸拦不住，
    fallback 容器实证闸必须拦住，不得 dump 垃圾。"""
    f = tmp_path / "sneaky.pdf"
    f.write_bytes(b"%PDF-1.4" + b"\x00" * 80)  # 头对体坏
    r = await _doc_reader_core(action="read", file_path=str(f))
    assert r.get("error") and "content" not in r


@pytest.mark.asyncio
async def test_good_pdf_still_parses(tmp_path):
    """真 PDF（pymupdf 生成，含 %%EOF）不受两道闸影响。"""
    import pymupdf
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "GATE-PDF-666 real pdf", fontsize=12)
    f = tmp_path / "real.pdf"
    doc.save(str(f))
    doc.close()
    r = await _doc_reader_core(action="read", file_path=str(f))
    assert not r.get("error"), r
    assert "GATE-PDF-666" in r.get("content", "")


@pytest.mark.asyncio
async def test_good_docx_still_parses(tmp_path):
    """真文档不受闸门影响，正常出内容。"""
    from docx import Document
    d = Document()
    d.add_paragraph("GATE-OK-555 正常内容")
    f = tmp_path / "good.docx"
    d.save(str(f))
    r = await _doc_reader_core(action="read", file_path=str(f))
    assert not r.get("error")
    assert "GATE-OK-555" in r.get("content", "")