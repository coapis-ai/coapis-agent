"""Direction + admin-confirm locks for A-bucket overflow (2026-12-29 audit #7).

Baseline: after sorting bucket A by confidence DESC, the old code sliced the
TAIL (`[capacity:]`) as the overflow — i.e. the LOWEST-confidence entries were
promoted to Foundation, the exact opposite of the documented rule, and
needs_admin_confirm entries were promoted without review.
"""
from pathlib import Path

from coapis.evolution.cross_agent_evolution import (
    CrossAgentEvolution,
    ExperienceEntry,
)


def test_overflow_promotes_highest_confidence(tmp_path: Path):
    cae = CrossAgentEvolution(data_dir=tmp_path, model=None)
    cae.config.bucket_a_capacity = 5
    confs = [0.50, 0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85, 0.90, 0.95]
    for i, c in enumerate(confs):
        cae._bucket_a.append(
            ExperienceEntry(content=f"a{i}", confidence=c, source_agent="t"))
    # B 桶放一条低置信度，绕过 auto_review 的空 B 早退闸门
    cae._bucket_b.append(
        ExperienceEntry(content="low", confidence=0.3, source_agent="t"))

    res = cae.auto_review_and_promote()

    f_confs = sorted(e.confidence for e in cae._foundation)
    a_confs = sorted(e.confidence for e in cae._bucket_a)
    # 10 条、容量 5 → 溢出 5 条 → 晋升的必须是最高 5 段
    assert res["to_foundation"] == 5
    assert f_confs == [0.75, 0.80, 0.85, 0.90, 0.95]
    assert a_confs == [0.50, 0.55, 0.60, 0.65, 0.70]
    # 最低置信度绝不在 foundation（旧实现的错误方向）
    assert 0.50 not in f_confs


def test_needs_admin_confirm_not_promoted(tmp_path: Path):
    cae = CrossAgentEvolution(data_dir=tmp_path, model=None)
    cae.config.bucket_a_capacity = 5
    confs = [0.50, 0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85, 0.90, 0.95]
    for i, c in enumerate(confs):
        cae._bucket_a.append(
            ExperienceEntry(content=f"a{i}", confidence=c, source_agent="t"))
    cae._bucket_a[-1].needs_admin_confirm = True  # 0.95
    cae._bucket_a[-2].needs_admin_confirm = True  # 0.90
    cae._bucket_b.append(
        ExperienceEntry(content="low", confidence=0.3, source_agent="t"))

    res = cae.auto_review_and_promote()

    f_confs = sorted(e.confidence for e in cae._foundation)
    # 头部切片 0.90/0.95 被拦下 → 只晋升 0.75-0.85 三条 + 头部回补 0.70?
    # head slice = 前 5 高 = [0.95,0.90,0.85,0.80,0.75]，其中两条被拦 →
    # 晋升 3 条；hold 两条留在 A 头部。
    assert res["to_foundation"] == 3
    f_confs = sorted(e.confidence for e in cae._foundation)
    assert f_confs == [0.75, 0.80, 0.85]
    a_confs = sorted(e.confidence for e in cae._bucket_a)
    assert 0.90 in a_confs and 0.95 in a_confs  # 待确认条目留在 A
    assert 0.70 in a_confs


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))