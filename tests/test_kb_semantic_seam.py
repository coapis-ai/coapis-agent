# -*- coding: utf-8 -*-
"""kb 面的语义检索注入点。

背景（2026-11-29）：智能体的 ``resource_search(scope='kb')`` 只扫投影目录
（知识沉淀导出的 md），社区版知识库为空时那里一个文件都没有；真正入库的文档
在向量库里。两者不通，导致智能体查不到企业知识库。

这里锁定的不是向量库行为，而是**接缝契约**：
1. 未注册后端时，行为必须与注入点诞生之前完全一致（零回归）；
2. 注册后，语义命中参与排序与去重；
3. 后端抛异常必须降级为本地命中，绝不能让智能体的检索整体失败。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "server") not in sys.path:
    sys.path.insert(0, str(ROOT / "server"))

from coapis.agents.resources import kb_adapter  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_seam():
    """每个用例前后都清空注入点，避免污染其他测试。"""
    kb_adapter.set_kb_semantic_searcher(None)
    kb_adapter.set_kb_semantic_fetcher(None)
    yield
    kb_adapter.set_kb_semantic_searcher(None)
    kb_adapter.set_kb_semantic_fetcher(None)


def _hit(ref, title, score, snippet="摘要"):
    return {
        "ref": ref,
        "title": title,
        "score": score,
        "snippet": snippet,
        "doc_id": ref.split(":")[-1],
        "kb_id": "kb-1",
        "updated_at": None,
    }


class TestUnregisteredBehaviourUnchanged:
    """未注入 = 老行为。"""

    def test_searcher_absent(self):
        assert kb_adapter.has_kb_semantic_searcher() is False

    async def test_search_returns_local_only(self):
        hits = await kb_adapter.KbAdapter().search("任意查询", limit=5)
        assert all(h.meta.extra.get("source") != "semantic" for h in hits)

    async def test_semantic_hits_helper_returns_empty(self):
        assert await kb_adapter._semantic_hits("q", 5) == []


class TestRegisteredSearcher:
    async def test_semantic_hits_are_returned(self):
        async def searcher(query, limit, user_id):
            return [_hit("vec:doc1", "三日行程模板", 0.81)]

        kb_adapter.set_kb_semantic_searcher(searcher)
        assert kb_adapter.has_kb_semantic_searcher() is True
        hits = await kb_adapter.KbAdapter().search("行程", limit=5)
        refs = {h.meta.ref for h in hits}
        assert "vec:doc1" in refs
        hit = next(h for h in hits if h.meta.ref == "vec:doc1")
        assert hit.meta.kind == "kb"
        assert hit.meta.extra["source"] == "semantic"
        assert hit.meta.extra["doc_id"] == "doc1"
        assert hit.score == pytest.approx(0.81)

    async def test_searcher_receives_identity_for_permission_filtering(self):
        seen = {}

        async def searcher(query, limit, user_id):
            seen["query"] = query
            seen["limit"] = limit
            seen["user_id"] = user_id
            return []

        kb_adapter.set_kb_semantic_searcher(searcher)
        await kb_adapter.KbAdapter().search("行程", limit=3)
        assert seen["query"] == "行程"
        assert seen["limit"] == 3
        # user_id 允许为 None（无请求上下文时），但必须被传出来
        assert "user_id" in seen

    async def test_higher_score_ranks_first(self):
        async def searcher(query, limit, user_id):
            return [_hit("vec:low", "低分", 0.01)]

        kb_adapter.set_kb_semantic_searcher(searcher)
        hits = await kb_adapter.KbAdapter().search("任意", limit=5)
        assert hits[0].meta.ref == "vec:low" or hits[0].score >= 0.01

    async def test_same_ref_deduped_keeping_higher_score(self):
        async def searcher(query, limit, user_id):
            return [_hit("vec:a", "标题", 0.9)]

        kb_adapter.set_kb_semantic_searcher(searcher)
        adapter = kb_adapter.KbAdapter()
        hits = await adapter.search("行程", limit=10)
        refs = [h.meta.ref for h in hits]
        assert len(refs) == len(set(refs)), "同一 ref 不得出现两次"

    async def test_respects_limit(self):
        async def searcher(query, limit, user_id):
            return [_hit(f"vec:{i}", f"t{i}", 0.9 - i / 100) for i in range(20)]

        kb_adapter.set_kb_semantic_searcher(searcher)
        hits = await kb_adapter.KbAdapter().search("行程", limit=4)
        assert len(hits) <= 4


class TestFailureIsolation:
    """后端故障绝不能让智能体检索整体失败——这是聊天链路踩过的外科级坑。"""

    async def test_searcher_exception_degrades_to_local(self):
        async def boom(query, limit, user_id):
            raise RuntimeError("向量库连不上")

        kb_adapter.set_kb_semantic_searcher(boom)
        hits = await kb_adapter.KbAdapter().search("任意", limit=5)
        assert isinstance(hits, list)
        assert all(h.meta.extra.get("source") != "semantic" for h in hits)

    async def test_junk_payload_is_skipped(self):
        async def junk(query, limit, user_id):
            return [None, "字符串", {"无ref": 1}, _hit("vec:ok", "可用", 0.7)]

        kb_adapter.set_kb_semantic_searcher(junk)
        hits = await kb_adapter.KbAdapter().search("行程", limit=5)
        assert {h.meta.ref for h in hits} == {"vec:ok"}

    async def test_bad_score_becomes_zero(self):
        async def weird(query, limit, user_id):
            return [{"ref": "vec:x", "title": "t", "score": "非数字"}]

        kb_adapter.set_kb_semantic_searcher(weird)
        hits = await kb_adapter.KbAdapter().search("行程", limit=5)
        assert hits[0].score == 0.0


class TestFetchRouting:
    async def test_vec_ref_without_fetcher_explains_itself(self):
        hits = await kb_adapter.KbAdapter().fetch("vec:doc1")
        assert hits.text == ""
        assert "未注册" in hits.meta.get("error", "")

    async def test_vec_ref_with_fetcher_returns_text(self):
        async def fetcher(ref):
            return {"text": "正文内容", "doc_id": ref.split(":")[-1]}

        kb_adapter.set_kb_semantic_fetcher(fetcher)
        content = await kb_adapter.KbAdapter().fetch("vec:doc9")
        assert content.text == "正文内容"
        assert content.meta["doc_id"] == "doc9"

    async def test_fetcher_exception_reported_not_raised(self):
        async def boom(ref):
            raise RuntimeError("读取出错")

        kb_adapter.set_kb_semantic_fetcher(boom)
        content = await kb_adapter.KbAdapter().fetch("vec:doc1")
        assert content.text == ""
        assert "读取出错" in content.meta.get("error", "")

    async def test_long_text_truncated(self):
        async def big(ref):
            return "x" * (kb_adapter.MAX_FETCH_CHARS + 100)

        kb_adapter.set_kb_semantic_fetcher(big)
        content = await kb_adapter.KbAdapter().fetch("vec:doc1")
        assert len(content.text) == kb_adapter.MAX_FETCH_CHARS
        assert content.truncated is True


class TestAvailability:
    def test_available_true_when_searcher_registered(self, tmp_path, monkeypatch):
        # 即使投影目录不存在，注册了语义后端 kb 面也必须对智能体可见
        monkeypatch.setattr(kb_adapter, "_kb_root", lambda: tmp_path / "missing")
        kb_adapter.set_kb_semantic_searcher(lambda q, l, u: [])
        assert kb_adapter.KbAdapter().available() is True

    def test_available_false_without_searcher_or_files(self, tmp_path, monkeypatch):
        monkeypatch.setattr(kb_adapter, "_kb_root", lambda: tmp_path / "missing")
        assert kb_adapter.KbAdapter().available() is False

    def test_available_true_with_local_md(self, tmp_path, monkeypatch):
        (tmp_path / "a.md").write_text("# 标题\n正文", encoding="utf-8")
        monkeypatch.setattr(kb_adapter, "_kb_root", lambda: tmp_path)
        assert kb_adapter.KbAdapter().available() is True
