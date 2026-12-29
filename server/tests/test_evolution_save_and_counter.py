"""回归测试：跨 agent B 桶持久化根因修复 + dream 计数持久化（2026-12-24）。

根因 1（P1）：cross_agent_evolution.py 缺失 _save_buckets()，但 auto_review_and_promote
    与 admin_confirm / admin_reject 三处调用它 → 每次评审在最后落盘行抛
    AttributeError，异常被上层 debug 日志吞没 → B 桶高置信度经验永远无法
    持久化（实测 10 条 confidence>=0.7 卡死数周、A 桶恒空、foundation 从未生成）。
根因 2（P4/P5/P6）：EvolutionEngine._sessions_since_dream 仅存内存 → 每次重启
    清零 → 低流量下 dream 的 24h 时间门永远凑不满。
"""
from __future__ import annotations

import json
from pathlib import Path

from coapis.evolution.cross_agent_evolution import (
    CrossAgentEvolution,
    ExperienceEntry,
)
from coapis.evolution.evolution_engine import EvolutionEngine


def test_save_buckets_method_exists():
    """根因守卫：_save_buckets 必须存在（此前缺失导致三处调用点全崩）。"""
    assert hasattr(CrossAgentEvolution, "_save_buckets")
    assert callable(getattr(CrossAgentEvolution, "_save_buckets"))


def test_auto_review_persists_promotions(tmp_path: Path):
    """auto_review_and_promote 晋升/丢弃/保留后必须落盘（修复前此处抛 AttributeError）。"""
    cae = CrossAgentEvolution(data_dir=tmp_path, model=None)
    assert cae._bucket_b == []

    for i in range(3):
        cae._bucket_b.append(
            ExperienceEntry(content=f"high-{i}", confidence=0.9, source_agent="t")
        )
    cae._bucket_b.append(ExperienceEntry(content="low", confidence=0.3))
    cae._bucket_b.append(ExperienceEntry(content="mid", confidence=0.6))
    cae._save_bucket_b()  # 先落一份磁盘态，证明评审后会覆写

    result = cae.auto_review_and_promote()

    assert result["promoted"] == 3
    assert result["discarded"] == 1
    assert result["remaining"] == 1

    a_disk = json.loads((tmp_path / "bucket_a.json").read_text())
    b_disk = json.loads((tmp_path / "bucket_b.json").read_text())
    assert len(a_disk) == 3, "晋升条目必须持久化进 bucket_a.json"
    assert all(e["confidence"] >= 0.7 for e in a_disk)
    assert len(b_disk) == 1, "保留条目留在 B 桶，丢弃条目已移出"
    assert b_disk[0]["confidence"] == 0.6


def test_dream_counter_persists_across_reinit(tmp_path: Path):
    """dream 计数重启读回（修复前每次重启清零，24h 时间门凑不满）。"""
    eng1 = EvolutionEngine(data_dir=tmp_path, enabled=True)
    eng1._sessions_since_dream = 4
    eng1._persist_dream_counter()

    eng2 = EvolutionEngine(data_dir=tmp_path, enabled=True)
    assert eng2._sessions_since_dream == 4


def test_dream_counter_corrupt_file_degrades(tmp_path: Path):
    """计数文件损坏时降级为 0（旧行为），不得抛异常阻塞启动。"""
    evo_dir = tmp_path / "evolution"
    evo_dir.mkdir(parents=True, exist_ok=True)
    (evo_dir / "dream_counter.txt").write_text("not-a-number")

    eng = EvolutionEngine(data_dir=tmp_path, enabled=True)
    assert eng._sessions_since_dream == 0


def test_review_cycle_skips_without_model(tmp_path):
    """LLM 不可用时整个周期必须跳过且不消费任何条目（22:12 事故根因守卫）。"""
    import asyncio
    import json as _json
    from coapis.evolution.cross_agent_evolution import (
        CrossAgentEvolution,
        ExperienceEntry,
    )

    cae = CrossAgentEvolution(data_dir=tmp_path, model=None)
    for i in range(3):
        cae._bucket_b.append(ExperienceEntry(content=f"e{i}", confidence=0.6))
    cae._save_bucket_b()

    result = asyncio.run(cae.run_review_cycle())

    assert result == []
    b_disk = _json.loads((tmp_path / "bucket_b.json").read_text())
    assert all(e["status"] == "pending" for e in b_disk), "条目必须保持 pending"
    ar_dir = tmp_path / "archive"
    assert not (ar_dir.exists() and list(ar_dir.glob("*.json"))), "不得产生归档"


def test_review_cycle_skips_when_model_lacks_contract(tmp_path):
    """model 对象不满足契约（原生 AsyncOpenAI 场景）时同样非破坏性跳过。"""
    import asyncio
    from coapis.evolution.cross_agent_evolution import (
        CrossAgentEvolution,
        ExperienceEntry,
    )

    cae = CrossAgentEvolution(data_dir=tmp_path, model=object())
    cae._bucket_b.append(ExperienceEntry(content="e0", confidence=0.6))

    result = asyncio.run(cae.run_review_cycle())

    assert result == []
    assert cae._bucket_b[0].status == "pending"


def test_review_llm_client_adapter_contract():
    """ReviewLLMClient 必须满足评审代码的 .chat / ._current_model 契约。"""
    from coapis.evolution.cross_agent_evolution import ReviewLLMClient

    class _FakeClient:
        def __init__(self):
            self.chat = object()

    client = _FakeClient()
    m = ReviewLLMClient(client, "test-model")
    assert m._current_model == "test-model"
    assert m.chat is client.chat
    assert ReviewLLMClient(client, None)._current_model == ""


def _make_fake_model(exc=None, content=""):
    """构造满足评审契约（._current_model + .chat.completions.create）的假模型。"""

    class _Completions:
        async def create(self, **kwargs):
            if exc is not None:
                raise exc

            class _Msg:
                pass

            class _Choice:
                pass

            msg = _Msg()
            msg.content = content
            ch = _Choice()
            ch.message = msg
            ch.finish_reason = "stop"

            class _Resp:
                pass

            r = _Resp()
            r.choices = [ch]
            return r

    class _Chat:
        def __init__(self):
            self.completions = _Completions()

    class _Model:
        def __init__(self):
            self._current_model = "test-model"
            self.chat = _Chat()

    return _Model()


def _seed_entry(cae, content="经验内容"):
    from coapis.evolution.cross_agent_evolution import ExperienceEntry

    e = ExperienceEntry(content=content, confidence=0.6, keywords=["kw1"])
    cae._bucket_b.append(e)
    return e


def _patch_similar(cae):
    from coapis.evolution.cross_agent_evolution import ExperienceEntry

    fake = ExperienceEntry(content="相似经验内容", confidence=0.6, keywords=["kw1"])
    cae._find_similar_experiences = lambda entry: [fake, fake]


def test_review_infra_error_keeps_entry_pending(tmp_path):
    """LLM 调用异常（基础设施故障）→ 条目保持 pending、不归档、字段不污染。"""
    import asyncio
    from coapis.evolution.cross_agent_evolution import CrossAgentEvolution

    cae = CrossAgentEvolution(
        data_dir=tmp_path, model=_make_fake_model(exc=RuntimeError("boom"))
    )
    e = _seed_entry(cae)
    _patch_similar(cae)

    result = asyncio.run(cae.run_review_cycle())

    assert result == []
    assert e.status == "pending"
    assert e.review_result is None
    assert e.is_generalizable is None
    ar = tmp_path / "archive"
    assert not (ar.exists() and list(ar.glob("*.json"))), "不得产生归档"


def test_review_empty_content_keeps_entry_pending(tmp_path):
    """LLM 返回空 content（reasoning 模型吃预算场景）→ 解析失败按基础设施故障处理。"""
    import asyncio
    from coapis.evolution.cross_agent_evolution import CrossAgentEvolution

    cae = CrossAgentEvolution(data_dir=tmp_path, model=_make_fake_model(content=""))
    e = _seed_entry(cae)
    _patch_similar(cae)

    result = asyncio.run(cae.run_review_cycle())

    assert result == []
    assert e.status == "pending"
    assert e.review_result is None


def test_review_infra_circuit_breaker(tmp_path):
    """连续 3 次基础设施失败 → 熔断整周期，剩余条目一个不动。"""
    import asyncio
    from coapis.evolution.cross_agent_evolution import CrossAgentEvolution

    cae = CrossAgentEvolution(
        data_dir=tmp_path, model=_make_fake_model(exc=RuntimeError("boom"))
    )
    entries = [_seed_entry(cae, content=f"e{i}") for i in range(5)]
    _patch_similar(cae)

    asyncio.run(cae.run_review_cycle())

    assert all(e.status == "pending" for e in entries)
    assert all(e.review_result is None for e in entries)
