# -*- coding: utf-8 -*-
"""``kb`` 资源面适配器 —— 薄封装现有 foundation 知识库，不重构 KB 本身。

**自动缺席**：``available()`` 在知识库为空时返回 False，注册表就不会把
``kb`` 面挂进检索路由。社区版没有内容时智能体不会看到"有知识库"这个
假象；企业版（Weaviate 填充后）自动出现。这是设计要点，不是兜底。

扫描刻意限量（文件数与单文件读取字节数都有上限）：知识库是长期积累的，
无界扫描会把检索变成 IO 灾难。
"""

from __future__ import annotations

import logging
from pathlib import Path

from .contract import (
    MAX_DISCOVER_ITEMS,
    MAX_FETCH_CHARS,
    Content,
    Hit,
    ResourceAdapter,
    ResourceMeta,
    score_match,
)

logger = logging.getLogger(__name__)

#: 单文件最多读多少字节来找匹配（知识库文件通常很短）。
_SCAN_HEAD_BYTES = 2000


def _kb_root() -> Path:
    """知识库根目录（= 记忆层投影目录，与 FoundationManager 选址同源）。

    历史上传的是代码目录 ``server/coapis/foundation/knowledge_base``，
    而写入落在运行时目录 —— 两把尺子导致 kb 面永远看不到新沉淀。
    """
    from ...foundation import knowledge_export

    return knowledge_export.global_knowledge_dir()


def _md_files(root: Path) -> list[Path]:
    files = []
    for f in sorted(root.rglob("*.md")):
        if f.is_file():
            files.append(f)
    return files


# ---------------------------------------------------------------- 语义检索注入点
#
# 本模块只扫**投影目录**（知识沉淀导出成 md 的那一份），社区版知识库为空时这里
# 必然零命中；真正入库的文档在向量库里（企业版为 Weaviate）。社区版不能直接依赖
# 向量库，所以留一个注入点：宿主启动时注册检索函数，形如
#
#     async def searcher(query: str, limit: int, user_id: str | None) -> list[dict]
#
# 每条命中约定字段：``ref`` / ``title`` / ``snippet`` / ``score`` / ``updated_at``；
# ``ref`` 以 :data:`VEC_PREFIX` 开头时，全文展开交给注入的 fetcher。
#
# 未注册时，本模块行为与注入点诞生之前完全一致（纯本地投影）。
_semantic_searcher = None
_semantic_fetcher = None

VEC_PREFIX = "vec:"


def set_kb_semantic_searcher(fn) -> None:
    """注册（或传 ``None`` 注销）知识库语义检索后端。"""
    global _semantic_searcher
    _semantic_searcher = fn
    logger.info("[kb_adapter] 语义检索后端%s", "已注册" if fn else "已注销")


def set_kb_semantic_fetcher(fn) -> None:
    """注册展开 ``vec:`` ref 全文的后端；未注册时语义命中只给摘要。"""
    global _semantic_fetcher
    _semantic_fetcher = fn


def has_kb_semantic_searcher() -> bool:
    return _semantic_searcher is not None


async def _semantic_hits(query: str, limit: int) -> list[Hit]:
    """调用注入的语义后端；**任何异常都降级为空**，不得拖累本地投影命中。"""
    fn = _semantic_searcher
    if fn is None:
        return []
    try:
        from coapis.config.session_context import get_current_user_id

        raw = await fn(query, limit, get_current_user_id())
    except Exception:
        logger.warning("[kb_adapter] 语义检索后端失败，降级为本地投影", exc_info=True)
        return []

    hits: list[Hit] = []
    for item in list(raw or [])[:limit]:
        if not isinstance(item, dict):
            continue
        ref = str(item.get("ref") or "").strip()
        if not ref:
            continue
        try:
            score = float(item.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        snippet = str(item.get("snippet") or "")[:500]
        hits.append(
            Hit(
                meta=ResourceMeta(
                    kind="kb",
                    ref=ref,
                    title=str(item.get("title") or ref)[:200],
                    summary=snippet,
                    status="ready",
                    extra={
                        "source": "semantic",
                        "kb_id": str(item.get("kb_id") or ""),
                        "doc_id": str(item.get("doc_id") or ""),
                        "updated_at": item.get("updated_at"),
                    },
                ),
                score=round(score, 4),
                snippet=snippet,
            ),
        )
    return hits


class KbAdapter(ResourceAdapter):
    name = "kb"

    def available(self) -> bool:
        root = _kb_root()
        return has_kb_semantic_searcher() or (
            root.exists() and bool(_md_files(root))
        )


    async def discover(self) -> list[ResourceMeta]:
        root = _kb_root()
        if not root.exists():
            return []
        metas: list[ResourceMeta] = []
        files = _md_files(root)

        # 分类（目录树两层）——先给导航，再给文件
        cats: set[str] = set()
        for f in files:
            rel = f.relative_to(root)
            if len(rel.parts) > 1:
                cats.add("/".join(rel.parts[:-1]))
        for c in sorted(cats):
            metas.append(
                ResourceMeta(
                    kind="kb",
                    ref=f"category:{c}",
                    title=c,
                    summary=f"分类，含 {sum(1 for f in files if str(f.relative_to(root)).startswith(c))} 篇",
                    status="category",
                    extra={"category": c},
                )
            )

        for f in files[:MAX_DISCOVER_ITEMS]:
            rel = str(f.relative_to(root)).replace("\\", "/")
            metas.append(
                ResourceMeta(
                    kind="kb",
                    ref=rel,
                    title=f.stem,
                    summary=f"size={f.stat().st_size}",
                    status="doc",
                    extra={"path": rel},
                )
            )
        return metas[:MAX_DISCOVER_ITEMS]

    async def search(self, query: str, limit: int = 10) -> list[Hit]:
        root = _kb_root()
        # 本地投影可能压根不存在（社区版知识库为空）——这不代表「查不到」，
        # 语义后端仍可能有命中，所以这里不能提前 return []。
        if not root.exists():
            local_md: list = []
        else:
            local_md = _md_files(root)[:MAX_DISCOVER_ITEMS]
        hits: list[Hit] = []
        for f in local_md:
            rel = str(f.relative_to(root)).replace("\\", "/")
            try:
                head = f.read_text(encoding="utf-8", errors="replace")[:_SCAN_HEAD_BYTES]
            except Exception:  # pragma: no cover - defensive
                head = ""
            s = max(score_match(query, f.stem), score_match(query, rel), score_match(query, head))
            if s <= 0:
                continue
            snippet = ""
            for line in head.splitlines():
                if query and (query.lower() in line.lower()):
                    snippet = line.strip()[:200]
                    break
            hits.append(
                Hit(
                    meta=ResourceMeta(
                        kind="kb",
                        ref=rel,
                        title=f.stem,
                        summary=f"size={f.stat().st_size}",
                        status="doc",
                        extra={"path": rel},
                    ),
                    score=s,
                    snippet=snippet,
                )
            )
        hits.sort(key=lambda h: (-h.score, h.meta.ref))
        local = hits[: max(1, min(int(limit), MAX_DISCOVER_ITEMS))]
        semantic = await _semantic_hits(query, limit)
        if not semantic:
            return local
        # 合并去重：同一 ref 取较高分；语义命中与本地投影同分时语义在前
        merged: dict = {h.meta.ref: h for h in local}
        for h in semantic:
            old = merged.get(h.meta.ref)
            if old is None or h.score >= old.score:
                merged[h.meta.ref] = h
        out = sorted(
            merged.values(),
            key=lambda h: (-h.score, h.meta.extra.get("source") != "semantic", h.meta.ref),
        )
        return out[: max(1, min(int(limit), MAX_DISCOVER_ITEMS))]

    async def fetch(self, ref: str) -> Content:
        ref = (ref or "").strip()
        if ref.startswith(VEC_PREFIX):
            return await self._fetch_semantic(ref)
        root = _kb_root()
        if ref.startswith("category:"):
            cat = ref[len("category:") :]
            cat_dir = root / cat
            if not cat_dir.is_dir():
                return Content(kind="kb", ref=ref, text="", meta={"error": f"分类不存在: {cat}"})
            names = [str(f.relative_to(root)) for f in _md_files(cat_dir)]
            import json

            return Content(
                kind="kb",
                ref=ref,
                text=json.dumps({"category": cat, "docs": names}, ensure_ascii=False, indent=2),
                meta={"count": len(names)},
            )

        rel = ref.replace("\\", "/")
        if not rel or rel.startswith("/") or ".." in rel.split("/"):
            return Content(kind="kb", ref=ref, text="", meta={"error": "ref 非法（拒绝绝对路径与 ..）"})
        target = (root / rel).resolve()
        if not str(target).startswith(str(root.resolve())):
            return Content(kind="kb", ref=ref, text="", meta={"error": "ref 越出知识库根，已拒绝"})
        if not target.is_file():
            return Content(kind="kb", ref=ref, text="", meta={"error": f"文档不存在: {rel}"})
        try:
            raw = target.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            return Content(kind="kb", ref=ref, text="", meta={"error": f"读取失败: {exc}"})
        truncated = len(raw) > MAX_FETCH_CHARS
        return Content(
            kind="kb",
            ref=rel,
            text=raw[:MAX_FETCH_CHARS],
            truncated=truncated,
            meta={"path": str(target)},
        )

    async def _fetch_semantic(self, ref: str) -> Content:
        """展开 ``vec:<doc_id>`` 的全文；后端缺失或未注册时明确说明，不静默返回空。"""
        fn = _semantic_fetcher
        if fn is None:
            return Content(
                kind="kb",
                ref=ref,
                text="",
                meta={
                    "error": (
                        "语义命中的全文展开未注册（调用 "
                        "kb_adapter.set_kb_semantic_fetcher 注入）；"
                        "可用 search 返回的 snippet 代替"
                    ),
                },
            )
        try:
            raw = await fn(ref)
        except Exception as exc:
            return Content(
                kind="kb",
                ref=ref,
                text="",
                meta={"error": f"语义全文展开失败: {exc}"},
            )
        if isinstance(raw, str):
            text, meta = raw, {}
        elif isinstance(raw, dict):
            text = str(raw.get("text") or "")
            meta = {k: v for k, v in raw.items() if k != "text"}
        else:
            text, meta = str(raw or ""), {}
        truncated = len(text) > MAX_FETCH_CHARS
        return Content(
            kind="kb",
            ref=ref,
            text=text[:MAX_FETCH_CHARS],
            truncated=truncated,
            meta=meta,
        )

