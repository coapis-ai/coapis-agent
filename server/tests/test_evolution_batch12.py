# -*- coding: utf-8 -*-
"""第一/二批执行（2026-12-14）回归测试。

覆盖执行计划步骤 1/2/3/5：
  步骤1 压缩观测日志（[Compaction] 数值字段）
  步骤2 检索 query 改写（_search_query_for 纯函数 + 保底）
  步骤3 dream 短输出重试（一次重试、仍短跳过、尺寸日志）
  步骤5 写入判重（_merge_into_recent 命中合并/未命中/无id条目）
步骤6（relevance_score 去 importance）的断言追加在 test_evolution_recall.py。

对应文档：analysis/2026-12-14-执行计划-进化记忆第一批第二批.md
"""

import asyncio
import datetime
import json
import logging
import types

import pytest


# ────────────────────────── 步骤2：query 改写 ──────────────────────────

def test_search_query_strips_prefix_noise():
    from coapis.agents import react_agent as ra

    out = ra._search_query_for("请帮我查一下CoApis项目当前的部署情况是怎样的？谢谢")
    assert out, "改写结果不得为空"
    assert not out.startswith("请"), "前缀噪声应被剥掉"


def test_search_query_falls_back_on_short_or_noise():
    from coapis.agents import react_agent as ra

    # derive_goal_phrase 提取不出（<3字符/纯噪声）→ 保底原话
    assert ra._search_query_for("好的") == "好的"
    assert ra._search_query_for("哈哈") == "哈哈"
    assert ra._search_query_for("！！！？？？") == "！！！？？？"
    assert ra._search_query_for("") == ""


def test_search_query_short_clean_query_unchanged():
    from coapis.agents import react_agent as ra

    q = "部署状态查询"
    # 短而干净：phrase 与原话相同时返回原话（不制造无意义差异）
    assert ra._search_query_for(q) == q


# ────────────────────────── 步骤1：压缩观测 ──────────────────────────

def test_compaction_observation_log_fields(monkeypatch, caplog):
    from coapis.agents import react_agent as ra

    agent = types.SimpleNamespace(
        name="t-agent",
        memory=types.SimpleNamespace(content=[("m1", []), ("m2", [])]),
        _compaction_due=True,
    )

    async def fake_compress(a):
        return None

    async def fake_fold(a):
        return 3

    async def fake_update(s):
        agent.memory.compressed = s

    agent.memory.update_compressed_summary = fake_update
    summaries = iter(["aaa", "bbbbbb"])
    monkeypatch.setattr(ra.ReActAgent, "_compress_memory_if_needed", fake_compress)
    monkeypatch.setattr(ra, "fold_pruned_history", fake_fold)
    monkeypatch.setattr(ra, "_read_compressed_summary", lambda a: next(summaries))
    monkeypatch.setattr(ra, "compaction_budget_seconds", lambda a: 300)

    with caplog.at_level(logging.INFO):
        asyncio.run(ra._run_background_compaction(agent, None))

    txt = caplog.text
    assert "[Compaction]" in txt, "必须输出压缩观测行"
    assert "hit=True" in txt
    assert "summary_chars 3->6" in txt
    assert "ctx_rows 2->2" in txt
    assert "folded=3" in txt


def test_compaction_observation_noop_hit_false(monkeypatch, caplog):
    from coapis.agents import react_agent as ra

    agent = types.SimpleNamespace(
        name="t-agent",
        memory=types.SimpleNamespace(content=[("m1", [])]),
        _compaction_due=True,
    )

    async def fake_compress(a):
        return None

    async def fake_fold(a):
        return 0

    monkeypatch.setattr(ra.ReActAgent, "_compress_memory_if_needed", fake_compress)
    monkeypatch.setattr(ra, "fold_pruned_history", fake_fold)
    monkeypatch.setattr(ra, "_read_compressed_summary", lambda a: "same")
    monkeypatch.setattr(ra, "compaction_budget_seconds", lambda a: 300)

    with caplog.at_level(logging.INFO):
        asyncio.run(ra._run_background_compaction(agent, None))

    txt = caplog.text
    assert "[Compaction]" in txt
    assert "hit=False" in txt
    assert "folded=0" in txt


# ────────────────────────── 步骤3：dream 降级 ──────────────────────────

def _make_workspace(tmp_path):
    target = tmp_path / "ws"
    sess = target / "sessions"
    sess.mkdir(parents=True)
    (sess / "s1.json").write_text("{}", encoding="utf-8")
    return target


def _patch_digest(monkeypatch):
    from coapis.agents.memory import signal_extractor

    monkeypatch.setattr(
        signal_extractor, "collect_session_digest",
        lambda fp: "会话摘要：修复了检索空手问题并部署到 dev 验证通过。",
    )


def test_daily_note_retry_then_success(tmp_path, monkeypatch):
    from coapis.agents.memory import reme_light_memory_manager as reme

    target = _make_workspace(tmp_path)
    _patch_digest(monkeypatch)
    calls = {"n": 0}

    async def fake_llm(model, formatter, msg):
        calls["n"] += 1
        if calls["n"] == 1:
            return "嗯"
        return ("今日完成：修复检索空手问题并部署 dev 验证；结论：链路可用；"
                "未完成：第二批判重验收；偏好：直接汇报验证结果。")

    monkeypatch.setattr(reme, "_call_llm", fake_llm)
    today = datetime.date.today().isoformat()

    ok = asyncio.run(reme.ReMeLightMemoryManager._ensure_daily_note(
        None, target_dir=target, chat_model=object(), formatter=object(),
        language="zh", current_date=today, label="test",
    ))

    assert ok is True
    assert calls["n"] == 2, "短输出应触发且仅触发一次重试"
    note_file = target / "memory" / f"{today}.md"
    assert note_file.exists()
    assert len(note_file.read_text(encoding="utf-8")) >= 40


def test_daily_note_retry_still_short_skips(tmp_path, monkeypatch):
    from coapis.agents.memory import reme_light_memory_manager as reme

    target = _make_workspace(tmp_path)
    _patch_digest(monkeypatch)
    calls = {"n": 0}

    async def fake_llm(model, formatter, msg):
        calls["n"] += 1
        return "嗯"

    monkeypatch.setattr(reme, "_call_llm", fake_llm)
    today = datetime.date.today().isoformat()

    ok = asyncio.run(reme.ReMeLightMemoryManager._ensure_daily_note(
        None, target_dir=target, chat_model=object(), formatter=object(),
        language="zh", current_date=today, label="test",
    ))

    assert ok is False
    assert calls["n"] == 2, "重试仅一次，不得无限循环"
    assert not (target / "memory" / f"{today}.md").exists()


def test_daily_note_retry_llm_failure_skips_gracefully(tmp_path, monkeypatch):
    from coapis.agents.memory import reme_light_memory_manager as reme

    target = _make_workspace(tmp_path)
    _patch_digest(monkeypatch)

    async def fake_llm(model, formatter, msg):
        raise RuntimeError("llm down")

    monkeypatch.setattr(reme, "_call_llm", fake_llm)
    today = datetime.date.today().isoformat()

    # 第一次就抛异常 → 走原失败路径（return False），不进重试
    ok = asyncio.run(reme.ReMeLightMemoryManager._ensure_daily_note(
        None, target_dir=target, chat_model=object(), formatter=object(),
        language="zh", current_date=today, label="test",
    ))
    assert ok is False
    assert not (target / "memory" / f"{today}.md").exists()


# ────────────────────────── 步骤5：写入判重 ──────────────────────────

def _engine():
    from coapis.evolution.evolution_engine import EvolutionEngine

    return EvolutionEngine


def _e(eid, title, etype="workflow"):
    return {"experience_id": eid, "title": title, "content": "c",
            "experience_type": etype}


def test_merge_into_recent_same_cluster_merges(tmp_path):
    eng = _engine()
    exp_file = tmp_path / "approved.jsonl"
    e1 = _e("aaaa1111-0000-0000-0000-000000000000", "沙箱拒绝处理")
    e2 = _e("bbbb2222-0000-0000-0000-000000000000", "无关主题")
    exp_file.write_text(
        json.dumps(e1, ensure_ascii=False) + "\n"
        + json.dumps(e2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    dup = _e("cccc3333-0000-0000-0000-000000000000", "沙箱拒绝处理！")

    got = eng._merge_into_recent(None, exp_file, dup)

    assert got == "aaaa1111"
    lines = exp_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2, "命中不得新增行"
    merged = json.loads(lines[0])
    assert merged["merge_count"] == 2
    assert "merged_at" in merged


def test_merge_into_recent_miss_returns_none(tmp_path):
    eng = _engine()
    exp_file = tmp_path / "approved.jsonl"
    e1 = _e("aaaa1111-0000-0000-0000-000000000000", "沙箱拒绝处理")
    exp_file.write_text(json.dumps(e1, ensure_ascii=False) + "\n", encoding="utf-8")
    other = _e("dddd4444-0000-0000-0000-000000000000", "完全不同的主题")

    got = eng._merge_into_recent(None, exp_file, other)

    assert got is None
    lines = exp_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert "merge_count" not in json.loads(lines[0])


def test_merge_into_recent_entry_without_id_still_merges(tmp_path):
    eng = _engine()
    exp_file = tmp_path / "approved.jsonl"
    old = {"title": "老经验无id", "content": "c", "experience_type": "misc"}
    exp_file.write_text(json.dumps(old, ensure_ascii=False) + "\n", encoding="utf-8")
    dup = {"title": "老经验无id", "content": "c2", "experience_type": "misc",
           "experience_id": "eeee5555-0000-0000-0000-000000000000"}

    got = eng._merge_into_recent(None, exp_file, dup)

    # 合并成功但目标无 id → 返回空串（不是 None），调用方据此不 append
    assert got == ""
    lines = exp_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["merge_count"] == 2


def test_merge_into_recent_outside_window_not_merged(tmp_path):
    eng = _engine()
    exp_file = tmp_path / "approved.jsonl"
    rows = [_e(f"id{i:04d}-0000-0000-0000-000000000000", f"主题{i}")
            for i in range(250)]
    # 主题0 只存在于第 0 行（250 行、窗口 200 → 窗口外），待写入条目与其同主题
    exp_file.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )
    dup = _e("99999999-0000-0000-0000-000000000000", "主题0！")

    got = eng._merge_into_recent(None, exp_file, dup)

    assert got is None, "200 条窗口外的同主题不判重（按计划口径）"
