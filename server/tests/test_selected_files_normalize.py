# -*- coding: utf-8 -*-
"""selected_files 字符串形态归一化回归（2026-12-09）。

根因：外部 API / 异常客户端可把 selected_files 传成字符串列表
（如 ["files/x.xlsx"]），runner.py 的 dir_refs/file_refs 消费点对元素
直接调 f.get("type")，字符串元素 AttributeError → 整条会话炸。
_normalize_selected_files 把字符串归一成前端同形态 {"type","name","path"}，
坏元素（None/数字/空串）丢弃告警，任何输入都不抛异常。
"""
from __future__ import annotations

from coapis.app.runner.runner import _normalize_selected_files


class TestStringList:
    def test_single_string_becomes_dict(self):
        out = _normalize_selected_files(["files/报告.xlsx"])
        assert out == [
            {"type": "file", "name": "报告.xlsx", "path": "files/报告.xlsx"}
        ]

    def test_leading_slash_stripped(self):
        out = _normalize_selected_files(["/media/探针表格.txt"])
        assert out[0]["path"] == "media/探针表格.txt"
        assert out[0]["name"] == "探针表格.txt"

    def test_deep_path_name_is_basename(self):
        out = _normalize_selected_files(["  a/b/c/x.pdf  "])
        assert out == [{"type": "file", "name": "x.pdf", "path": "a/b/c/x.pdf"}]


class TestDictPassthrough:
    def test_dict_unchanged(self):
        item = {"type": "folder", "name": "公司制度", "path": "公司制度"}
        assert _normalize_selected_files([item]) == [item]

    def test_mixed_list_keeps_order(self):
        d = {"type": "file", "name": "a.txt", "path": "files/a.txt"}
        out = _normalize_selected_files(["files/b.txt", d])
        assert out == [
            {"type": "file", "name": "b.txt", "path": "files/b.txt"},
            d,
        ]


class TestGarbageTolerance:
    def test_none_and_number_dropped(self):
        out = _normalize_selected_files([None, 42, {"a": 1}, "", "   ", "f.txt"])
        # dict 原样透传（哪怕缺键，下游 .get() 也不会炸）；None/数字/空串丢弃
        assert out == [
            {"a": 1},
            {"type": "file", "name": "f.txt", "path": "f.txt"},
        ]

    def test_empty_list(self):
        assert _normalize_selected_files([]) == []

    def test_none_input(self):
        assert _normalize_selected_files(None) == []

    def test_bare_string_wrapped(self):
        out = _normalize_selected_files("files/x.txt")
        assert out == [{"type": "file", "name": "x.txt", "path": "files/x.txt"}]

    def test_non_list_non_str_returns_empty(self):
        assert _normalize_selected_files({"type": "file"}) == []
        assert _normalize_selected_files(42) == []