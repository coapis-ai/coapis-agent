# -*- coding: utf-8 -*-
"""文件工具换行保留升级测试（2026-12-23 自 QwenPaw 上游同步移植）。

背景（真 bug）：旧实现 ``edit_file`` 经 ``read_file_safe``（文本模式
universal newlines）读取，写回时把 CRLF/CR 文件的换行全部折叠成 LF，
破坏文件原始行尾。QwenPaw 上游已用 ``read_file_native``（保原换行读取）
+ ``replace_text_preserving_newlines``（LF 视图匹配 + 逐行换行保留）修复，
本仓库同步移植并以下列测试锁死行为。

覆盖：
- 纯函数层：replace_text_preserving_newlines 的 LF/CRLF/CR/混合/无换行/
  未找到/跨行匹配 语义
- 读取契约：read_file_native 保原换行 vs read_file_safe 折叠（对照锁死）
- e2e：edit_file CRLF 保留 / BOM 保留 / 未找到报错文案 / LF 回归
- e2e：append_file 对 CRLF 文件追加不破坏既有内容
"""
from __future__ import annotations

import pytest

from coapis.agents.tools import file_io as fi
from coapis.agents.tools.utils import (
    read_file_native,
    read_file_safe,
    replace_text_preserving_newlines,
)
from coapis.config.context import (
    set_current_folder_ref,
    set_current_workspace_dir,
)


def _text(resp) -> str:
    """ToolResponse -> plain text."""
    blocks = getattr(resp, "content", None) or []
    out = []
    for b in blocks:
        if isinstance(b, dict):
            out.append(b.get("text", ""))
        else:
            out.append(getattr(b, "text", ""))
    return "\n".join(out)


@pytest.fixture()
def ws(tmp_path, monkeypatch):
    """会话工作区（含 files/ 目录），进程 CWD 在工作区之外。"""
    (tmp_path / "files").mkdir()
    cwd = tmp_path.parent / "proc-cwd"
    cwd.mkdir(exist_ok=True)
    monkeypatch.chdir(cwd)
    set_current_workspace_dir(tmp_path)
    set_current_folder_ref(None)
    yield tmp_path
    set_current_workspace_dir(None)
    set_current_folder_ref(None)


# ── 纯函数层：replace_text_preserving_newlines ────────────────────


def test_lf_file_unchanged():
    original = "line1\nline2\nline3\n"
    got = replace_text_preserving_newlines(original, "line2", "LINE2")
    assert got == "line1\nLINE2\nline3\n"


def test_crlf_single_line_replace_preserved():
    original = "line1\r\nline2\r\nline3\r\n"
    got = replace_text_preserving_newlines(original, "line2", "LINE2")
    assert got == "line1\r\nLINE2\r\nline3\r\n"
    assert "\n" not in got.replace("\r\n", "")


def test_crlf_multiline_newtext_uses_file_style():
    # new_text 内的 \n 按文件统一风格改写为 \r\n
    original = "head\r\ntail\r\n"
    got = replace_text_preserving_newlines(original, "tail", "x\ny")
    assert got == "head\r\nx\r\ny\r\n"
    assert "\r\r\n" not in got


def test_cr_file_preserved():
    original = "a\rb\rc\r"
    got = replace_text_preserving_newlines(original, "b", "B")
    assert got == "a\rB\rc\r"


def test_mixed_endings_keep_each_original():
    # 混合换行文件：未触及行保留各自原换行
    original = "a\r\nb\nc\r\n"
    got = replace_text_preserving_newlines(original, "b", "B")
    assert got == "a\r\nB\nc\r\n"


def test_mixed_endings_multiline_newtext():
    original = "a\r\nb\nc\r\n"
    got = replace_text_preserving_newlines(original, "b", "x\ny")
    # 替换跨度内无换行 → 用所在行换行风格；结果不崩且内容正确
    assert "x" in got and "y" in got
    assert "a\r\n" in got
    assert got.endswith("c\r\n")


def test_not_found_returns_none():
    assert replace_text_preserving_newlines("abc\r\n", "zzz", "x") is None
    assert replace_text_preserving_newlines("abc\n", "zzz", "x") is None


def test_cross_line_match_in_crlf_file():
    # old_text 用 LF 视图跨行匹配 CRLF 文件（模型侧永远发 \n）
    original = "alpha\r\nbeta\r\ngamma\r\n"
    got = replace_text_preserving_newlines(
        original, "alpha\nbeta", "ALPHA\nBETA",
    )
    assert got == "ALPHA\r\nBETA\r\ngamma\r\n"


def test_no_newline_file():
    got = replace_text_preserving_newlines("abc", "b", "B")
    assert got == "aBc"


def test_empty_old_text_smoke():
    # 边界：空 old_text 走插入路径，不崩且包含插入内容
    got = replace_text_preserving_newlines("ab\r\n", "", "</>")
    assert got is not None
    assert "</>" in got


# ── 读取契约：native 保原换行 vs safe 折叠 ────────────────────────


async def test_read_file_native_keeps_crlf(tmp_path):
    p = tmp_path / "crlf.txt"
    p.write_bytes(b"a\r\nb\r\n")
    assert await read_file_native(str(p)) == "a\r\nb\r\n"
    assert await read_file_safe(str(p)) == "a\nb\n"


async def test_read_file_native_strips_bom(tmp_path):
    p = tmp_path / "bom.txt"
    p.write_bytes(b"\xef\xbb\xbfa\r\n")
    got = await read_file_native(str(p))
    assert got == "a\r\n"  # utf-8-sig 解码去 BOM，换行保留


# ── e2e：edit_file ───────────────────────────────────────────────


async def test_edit_file_crlf_preserved_e2e(ws):
    # 用 .md（无 BOM 策略）纯验证换行保留；.txt 的 BOM 行为见下方专案
    p = ws / "files" / "note.md"
    p.write_bytes(b"line1\r\nline2\r\nline3\r\n")
    resp = await fi.edit_file(
        file_path=str(p), old_text="line2", new_text="LINE2",
    )
    assert "Successfully" in _text(resp)
    assert p.read_bytes() == b"line1\r\nLINE2\r\nline3\r\n"


async def test_edit_file_lf_regression_e2e(ws):
    p = ws / "files" / "plain.md"
    p.write_bytes(b"line1\nline2\n")
    resp = await fi.edit_file(
        file_path=str(p), old_text="line1", new_text="LINE1",
    )
    assert "Successfully" in _text(resp)
    assert p.read_bytes() == b"LINE1\nline2\n"


async def test_edit_file_not_found_e2e(ws):
    p = ws / "files" / "keep.txt"
    p.write_bytes(b"abc\r\n")
    resp = await fi.edit_file(
        file_path=str(p), old_text="zzz", new_text="x",
    )
    assert "not found" in _text(resp)
    assert p.read_bytes() == b"abc\r\n"  # 原样未动


async def test_edit_file_bom_preserved_e2e(ws):
    p = ws / "files" / "bom.txt"
    p.write_bytes(b"\xef\xbb\xbfa\r\nb\r\n")
    resp = await fi.edit_file(
        file_path=str(p), old_text="b", new_text="B",
    )
    assert "Successfully" in _text(resp)
    data = p.read_bytes()
    assert data.startswith(b"\xef\xbb\xbf")  # BOM 保留
    assert b"a\r\nB\r\n" in data


# ── e2e：append_file ─────────────────────────────────────────────


async def test_append_file_crlf_untouched_e2e(ws):
    p = ws / "files" / "log.txt"
    p.write_bytes(b"entry1\r\nentry2\r\n")
    resp = await fi.append_file(file_path=str(p), content="entry3\r\n")
    assert "Appended" in _text(resp)
    assert p.read_bytes() == b"entry1\r\nentry2\r\nentry3\r\n"


async def test_append_file_plain_e2e(ws):
    p = ws / "files" / "plain.log"
    p.write_bytes(b"a\n")
    resp = await fi.append_file(file_path=str(p), content="b\n")
    assert "Appended" in _text(resp)
    assert p.read_bytes() == b"a\nb\n"