# -*- coding: utf-8 -*-
"""rag 承接件（agentscope 2.x 的 ``agentscope.rag`` 仍在，但删了 ``Document``）。

实测（as2-lab / agentscope 2.0.12）：
``KnowledgeBase`` 仍存在 → 直接透传复用；``Document`` / ``DocMetadata`` /
``Embedding`` 均不再从包顶层导出。

对 ``Document`` 的处理是**如实的最小承接**，不是还原上游实现：
在移植过来的 v1 回环里，``Document`` 只出现在一处类型注解
（``_retrieve_from_knowledge`` 的局部变量标注），不参与 isinstance 判定、
不做序列化、不落库。因此这里按 1.0.21 的字段形状重建，字段类型放宽为 ``Any``
（上游的 ``DocMetadata`` / ``Embedding`` 在 2.x 已无同名导出，无对应真类型可指）。

若将来业务真的要用知识库检索，需要重新按 2.x 的 ``DocumentSummary``/``Chunk``
模型改写，不能依赖本文件。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agentscope.rag import KnowledgeBase  # 2.x 仍在，透传

__all__ = ["KnowledgeBase", "Document"]


@dataclass
class Document:
    """A document for RAG, 字段形状对齐 agentscope 1.0.21。"""

    metadata: Any
    """文档元信息（1.0.21 里是 ``DocMetadata``，2.x 无同名导出）。"""

    id: str = field(default_factory=lambda: __import__("shortuuid").uuid())
    """文档 id。"""

    embedding: Any = None
    """文档向量（1.0.21 里是 ``Embedding``）。"""

    score: float | None = None
    """检索相似度。"""
