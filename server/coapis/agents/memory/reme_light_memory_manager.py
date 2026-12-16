# -*- coding: utf-8 -*-
# Copyright 2026 蜜蜂 & CoApis Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""File-based memory manager with LLM-enhanced search.

Provides memory search (keyword + LLM rerank), context compaction
auto-extraction, and Dream-based memory consolidation — all without
requiring reme-ai or any vector database.
"""
import asyncio
import json
import logging
import os
import re
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from coapis.compat import Msg, TextBlock, ToolResultBlock, ToolUseBlock, prepare_model_inputs
from coapis.compat import is_msg
from agentscope.tool import ToolResponse

from .base_memory_manager import BaseMemoryManager, memory_registry
from .memory_search_index import MemorySearchIndex
from .dream_outcome import (
    RESULT_ERROR,
    RESULT_OK,
    RESULT_SKIPPED,
    compute_dream_outcome,
)
from coapis.foundation.repository_factory import RepositoryFactory
from .prompts import (
    MEMORY_GUIDANCE_ZH,
    MEMORY_GUIDANCE_EN,
)
from ..model_factory import create_model_and_formatter
from ...config.config import load_agent_config
from ...config.context import (
    set_current_workspace_dir,
    set_current_recent_max_bytes,
)

logger = logging.getLogger(__name__)


def _fmt_epoch_date(ts: Any) -> str:
    """epoch 秒 → ``MM-DD`` 日期标签；无/非法时间戳返回空串。

    2026-12-15：台账检索结果带上日期，让模型（与用户）一眼看出新旧——
    治"捞到 6 周前旧条目当成当前事实"的猜错分析对象问题。
    """
    if isinstance(ts, (int, float)) and ts > 0:
        try:
            return datetime.fromtimestamp(float(ts)).strftime("%m-%d")
        except (OverflowError, OSError, ValueError):
            return ""
    return ""


def _text_of(res: Any) -> str:
    """从 ChatResponse 取纯文本。

    ``ChatResponse`` 是 ``DictMixin``（dict 子类）且**没有** ``get_text_content``
    方法：``res.get_text_content()`` 会经 ``__getattr__`` 落到 ``dict.__getitem__``
    抛 ``KeyError``，而 ``hasattr()`` 只吞 ``AttributeError``，所以连 ``hasattr``
    都会炸。此前 reme_light 四处都这么写，于是记忆链路静默失效。
    """
    if res is None:
        return ""
    if isinstance(res, str):
        return res
    try:
        content = res["content"] if isinstance(res, dict) else res.content
    except (KeyError, AttributeError):
        return ""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for blk in content or []:
        if isinstance(blk, dict) and blk.get("type") == "text":
            parts.append(blk.get("text") or "")
        elif isinstance(blk, str):
            parts.append(blk)
    return "".join(parts)


async def _call_llm(chat_model: Any, formatter: Any, msg: Any) -> str:
    """统一的模型调用：formatter 先把 Msg 转成 messages 列表，再喂模型。

    直传 Msg 会被 OpenAI 层拒绝（``messages`` 期望 list），此前四处直调
    全部因此静默失败——记忆重排、记忆提取、dream 整合从未真正跑通。
    流式模型（``stream=True``）返回 async generator，这里收敛成最后一个 chunk。
    """
    # 模型入参形态两版要求相反（v1 要 dict 列表、v2 要 Msg 对象），
    # 统一交给 compat 决策点，禁止在各调用点各写一套。
    _, model_input = await prepare_model_inputs(formatter, [msg])
    res = await chat_model(model_input)
    if getattr(chat_model, "stream", False):
        last = None
        async for chunk in res:
            last = chunk
        res = last
    return _text_of(res)


#: 生成每日笔记时最多读几个当日会话
_NOTE_MAX_SESSIONS = 6
#: 喂给摘要模型的会话原文总预算（字符）
_NOTE_INPUT_CHARS = 12000


# Maximum number of tokens from query splitting
MAX_QUERY_TOKENS = 50


def _rerank_enabled() -> bool:
    """LLM rerank is OFF by default (opt-in env switch, D2).

    Measured 2026-11-29 (dev, 24h): the rerank call timed out on
    6 of 8 queries and roughly 70% of memory hits were dropped on
    the first-token path.  Set ``COAPIS_MEMORY_LLM_RERANK=1`` to
    re-enable it.
    """
    flag = (os.environ.get("COAPIS_MEMORY_LLM_RERANK") or "")
    return flag.strip().lower() in ("1", "true", "yes", "on")


@memory_registry.register("remelight")
class ReMeLightMemoryManager(BaseMemoryManager):
    """File-based memory manager with LLM-enhanced search.

    Provides:
    - memory_search: keyword matching + LLM semantic rerank
    - summarize: extract high-value info during context compaction
    - dream: consolidate daily notes into MEMORY.md
    - retrieve: auto-retrieve relevant memories for conversation context
    """

    def __init__(
        self,
        working_dir: str,
        agent_id: str,
        username: str | None = None,
    ):
        super().__init__(working_dir=working_dir, agent_id=agent_id)
        self._workspace_dir = Path(working_dir)
        self._username = username

        # Derive user-level memory directory.
        # Rule: if username is known → WORKSPACES_DIR/{username}
        #        (constant, independent of workspace_dir)
        #        if no username → None (global agent, no user-level)
        if username:
            from ...constant import WORKSPACES_DIR
            self._user_workspace: Path | None = WORKSPACES_DIR / username
        else:
            self._user_workspace = None

        logger.info(
            "ReMeLightMemoryManager init: "
            "agent_id=%s, working_dir=%s, username=%s, "
            "user_workspace=%s (file-based mode)",
            agent_id, working_dir, username,
            self._user_workspace,
        )
        self.summary_toolkit = None

    # ------------------------------------------------------------------
    # BaseMemoryManager interface
    # ------------------------------------------------------------------

    async def start(self):
        """No-op. File-based memory has no lifecycle."""
        return None

    async def close(self) -> bool:
        """No-op. File-based memory has no lifecycle."""
        return True

    def get_memory_prompt(self, language: str = "zh") -> str:
        """Return the memory guidance prompt for the system prompt."""
        prompts = {"zh": MEMORY_GUIDANCE_ZH, "en": MEMORY_GUIDANCE_EN}
        return prompts.get(language, MEMORY_GUIDANCE_EN)

    def list_memory_tools(self):
        """Return memory tool functions to register with the agent toolkit."""
        return [self.memory_search]

    # ── File-based memory search ─────────────────────────────────────

    def _collect_memory_files(self) -> list[Path]:
        """Collect all searchable memory files: agent-level + user-level.

        Two-level search:
          Level 2 (agent): workspace_dir/MEMORY.md, workspace_dir/memory/*.md
          Level 1 (user):  user_workspace/MEMORY.md, user_workspace/memory/*.md

        For user default agents (user:xxx), workspace_dir == user_workspace,
        so only one level is searched (no duplication).
        For sub-agents, user_workspace is different → both levels searched.
        """
        ws = Path(self.working_dir)
        files: list[Path] = []

        # --- Level 2: Agent-level (always) ---
        agent_mem = ws / "MEMORY.md"
        if agent_mem.exists():
            files.append(agent_mem)
        agent_mem_dir = ws / "memory"
        if agent_mem_dir.is_dir():
            files.extend(sorted(agent_mem_dir.glob("*.md")))

        # --- Level 1: User-level (skip if same as workspace) ---
        uw = self._user_workspace
        if uw and uw != ws:
            user_mem = uw / "MEMORY.md"
            if user_mem.exists():
                files.append(user_mem)
            user_mem_dir = uw / "memory"
            if user_mem_dir.is_dir():
                files.extend(sorted(user_mem_dir.glob("*.md")))

        return files

    @staticmethod
    def _split_into_chunks(
        text: str,
        path: Path,
        chunk_size: int = 500,
        overlap: int = 50,
    ) -> list[dict]:
        """Split text into overlapping chunks with location info."""
        lines = text.split("\n")
        chunks: list[dict] = []
        current_lines: list[str] = []
        current_len = 0
        start_line = 1

        for i, line in enumerate(lines, 1):
            current_lines.append(line)
            current_len += len(line) + 1
            if current_len >= chunk_size:
                chunks.append({
                    "text": "\n".join(current_lines),
                    "path": str(path),
                    "line": start_line,
                })
                keep = max(1, overlap // max(len(line), 1))
                current_lines = current_lines[-keep:]
                current_len = sum(len(l) + 1 for l in current_lines)
                start_line = i - keep + 1

        if current_lines:
            chunks.append({
                "text": "\n".join(current_lines),
                "path": str(path),
                "line": start_line,
            })
        return chunks

    @staticmethod
    def _keyword_score(query: str, text: str) -> float:
        """Simple keyword overlap scoring (0.0 ~ 1.0)."""
        query_tokens = set(re.findall(r'[\w\u4e00-\u9fff]+', query.lower()))
        if not query_tokens:
            return 0.0
        text_lower = text.lower()
        matched = sum(1 for t in query_tokens if t in text_lower)
        return matched / len(query_tokens)

    async def _file_based_search(
        self,
        query: str,
        max_results: int = 5,
        min_score: float = 0.1,
    ) -> ToolResponse:
        """Search memory files using keyword matching + optional LLM rerank."""
        files = self._collect_memory_files()
        if not files:
            return ToolResponse(
                content=[TextBlock(
                    type="text",
                    text="No memory files found.",
                )],
            )

        # Phase 1: keyword matching to collect candidates
        # Fast path: incremental FTS5 index + rule ranking.  The
        # legacy path re-chunked every memory file per query and
        # handed the pool to an LLM rerank (6/8 timeouts measured
        # 2026-11-29).  Any index error falls back to the scan.
        try:
            _index = MemorySearchIndex(self.working_dir)
            _idx_status = _index.ensure(files)
            if _idx_status.get("updated"):
                logger.info(
                    "[MemorySearch] index refreshed: %s", _idx_status,
                )
            _hits = _index.search(query, max_results=max_results)
            _hits = [h for h in _hits if h["keyword"] >= min_score]
            if _hits:
                return [
                    {
                        "text": h["text"],
                        "path": h["path"].replace(
                            str(self.working_dir) + "/", "",
                        ),
                        "line": h["line"],
                        "type": "memory",
                    }
                    for h in _hits
                ]
            if _idx_status.get("skipped", 0) > 0:
                # Index is warm and nothing matched: trust it.
                return []
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "[MemorySearch] index unavailable, "
                "full-scan fallback: %s",
                e,
            )

        candidates: list[dict] = []
        for f in files:
            try:
                text = f.read_text(encoding="utf-8")
            except Exception:
                continue
            for chunk in self._split_into_chunks(text, f):
                score = self._keyword_score(query, chunk["text"])
                if score >= min_score:
                    candidates.append({**chunk, "score": score})

        candidates.sort(key=lambda x: x["score"], reverse=True)
        top_candidates = candidates[:max_results * 3]

        if not top_candidates:
            return ToolResponse(
                content=[TextBlock(
                    type="text",
                    text=f"No relevant memory found for: {query}",
                )],
            )

        # Phase 2: LLM rerank (if enough candidates)
        if len(top_candidates) > max_results:
            try:
                reranked = await self._llm_rerank(query, top_candidates)
                if reranked:
                    top_candidates = reranked
            except Exception as e:
                logger.debug("LLM rerank skipped: %s", e)

        results = top_candidates[:max_results]
        output_lines = []
        for r in results:
            score_str = f"{r['score']:.2f}" if 'score' in r else "?"
            output_lines.append(
                f"[score={score_str}] {r['path']}:{r['line']}\n{r['text'][:300]}"
            )

        return ToolResponse(
            content=[TextBlock(
                type="text",
                text="\n\n---\n\n".join(output_lines),
            )],
        )

    async def _llm_rerank(
        self,
        query: str,
        candidates: list[dict],
    ) -> list[dict] | None:
        """Use LLM to rerank candidate chunks by relevance to query."""
        if not _rerank_enabled():
            return None
        agent_config = load_agent_config(self.agent_id)
        chat_model, formatter = create_model_and_formatter(self.agent_id)

        numbered = []
        for i, c in enumerate(candidates):
            preview = c["text"][:200].replace("\n", " ")
            numbered.append(f"[{i}] {preview}")

        prompt = (
            f"Query: {query}\n\n"
            f"Candidates:\n" + "\n".join(numbered) + "\n\n"
            "Rank the candidates by relevance to the query. "
            "Return ONLY a JSON array of indices in descending relevance, "
            'e.g. [2, 0, 1]. Return at most 5 indices.'
        )

        msg = Msg(role="user", name="reranker", content=prompt)
        try:
            set_current_workspace_dir(Path(self.working_dir))
            text = await _call_llm(chat_model, formatter, msg)

            match = re.search(r'\[[\d\s,]+\]', text)
            if match:
                indices = json.loads(match.group())
                reranked = [
                    candidates[i]
                    for i in indices
                    if 0 <= i < len(candidates)
                ]
                return reranked
        except Exception as e:
            logger.debug("LLM rerank failed: %s", e)
        return None

    # ── Public API ───────────────────────────────────────────────────

    async def memory_search(
        self,
        query: str,
        max_results: int = 5,
        min_score: float = 0.1,
    ) -> ToolResponse:
        """Search MEMORY.md, memory/*.md files AND the DB memory ledger.

        Dual-track (batch 1 bridge): file-based results stay primary; DB
        ledger hits (timeline signals + curated memory entries) are appended
        as a clearly-marked supplemental section. Ledger lookup is
        fail-safe — any error yields the plain file-based response.

        Use this tool before answering questions about prior work,
        decisions, dates, people, preferences, or todos. Returns top
        relevant snippets with file paths and line numbers, plus matching
        database ledger entries when available.

        Args:
            query: The semantic search query.
            max_results: Maximum number of results. Defaults to 5.
            min_score: Minimum similarity score. Defaults to 0.1.

        Returns:
            ToolResponse with search results.
        """
        logger.info("[MemorySearch] Searching for: %s", query[:50])
        file_response = await self._file_based_search(
            query=query,
            max_results=max_results,
            min_score=min_score,
        )
        try:
            supplemental = await asyncio.to_thread(
                self._ledger_search, query, max_results
            )
        except Exception as e:
            logger.warning("Ledger search skipped: %s", e)
            return file_response
        if not supplemental:
            return file_response
        return self._append_supplement(file_response, supplemental)

    def _ledger_search(self, query: str, max_results: int) -> str:
        """Hash weak-semantic search over DB ledger (timeline + entries).

        Batch 3 (D3: always on): scores are cosine over signed-hash
        ngram vectors (``foundation.hash_similarity``), replacing the
        batch-1 lexical overlap. Importance >= 0.8 (production 0-1
        scale) adds a small tie-break bonus.
        Runs in a worker thread — keep it bounded and read-only.
        """
        username = self._username
        if not username or not query.strip():
            return ""

        from ...foundation.hash_similarity import cosine_similarity, feature_vector

        qvec = feature_vector(query)
        if not any(qvec):
            return ""

        hits: list[tuple[float, str]] = []

        # Track 1: recent timeline signals (~90 days)
        try:
            from ...foundation.repository_factory import RepositoryFactory

            tl_rows = RepositoryFactory.get_memory_timeline_repository().recent(
                user_id=username, hours=24 * 90, limit=200
            )
            for row in tl_rows:
                content = (row.get("content") or "").strip()
                if not content:
                    continue
                score = self._decay_score(
                    cosine_similarity(qvec, feature_vector(content)),
                    row.get("created_at"),
                    row.get("importance"),
                )
                if score > 0.05:
                    label = row.get("signal_type") or "signal"
                    date = _fmt_epoch_date(row.get("created_at"))
                    hits.append((score, f"[台账-{label} {date}] {content}"))
        except Exception as e:
            logger.warning("Ledger timeline track failed: %s", e)

        # Track 2: curated memory entries (ILIKE substring prefilter)
        try:
            from ...foundation.repository_factory import RepositoryFactory

            entries = RepositoryFactory.get_memory_repository().list_entries(
                user_id=username, q=query, limit=20
            )
            for entry in entries:
                text = f"{entry.title}: {entry.content}"
                score = self._decay_score(
                    cosine_similarity(qvec, feature_vector(text)),
                    getattr(entry, "created_at", None),
                    getattr(entry, "importance", None),
                )
                if score > 0.05:
                    date = _fmt_epoch_date(getattr(entry, "created_at", None))
                    hits.append((score, f"[记忆条目 {date}] {text}"))
        except Exception as e:
            logger.warning("Ledger memory track failed: %s", e)

        if not hits:
            return ""

        hits.sort(key=lambda h: h[0], reverse=True)
        lines = ["[记忆台账补充（数据库）]"]
        for _, text in hits[:max_results]:
            snippet = text.replace("\n", " ")
            if len(snippet) > 160:
                snippet = snippet[:160].rstrip() + "…"
            lines.append(f"- {snippet}")
        return "\n".join(lines)

    @staticmethod
    def _decay_score(base: float, created_at, importance) -> float:
        """相关度 × 新鲜度衰减（D1：180 天半衰期），importance 只做微加分。

        2026-12-15 修复（治"台账捞旧噪致猜错分析对象"）：原先纯相关度 +
        0.05 低阈值，6 周前的旧决策能压过刚写入的新条目，且输出不带日期、
        模型无从判断新旧。现在分数乘指数衰减（半衰期取 ``recall.half_life_days``，
        与经验池同源），并把日期写进标签；无时间戳的存量按中性 0.5 衰减，
        与 D4"存量不回填"口径一致。
        """
        import math
        import time

        try:
            from ...evolution.recall import half_life_days

            hl = half_life_days()
        except Exception:  # pragma: no cover - 模块缺失时退默认
            hl = 180.0
        freshness = 0.5
        if isinstance(created_at, (int, float)) and created_at > 0:
            age_days = max(0.0, (time.time() - float(created_at)) / 86400.0)
            freshness = math.pow(0.5, age_days / hl)
        score = base * freshness
        if isinstance(importance, (int, float)) and importance >= 0.8:
            score += 0.1 * freshness
        return score

    @staticmethod
    def _append_supplement(base: ToolResponse, supplemental: str) -> ToolResponse:
        """Append the ledger section to the file-based ToolResponse."""
        try:
            blocks = list(getattr(base, "content", None) or [])
            base_text = "".join(
                b.get("text", "")
                for b in blocks
                if isinstance(b, dict) and b.get("type") == "text"
            )
            combined = (
                f"{base_text}\n\n{supplemental}" if base_text else supplemental
            )
            return ToolResponse(content=[TextBlock(type="text", text=combined)])
        except Exception as e:
            logger.warning("Supplement merge failed, returning base: %s", e)
            return base

    async def summarize(self, messages: list[Msg], **_kwargs) -> str:
        """Extract high-value info from compacted messages → MEMORY.md."""
        return await self._extract_and_save_memory(messages)

    async def _extract_and_save_memory(self, messages: list[Msg]) -> str:
        """Extract high-value info from messages → write to correct level.

        Two-level write routing:
          - User preferences / habits → user_workspace/MEMORY.md
          - Agent-specific knowledge → workspace_dir/MEMORY.md

        Uses LLM to classify and extract, then writes to the correct target.
        """
        try:
            conv_parts = []
            for msg in messages:
                role = msg.name or msg.role or "unknown"
                text = msg.get_text_content() or ""
                if text.strip():
                    conv_parts.append(f"[{role}]: {text[:500]}")

            if not conv_parts:
                return ""

            conv_text = "\n".join(conv_parts[-20:])

            agent_config = load_agent_config(self.agent_id)
            chat_model, formatter = create_model_and_formatter(self.agent_id)
            set_current_workspace_dir(Path(self.working_dir))

            # Ask LLM to classify extracted info into two categories
            has_user_ws = (
                self._user_workspace is not None
                and self._user_workspace != self._workspace_dir
            )

            if has_user_ws:
                extract_prompt = (
                    "从以下对话中提取值得长期记忆的信息，并按类型分类。\n\n"
                    "## 分类规则\n"
                    "- [USER] 用户明确的偏好、习惯、个人资料、项目上下文、工作方式\n"
                    "- [AGENT] 智能体专属知识、技能经验、领域专业知识、工具使用技巧\n"
                    "- [SKIP] 闲聊、一般性问答、临时性信息\n\n"
                    "## 输出格式\n"
                    "每条信息一行，格式：[类型] 内容\n"
                    "示例：\n"
                    "[USER] 用户喜欢用 pytest 而不是 unittest\n"
                    "[USER] 用户的项目代码在 ~/projects/myapp\n"
                    "[AGENT] 处理 Django ORM 时要注意 N+1 查询\n"
                    "[AGENT] 代码审查时先检查 imports 再检查逻辑\n"
                    "[SKIP] 无\n\n"
                    f"对话内容：\n{conv_text}"
                )
            else:
                # No user workspace distinction (default agent or global)
                # → all writes go to workspace_dir
                extract_prompt = (
                    "从以下对话中提取值得长期记忆的信息。只提取以下类型：\n"
                    "1. 用户明确的偏好或习惯\n"
                    "2. 重要的决策或结论\n"
                    "3. 关键的事实或数据\n"
                    "4. 用户纠正过的错误认知\n"
                    "5. 重要的待办事项或承诺\n\n"
                    "不要提取：闲聊、一般性问答、临时性信息。\n\n"
                    "如果有值得记忆的内容，输出简洁的要点列表（每条一行，以 - 开头）。\n"
                    "如果没有值得记忆的内容，输出：无\n\n"
                    f"对话内容：\n{conv_text}"
                )

            msg = Msg(role="user", name="memory_extractor", content=extract_prompt)
            result_text = (await _call_llm(chat_model, formatter, msg)).strip()

            if not result_text or result_text == "无" or "无" in result_text[:5]:
                logger.info("[MemoryExtract] Nothing worth saving")
                return ""

            now = datetime.now().strftime("%Y-%m-%d %H:%M")

            if has_user_ws:
                # Parse classified output → route to correct target
                user_items: list[str] = []
                agent_items: list[str] = []

                for line in result_text.split("\n"):
                    line = line.strip()
                    if not line:
                        continue
                    if line.startswith("[USER]"):
                        user_items.append(line[6:].strip())
                    elif line.startswith("[AGENT]"):
                        agent_items.append(line[7:].strip())
                    elif line.startswith("[SKIP]"):
                        continue
                    else:
                        # Unclassified → treat as agent-level
                        agent_items.append(line)

                saved_any = False

                if user_items:
                    user_content = "\n".join(f"- {item}" for item in user_items)
                    user_path = self._user_workspace / "MEMORY.md"
                    self._append_memory_safe(
                        user_path, user_content, now, "用户记忆",
                    )
                    saved_any = True

                if agent_items:
                    agent_content = "\n".join(f"- {item}" for item in agent_items)
                    agent_path = self._workspace_dir / "MEMORY.md"
                    self._append_memory_safe(
                        agent_path, agent_content, now, "智能体记忆",
                    )
                    saved_any = True

                if saved_any:
                    logger.info(
                        "[MemoryExtract] Routed: %d user-level, %d agent-level items",
                        len(user_items), len(agent_items),
                    )
                return result_text
            else:
                # No user workspace → write to workspace_dir (backward compat)
                memory_path = self._workspace_dir / "MEMORY.md"
                entry = f"\n\n## 自动提取 ({now})\n{result_text}\n"

                existing = ""
                if memory_path.exists():
                    existing = memory_path.read_text(encoding="utf-8")

                if self._keyword_score(result_text[:100], existing) > 0.8:
                    logger.info("[MemoryExtract] Similar content already in MEMORY.md")
                    return result_text

                self._append_memory_safe(
                    memory_path, result_text, now, "记忆",
                )
                return result_text

        except Exception as e:
            logger.warning("[MemoryExtract] Failed: %s", e)
            return ""

    @staticmethod
    def _append_memory_safe(
        target: Path,
        content: str,
        timestamp: str,
        label: str,
    ) -> None:
        """Append memory to target file with dedup and file lock.

        Args:
            target: Target MEMORY.md path.
            content: Content to append.
            timestamp: Formatted timestamp string.
            label: Human-readable label for logging.
        """
        import fcntl

        if not content or not content.strip():
            return

        entry = f"\n\n## 自动提取 ({timestamp})\n{content}\n"

        target.parent.mkdir(parents=True, exist_ok=True)

        # Read existing content for dedup
        existing = ""
        if target.exists():
            existing = target.read_text(encoding="utf-8")

        # Check for duplicate (keyword overlap > 80%)
        query_tokens = set(
            re.findall(r'[\w\u4e00-\u9fff]+', content[:100].lower())
        )
        if query_tokens:
            text_lower = existing.lower()
            matched = sum(1 for t in query_tokens if t in text_lower)
            if matched / len(query_tokens) > 0.8:
                logger.info(
                    "[MemoryExtract] Similar content already in %s: %s",
                    label, target.name,
                )
                return

        # File lock + append (atomic for concurrent writes)
        lock_path = target.with_suffix(target.suffix + ".lock")
        lock_path.touch(exist_ok=True)
        try:
            with open(lock_path, "w") as lock_f:
                fcntl.flock(lock_f, fcntl.LOCK_EX)
                try:
                    with open(target, "a", encoding="utf-8") as f:
                        f.write(entry)
                finally:
                    fcntl.flock(lock_f, fcntl.LOCK_UN)
        except OSError:
            # Fallback: no locking (e.g. non-POSIX filesystem)
            with open(target, "a", encoding="utf-8") as f:
                f.write(entry)

        logger.info(
            "[MemoryExtract] Saved %d chars to %s: %s",
            len(content), label, target.name,
        )

    async def retrieve(
        self,
        messages: list[Msg] | Msg,
        agent_name: str = "",
        **_kwargs,
    ) -> dict | None:
        """Retrieve relevant memory and return updated kwargs dict.

        Returns:
            None: No relevant memory found.
            dict: {"msg": msgs + [assistant_msg, tool_result_msg]}
        """
        msgs: list[Msg] = (
            [messages] if is_msg(messages) else list(messages)
        )

        query_parts: list[str] = []
        total = 0
        for msg in reversed(msgs):
            remaining = 100 - total
            if remaining <= 0:
                break
            text = (msg.get_text_content() or "").strip()
            if not text:
                continue
            chunk = text[:remaining]
            query_parts.insert(0, chunk)
            total += len(chunk)

        query = " ".join(query_parts).strip()
        if not query:
            return None

        agent_config = load_agent_config(self.agent_id)
        reme_cfg = agent_config.running.reme_light_memory_config
        ms = reme_cfg.auto_memory_search_config
        max_results = ms.max_results
        min_score = ms.min_score

        try:
            result = await self.memory_search(
                query=query,
                max_results=max_results,
                min_score=min_score,
            )
            content_blocks = result.content

            text_content = "\n".join(
                b.get("text", "")
                for b in content_blocks
                if isinstance(b, dict) and b.get("text")
            )
            if not text_content:
                return None

            _id = uuid.uuid4().hex
            tool_use_input = {
                "query": query,
                "max_results": max_results,
                "min_score": min_score,
            }

            assistant_msg = Msg(
                name=agent_name,
                role="assistant",
                content=[
                    TextBlock(
                        type="text",
                        text="Searching memory for relevant context...",
                    ),
                    ToolUseBlock(
                        type="tool_use",
                        id=_id,
                        name="memory_search",
                        input=tool_use_input,
                        raw_input=json.dumps(
                            tool_use_input,
                            ensure_ascii=False,
                        ),
                    ),
                ],
            )

            tool_result_msg = Msg(
                name=agent_name,
                role="system",
                content=[
                    ToolResultBlock(
                        type="tool_result",
                        id=_id,
                        name="memory_search",
                        output=[TextBlock(type="text", text=text_content)],
                    ),
                ],
            )

            return {"msg": msgs + [assistant_msg, tool_result_msg]}

        except Exception as e:
            logger.exception("memory_search failed: %s", e)
            return None

    async def dream(self, **_kwargs) -> None:
        """Run one dream-based memory optimization pass.

        Two-level dream: for sub-agents, consolidates BOTH agent-level
        and user-level memory files. For default agents, only processes
        the single level (user workspace == agent workspace).
        """
        logger.info("[Dream] Starting memory optimization")

        agent_config = load_agent_config(self.agent_id)
        chat_model, formatter = create_model_and_formatter(self.agent_id)
        set_current_workspace_dir(Path(self.working_dir))

        language = getattr(agent_config, "language", "zh")
        has_user_ws = (
            self._user_workspace is not None
            and self._user_workspace != self._workspace_dir
        )

        results: dict[str, str] = {}
        if has_user_ws:
            # Sub-agent: dream both levels (independently fault-tolerant)
            for level_name, ws_dir, label in (
                ("agent", self._workspace_dir, "智能体级"),
                ("user", self._user_workspace, "用户级"),
            ):
                results[level_name] = await self._safe_dream_level(
                    ws_dir, chat_model, formatter, language,
                    level_label=label,
                )
        else:
            # Default agent or global: single level
            results["workspace"] = await self._safe_dream_level(
                self._workspace_dir, chat_model, formatter, language,
                level_label="",
            )

        # Aggregate outcome -> long-term ledger (one row per agent/day,
        # upserted). Ledger failures are strictly non-fatal.
        try:
            status, reason, summary = compute_dream_outcome(results)
            day = datetime.now().astimezone().strftime("%Y-%m-%d")
            RepositoryFactory.get_memory_repository().record_outcome(
                user_id=self._username or "",
                day=day,
                status=status,
                reason=reason,
                summary=summary,
                agent_id=self.agent_id,
            )
        except Exception as exc:
            logger.warning(
                "[Dream] outcome not recorded (non-fatal): %s", exc
            )

    async def _safe_dream_level(
        self,
        ws_dir: Path,
        chat_model: Any,
        formatter: Any,
        language: str,
        level_label: str = "",
    ) -> str:
        """Run one dream level; map outcome to the result protocol.

        ``_dream_level`` reports via return value (RESULT_OK /
        RESULT_ERROR / RESULT_SKIPPED); unexpected exceptions are
        mapped to RESULT_ERROR and logged, never propagated.
        """
        try:
            res = await self._dream_level(
                ws_dir, chat_model, formatter,
                language, level_label=level_label,
            )
            if res in (RESULT_OK, RESULT_ERROR, RESULT_SKIPPED):
                return res
            return RESULT_OK
        except Exception:
            logger.exception(
                "[Dream] level failed level=%s agent=%s",
                level_label, self.agent_id,
            )
            return RESULT_ERROR

    async def _ensure_daily_note(
        self,
        target_dir: Path,
        chat_model: Any,
        formatter: Any,
        language: str,
        current_date: str,
        label: str,
    ) -> bool:
        """无当日笔记时从会话记录生成一份——补上记忆闭环缺失的写入端。

        每日笔记是 ``_dream_level`` 的唯一输入，此前没有任何代码写它，于是
        夜间整合恒 ``RESULT_SKIPPED``、``MEMORY.md`` 永不更新。会话记录是
        天然且已存在的数据源，所以由 dream 自己生成，闭环自给自足。

        智能体已亲手写过当日笔记时原样尊重，不覆盖。

        Returns:
            True 表示当日笔记可用（已存在或本次写出），False 表示无米下锅。
        """
        memory_dir = target_dir / "memory"
        memory_dir.mkdir(parents=True, exist_ok=True)
        today = memory_dir / f"{current_date}.md"
        try:
            if today.exists() and today.read_text(encoding="utf-8").strip():
                return True
        except OSError:
            pass

        sess_dir = target_dir / "sessions"
        if not sess_dir.is_dir():
            return False

        day_start = datetime.now().replace(
            hour=0, minute=0, second=0, microsecond=0,
        ).timestamp()
        files = sorted(
            (
                p
                for p in sess_dir.rglob("*.json")
                if p.stat().st_mtime >= day_start
            ),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:_NOTE_MAX_SESSIONS]
        if not files:
            logger.info("[Dream] %sNo sessions today for a daily note", label)
            return False

        from .signal_extractor import collect_session_digest

        blocks: list[str] = []
        budget = _NOTE_INPUT_CHARS
        for fp in files:
            digest = collect_session_digest(fp)
            if not digest:
                continue
            blocks.append(f"### {fp.name[:28]}\n{digest}")
            budget -= len(digest)
            if budget <= 0:
                break
        if not blocks:
            logger.info("[Dream] %sSession digests empty, no note written", label)
            return False

        joined = "\n\n".join(blocks)[:_NOTE_INPUT_CHARS]
        if language == "zh":
            prompt = (
                "请把以下当日会话记录整理成一份每日工作笔记（Markdown）。要求：\n"
                "1. 按主题归并，同一主题只保留一条\n"
                "2. 记录：做了什么、结论或决定、未完成事项、用户偏好\n"
                "3. 丢弃闲聊与过程性细节，每条不超过 2 行\n"
                "4. 只输出笔记正文，不要前言或说明\n\n"
                f"会话记录：\n{joined}"
            )
        else:
            prompt = (
                "Turn today's session records below into a daily work note "
                "(Markdown). Rules:\n"
                "1. Merge by topic, one entry per topic\n"
                "2. Record: what was done, conclusions/decisions, open items, "
                "user preferences\n"
                "3. Drop chatter and process noise; max 2 lines per entry\n"
                "4. Output only the note body, no preamble\n\n"
                f"Session records:\n{joined}"
            )

        try:
            msg = Msg(role="user", name="dream", content=prompt)
            note = (await _call_llm(chat_model, formatter, msg)).strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[Dream] %sDaily note generation failed: %s", label, exc)
            return False

        if len(note) < 40:
            # 2026-12-14（执行计划步骤3）：短输出不再无声丢弃——先打全尺寸
            # （素材多少、LLM 输出多少可观测），再强化 prompt 重试一次
            # （素材仍是当日轨迹摘要 joined），仍不足则跳过（不无限重试）。
            logger.info(
                "[Dream] %sDaily note too short (%d chars; %d sessions, "
                "%d digest chars), retrying once",
                label, len(note), len(blocks), len(joined),
            )
            retry_prompt = (
                prompt
                + "\n\n注意：上一次生成结果过短（不足 40 字符）已被丢弃。"
                + "请基于上述会话记录输出完整的每日笔记正文，覆盖实际完成"
                + "的主题与结论，不少于 200 字符，只输出正文。"
            )
            try:
                msg_retry = Msg(role="user", name="dream", content=retry_prompt)
                note_retry = (await _call_llm(chat_model, formatter, msg_retry)).strip()
            except Exception as exc_retry:  # noqa: BLE001
                logger.warning(
                    "[Dream] %sDaily note retry failed: %s", label, exc_retry,
                )
                note_retry = ""
            if len(note_retry) >= 40:
                note = note_retry
                logger.info(
                    "[Dream] %sDaily note retry ok (%d chars)",
                    label, len(note_retry),
                )
            else:
                logger.info(
                    "[Dream] %sDaily note still too short after retry "
                    "(%d chars), skipping",
                    label, len(note_retry),
                )
                return False

        try:
            today.write_text(note + "\n", encoding="utf-8")
        except OSError as exc:
            logger.warning("[Dream] %sDaily note write failed: %s", label, exc)
            return False

        logger.info(
            "[Dream] %sDaily note generated: %s (%d chars, %d sessions)",
            label, today.name, len(note), len(blocks),
        )
        return True

    async def _dream_level(
        self,
        target_dir: Path,
        chat_model,
        formatter,
        language: str,
        level_label: str = "",
    ) -> None:
        """Run dream consolidation for a single memory level.

        Args:
            target_dir: The workspace directory containing MEMORY.md
                and memory/ subdirectory.
            chat_model: LLM model instance.
            formatter: LLM formatter instance.
            language: Language code ("zh" or "en").
            level_label: Label for logging (e.g. "智能体级", "用户级").
        """
        label = f"[{level_label}] " if level_label else ""
        logger.info("[Dream] %sProcessing: %s", label, target_dir)

        current_date = datetime.now().strftime("%Y-%m-%d")

        # Step 0: 写入端接入——无当日笔记时从会话记录生成（闭环自给自足）
        await self._ensure_daily_note(
            target_dir, chat_model, formatter, language, current_date, label,
        )

        # Step 1: Collect recent memory files (today + last 3 days)
        memory_dir = target_dir / "memory"
        if not memory_dir.exists():
            logger.info("[Dream] %sNo memory/ directory, skipping", label)
            return RESULT_SKIPPED

        recent_files = list(memory_dir.glob(f"{current_date}*.md"))
        for days_ago in range(1, 4):
            date_str = (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")
            recent_files.extend(memory_dir.glob(f"{date_str}*.md"))

        if not recent_files:
            logger.info("[Dream] %sNo recent memory files found, skipping", label)
            return RESULT_SKIPPED

        # Step 2: Read existing MEMORY.md
        memory_file = target_dir / "MEMORY.md"
        existing_memory = ""
        if memory_file.exists():
            existing_memory = memory_file.read_text(encoding="utf-8")

        # Step 3: Read daily notes
        daily_notes = []
        for fp in sorted(recent_files):
            try:
                content = fp.read_text(encoding="utf-8").strip()
                if content:
                    daily_notes.append(f"## {fp.name}\n{content}")
            except Exception as e:
                logger.warning("[Dream] %sFailed to read %s: %s", label, fp, e)

        if not daily_notes:
            logger.info("[Dream] %sAll recent memory files are empty, skipping", label)
            return RESULT_SKIPPED

        daily_text = "\n\n".join(daily_notes)

        # Step 4: Backup MEMORY.md
        backup_path = target_dir.absolute() / "backup"
        backup_path.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        if memory_file.exists():
            backup_file = backup_path / f"memory_backup_{timestamp}.md"
            try:
                shutil.copyfile(memory_file, backup_file)
                logger.info("[Dream] %sCreated MEMORY.md backup: %s", label, backup_file)
            except Exception as e:
                logger.warning("[Dream] %sBackup failed: %s", label, e)

        # Step 5: LLM consolidation
        if language == "zh":
            prompt = (
                "你是记忆整理专家。请将以下每日笔记与现有长期记忆合并，生成更新后的长期记忆。\n\n"
                "规则：\n"
                "1. 保留现有长期记忆中有价值的内容\n"
                "2. 从每日笔记中提取新的有价值信息（偏好、决策、事实、待办）\n"
                "3. 去重：合并重复信息，保留最新版本\n"
                "4. 删除过时或不再相关的内容\n"
                "5. 保持简洁，每条记忆不超过2行\n"
                "6. 按主题分类组织\n\n"
                f"现有长期记忆：\n{existing_memory[:3000]}\n\n"
                f"每日笔记：\n{daily_text[:5000]}\n\n"
                "请输出合并后的完整长期记忆内容（Markdown格式），不要加任何前言或说明："
            )
        else:
            prompt = (
                "You are a memory consolidation expert. Merge the daily notes "
                "below with the existing long-term memory.\n\n"
                "Rules:\n"
                "1. Preserve valuable content from existing memory\n"
                "2. Extract new valuable info from daily notes\n"
                "3. Deduplicate: merge duplicates, keep latest version\n"
                "4. Remove outdated or irrelevant content\n"
                "5. Keep concise, max 2 lines per item\n"
                "6. Organize by topic\n\n"
                f"Existing memory:\n{existing_memory[:3000]}\n\n"
                f"Daily notes:\n{daily_text[:5000]}\n\n"
                "Output the merged memory content (Markdown format), no preamble:"
            )

        try:
            msg = Msg(role="user", name="dream", content=prompt)
            new_memory = (await _call_llm(chat_model, formatter, msg)).strip()

            if not new_memory or len(new_memory) < 20:
                logger.info(
                    "[Dream] %sLLM returned insufficient content (%d chars), skipping",
                    label, len(new_memory or ""),
                )
                return RESULT_SKIPPED

            with open(memory_file, "w", encoding="utf-8") as f:
                f.write(new_memory + "\n")

            logger.info("[Dream] %sUpdated MEMORY.md (%d chars)", label, len(new_memory))
            return RESULT_OK

        except Exception as e:
            logger.exception("[Dream] %sLLM consolidation failed: %s", label, e)
            backup_file = backup_path / f"memory_backup_{timestamp}.md"
            if backup_file.exists():
                try:
                    shutil.copyfile(backup_file, memory_file)
                    logger.info("[Dream] %sRestored MEMORY.md from backup", label)
                except Exception:
                    pass
            return RESULT_ERROR
