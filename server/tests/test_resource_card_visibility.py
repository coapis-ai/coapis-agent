# -*- coding: utf-8 -*-
"""资源卡片可见性契约（2026-12-25 小蜜蜂拍板：新增、修改都要显示）。

锁死四件事（dev 会话 82e06431 第 4 轮三重断点修复）：

1. **轮号取最近触及**：同一文件后轮被改写 → chat 引用的 turn_id 更新到
   最近一轮（"本轮面"才筛得到；旧口径"只补空"让修改旧文件的轮次卡片恒空）。
   唯一键不变：重复触及不产生第二行。
2. **引用闸认交付文档类型**：正文引用 .md/.txt/.html 产出文件 → 登记
   producer（旧白名单只有 xlsx/docx/pdf/pptx/csv/zip，汇报材料永远漏登）。
3. **扫描闸无 NameError**：post_reply 里引用未定义变量 reply_msg 曾被
   except 静默吞掉 → finalize_file_references 从未生效。静态锁死防复发。
4. **交付规范含摘要条款**：交付文档时正文必须自带结构化内容摘要。
"""
from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

from coapis.foundation.db.base import Base
from coapis.foundation.db.engine import get_engine, get_session, init_engine
from coapis.foundation.db.models.resources import ResourceRef
from coapis.foundation.resource_ledger import ResourceLedger
import coapis.agents.context.reference_collector as _rc_mod


@pytest.fixture()
def env(tmp_path):
    init_engine(f"sqlite:///{tmp_path / 'card.db'}")
    Base.metadata.create_all(get_engine())
    return tmp_path


def _key(rl: ResourceLedger, path: str) -> str:
    return rl.register(owner_scope="user", owner_id="alice", kind="file", path=path)


def _ref_rows(key: str):
    with get_session() as s:
        return s.execute(
            select(ResourceRef)
            .where(ResourceRef.resource_key == key)
            .where(ResourceRef.referrer_kind == "chat")
            .where(ResourceRef.referrer_id == "c1")
        ).all()


# ── 1. 轮号取最近触及（修改旧文件也要显示在本轮） ──────────────────────


def test_attach_ref_turn_id_moves_to_latest_touch(env):
    rl = ResourceLedger()
    key = _key(rl, "report.md")
    rl.attach_ref(resource_key=key, referrer_kind="chat", referrer_id="c1",
                  role="producer", turn_id="t1")
    # 第 2 轮改写同一文件：轮号必须更新到最近触及轮，且不得膨胀成两行。
    rl.attach_ref(resource_key=key, referrer_kind="chat", referrer_id="c1",
                  role="producer", turn_id="t2")
    rows = _ref_rows(key)
    assert len(rows) == 1, "重复触及不得产生第二行引用"
    assert rows[0][0].turn_id == "t2", "轮号必须更新为最近触及轮（修改也要显示）"


def test_attach_ref_same_turn_no_churn(env):
    rl = ResourceLedger()
    key = _key(rl, "a.md")
    rl.attach_ref(resource_key=key, referrer_kind="chat", referrer_id="c1",
                  role="producer", turn_id="t1")
    rl.attach_ref(resource_key=key, referrer_kind="chat", referrer_id="c1",
                  role="producer", turn_id="t1")
    rows = _ref_rows(key)
    assert len(rows) == 1
    assert rows[0][0].turn_id == "t1"


def test_attach_ref_without_turn_keeps_existing(env):
    rl = ResourceLedger()
    key = _key(rl, "b.md")
    rl.attach_ref(resource_key=key, referrer_kind="chat", referrer_id="c1",
                  role="producer", turn_id="t1")
    # 不带轮号的 attach（如旧调用方）不得把已有轮号抹掉。
    rl.attach_ref(resource_key=key, referrer_kind="chat", referrer_id="c1",
                  role="producer")
    rows = _ref_rows(key)
    assert len(rows) == 1
    assert rows[0][0].turn_id == "t1"


# ── 2. 引用闸认交付文档类型 ────────────────────────────────────────────


@pytest.mark.parametrize("name", ["汇报材料.md", "notes.txt", "page.html"])
def test_citation_gate_accepts_delivery_docs(env, tmp_path, monkeypatch, name):
    # 真实交付落点在 files/ 交付目录下（工作区根裸文件会被 is_system_path
    # 的"首段不在交付目录"规则排除——那是平台文件尺子，不是本闸的靶子）。
    ws = tmp_path / "ws"
    (ws / "files").mkdir(parents=True)
    (ws / "files" / name).write_text("x", encoding="utf-8")
    recorded = []
    monkeypatch.setattr(
        _rc_mod, "_ledger_register", lambda item, **kw: recorded.append((item, kw))
    )
    _rc_mod.begin_turn("chat-doc", "tester", "turn-doc")
    try:
        kept = _rc_mod.finalize_file_citations(f"交付文件为 files/{name}，请查收。", ws)
    finally:
        _rc_mod._turn_resources_ctx.set(None)
    assert kept == 1, f"{name} 必须被引用闸登记"
    assert recorded[0][0]["role"] == "producer"


# ── 3. 扫描闸无 NameError（静态锁死防复发） ────────────────────────────


def test_post_reply_has_no_undefined_reply_msg():
    src = (
        Path(__file__).resolve().parents[1]
        / "coapis" / "agents" / "context" / "light_context_manager.py"
    ).read_text(encoding="utf-8")
    assert "reply_msg" not in src, "post_reply 不得再引用未定义的 reply_msg"
    assert 'finalize_file_references(\n                body or "",' in src or \
           "body or \"\"," in src, "扫描闸必须以已定义的 body 为输入"


# ── 4. 交付规范含摘要条款 ──────────────────────────────────────────────


def test_delivery_directive_requires_content_summary():
    from coapis.agents.prompt import _FILE_OPERATION_DIRECTIVE_ZH
    assert "正文自带摘要" in _FILE_OPERATION_DIRECTIVE_ZH
    assert "不能只报路径" in _FILE_OPERATION_DIRECTIVE_ZH