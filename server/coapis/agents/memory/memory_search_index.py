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

"""SQLite FTS5 index for file-based memory search.

Why: ``ReMeLightMemoryManager`` used to re-chunk every memory file and
hand the whole candidate pool to an LLM rerank call on **every** query
turn.  Measured 2026-11-29 (dev, 24h window): the rerank call timed out
on 6 of 8 queries (8s budget, shared with the first-token path) and
about 70% of memory hits were silently discarded.

This module replaces that hot path with a local FTS5 index:

- chunks mirror ``_split_into_chunks`` (same size 500 / overlap 50 and
  the same ``{"text", "path", "line"}`` shape) so the read-back path
  and line refs stay byte-compatible;
- incremental refresh: only files whose ``(size, mtime)`` changed are
  re-indexed; unchanged files are skipped entirely;
- ranking is the legacy keyword score + exponential freshness decay
  (same half-life env as ``coapis.evolution.recall``), NOT an LLM;
- any failure (no FTS5 build, lock contention, corrupt db) propagates
  and the caller keeps the legacy full-scan behaviour.

CJK note: FTS5's default tokenizer splits on non-alphanumeric bytes,
so a whole CJK run becomes one giant token.  We index CJK **bigrams**
(same transform on the query side), which behaves like light n-gram
Chinese search without needing ICU/JIEBA builds.
"""
from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

#: Half-life for freshness weighting (days), overridable via env.
#: Shared env/name with ``coapis.evolution.recall.half_life_days``.
ENV_HALF_LIFE = "COAPIS_EVO_HALF_LIFE_DAYS"
DEFAULT_HALF_LIFE_DAYS = 180.0
NEUTRAL_FRESHNESS = 0.5

#: Candidate pool pulled from FTS5 before rule ranking.
_CANDIDATE_LIMIT = 1000

_DATE_IN_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})")


def half_life_days() -> float:
    """Freshness half-life in days (env-overridable, >0)."""
    raw = (os.environ.get(ENV_HALF_LIFE) or "").strip()
    if not raw:
        return DEFAULT_HALF_LIFE_DAYS
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_HALF_LIFE_DAYS
    return value if value > 0 else DEFAULT_HALF_LIFE_DAYS


def file_date_iso(path: Path) -> str:
    """Freshness anchor for a memory file.

    ``memory/2026-11-29.md`` → use the date baked into the name;
    anything else (e.g. ``MEMORY.md``) → fall back to file mtime.
    Returns an ISO string accepted by ``datetime.fromisoformat``.
    """
    match = _DATE_IN_NAME.search(path.name)
    if match:
        try:
            return datetime.fromisoformat(match.group(1)).isoformat()
        except ValueError:
            pass
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).isoformat()
    except OSError:
        return ""


def tokenize(text: str) -> list[str]:
    """Shared tokenizer for indexing and querying.

    ASCII/numeric words are lower-cased whole; CJK runs become
    bigrams (single chars for one-char runs).  Keeping index and query
    on this exact function is the contract that makes Chinese MATCH
    work with the default FTS5 tokenizer.
    """
    tokens: list[str] = []
    for match in re.finditer(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]+", text or ""):
        run = match.group(0)
        if run[0].isascii():
            tokens.append(run.lower())
        elif len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
    return tokens


def extract_chunks(
    text: str,
    path: Path | str,
    chunk_size: int = 500,
    overlap: int = 50,
) -> list[dict]:
    """Mirror of ``_split_into_chunks`` — keep the two in sync.

    Same signature shape and the same ``{"text", "path", "line"}``
    result so both search paths return identical record shapes.
    """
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


def keyword_score(query: str, text: str) -> float:
    """Mirror of ``_keyword_score`` — keep the two in sync."""
    query_tokens = set(re.findall(r"[\w\u4e00-\u9fff]+", (query or "").lower()))
    if not query_tokens:
        return 0.0
    text_lower = (text or "").lower()
    matched = sum(1 for t in query_tokens if t in text_lower)
    return matched / len(query_tokens)


class MemorySearchIndex:
    """Incremental FTS5 index over a set of memory files."""

    def __init__(self, working_dir: Path | str):
        self.working_dir = Path(working_dir)
        self.db_path = self.working_dir / "memory" / ".memory_index.sqlite3"

    # ── low level ────────────────────────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=1.0)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    @staticmethod
    def _schema(conn: sqlite3.Connection) -> None:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS files ("
            " path TEXT PRIMARY KEY, size INTEGER, mtime REAL)"
        )
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5("
            " path UNINDEXED, line UNINDEXED, text UNINDEXED,"
            " toks, tokenize='unicode61')"
        )

    def _file_states(self, files: list[Path]) -> dict[str, tuple[int, float]]:
        states: dict[str, tuple[int, float]] = {}
        for path in files:
            try:
                stat = path.stat()
                states[str(path)] = (stat.st_size, stat.st_mtime)
            except OSError:
                continue
        return states

    # ── build ────────────────────────────────────────────────────

    def ensure(self, files: list[Path]) -> dict:
        """Refresh stale entries only; return a summary dict.

        Raises on unrecoverable errors (no FTS5 build, lock contention,
        corrupt db) so callers can fall back to the legacy scan.
        """
        states = self._file_states(files)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            self._schema(conn)
            known = {
                row[0]: (row[1], row[2])
                for row in conn.execute("SELECT path, size, mtime FROM files")
            }
            stale = [
                path for path in files
                if str(path) in states and known.get(str(path)) != states[str(path)]
            ]
            gone = set(known) - set(states)
            if not stale and not gone:
                return {"status": "ok", "updated": 0, "removed": 0,
                        "skipped": len(known)}
            with conn:
                for path in stale:
                    key = str(path)
                    conn.execute("DELETE FROM chunks WHERE path = ?", (key,))
                    conn.execute("DELETE FROM files WHERE path = ?", (key,))
                    rows = []
                    try:
                        content = path.read_text(encoding="utf-8")
                    except OSError:
                        content = ""
                    for chunk in extract_chunks(content, path):
                        toks = tokenize(chunk["text"])
                        if not toks:
                            continue
                        rows.append((
                            chunk["path"], chunk["line"],
                            chunk["text"], " ".join(toks),
                        ))
                    conn.executemany(
                        "INSERT INTO chunks(path, line, text, toks)"
                        " VALUES (?, ?, ?, ?)",
                        rows,
                    )
                    size, mtime = states[key]
                    conn.execute(
                        "INSERT INTO files(path, size, mtime) VALUES (?, ?, ?)",
                        (key, size, mtime),
                    )
                for key in gone:
                    conn.execute("DELETE FROM chunks WHERE path = ?", (key,))
                    conn.execute("DELETE FROM files WHERE path = ?", (key,))
            return {
                "status": "ok",
                "updated": len(stale),
                "removed": len(gone),
                "skipped": len(states) - len(stale),
            }
        finally:
            conn.close()

    # ── query ────────────────────────────────────────────────────

    def search(
        self,
        query: str,
        max_results: int = 5,
        half_life: float | None = None,
    ) -> list[dict]:
        """FTS5 lookup + rule ranking.  Returns [] when nothing matches.

        Rank = keyword_score(query, chunk_text) * freshness(file), where
        freshness is exponential decay anchored on the date baked into
        the filename (mtime for files without one).  Half-life shares
        ``COAPIS_EVO_HALF_LIFE_DAYS`` (default 180d) with the evolution
        recall layer.  Raises on index errors so the caller falls back.
        """
        tokens = tokenize(query)
        if not tokens:
            return []
        if half_life is None:
            half_life = half_life_days()
        conn = self._connect()
        try:
            self._schema(conn)
            rows = self._match(conn, tokens)
        finally:
            conn.close()
        if not rows:
            return []
        now = datetime.now()
        scored: list[dict] = []
        seen: set[str] = set()
        for _bm, path, line, text in rows:
            key = f"{path}:{line}"
            if key in seen:
                continue
            seen.add(key)
            score = keyword_score(query, text)
            freshness = self._freshness(Path(path), now, half_life)
            scored.append({
                "text": text,
                "path": path,
                "line": line,
                "keyword": round(score, 6),
                "score": round(score * freshness, 6),
                "freshness": round(freshness, 6),
            })
        scored.sort(key=lambda item: item["score"], reverse=True)
        return scored[:max_results]

    def _match(
        self, conn: sqlite3.Connection, tokens: list[str]
    ) -> list[tuple]:
        """AND first, OR fallback.  bm25 asc = best first."""
        def quote(tok: str) -> str:
            return '"' + tok.replace('"', '""') + '"'

        select = (
            "SELECT bm25(chunks), path, line, text "
            "FROM chunks WHERE chunks MATCH ? "
            "ORDER BY bm25(chunks) LIMIT ?"
        )
        unique = list(dict.fromkeys(tokens))
        and_expr = " ".join(quote(tok) for tok in unique)
        try:
            rows = conn.execute(select, (and_expr, _CANDIDATE_LIMIT)).fetchall()
        except sqlite3.OperationalError:
            rows = []
        if rows:
            return rows
        if len(unique) == 1:
            return []
        or_expr = " OR ".join(quote(tok) for tok in unique)
        return conn.execute(select, (or_expr, _CANDIDATE_LIMIT)).fetchall()

    def _freshness(self, path: Path, now: datetime, half_life: float) -> float:
        anchor = file_date_iso(path)
        if not anchor:
            return NEUTRAL_FRESHNESS
        try:
            dt = datetime.fromisoformat(anchor)
        except ValueError:
            return NEUTRAL_FRESHNESS
        if (dt.tzinfo is not None) != (now.tzinfo is not None):
            dt = dt.replace(tzinfo=now.tzinfo)
        age = max(0.0, (now - dt).total_seconds() / 86400.0)
        return math.pow(0.5, age / half_life)


__all__ = [
    "MemorySearchIndex",
    "extract_chunks",
    "file_date_iso",
    "half_life_days",
    "keyword_score",
    "tokenize",
]
