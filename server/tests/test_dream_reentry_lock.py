"""Re-entry lock for dream optimization (2026-12-29 audit phase-2 #10b / P3-10).

Baseline: session-count trigger and the 24h time gate could fire
concurrently; nothing deduped them, so the same MEMORY.md could be backed up
and LLM-optimized twice in parallel.
"""
import asyncio
from pathlib import Path

from coapis.evolution.evolution_engine import EvolutionEngine


def _engine(tmp_path, content="x" * 200):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    (ws / "MEMORY.md").write_text(content, encoding="utf-8")
    return EvolutionEngine(
        data_dir=tmp_path / "data", enabled=True, workspace_dir=ws), ws


def test_reentry_skipped_while_in_flight(tmp_path, monkeypatch):
    eng, ws = _engine(tmp_path)
    before = (ws / "MEMORY.md").read_text(encoding="utf-8")
    calls = []
    monkeypatch.setattr(eng, "_sediment_agent_md", lambda: calls.append(1))
    eng._dream_in_flight = True  # simulate a concurrent dream run

    asyncio.run(eng._trigger_dream_optimization())

    assert calls == [], "in-flight dream must not sediment/optimize again"
    assert (ws / "MEMORY.md").read_text(encoding="utf-8") == before


def test_flag_reset_after_early_return(tmp_path):
    """finally must clear the lock even on the short-circuit path."""
    eng, _ws = _engine(tmp_path, content="tiny")  # <100 chars → early return

    asyncio.run(eng._trigger_dream_optimization())

    assert eng._dream_in_flight is False


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))