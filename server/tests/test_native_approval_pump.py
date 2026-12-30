# -*- coding: utf-8 -*-
"""native 审批泵回归测试（W2.4 第二阶段，2026-12-30 安全审计 P0 整改）。

锁四组行为（v1 ``_acting_with_approval`` 对位语义）：
1. build_guard_result：引擎裁决 → ToolGuardResult 的 severity/category 映射
   与空规则防御兜底。
2. request_approval 裁决路径：APPROVED → None（继续执行）；DENIED/TIMEOUT →
   error ToolResponse；超时落账；CancelledError → 自动 DENIED + re-raise。
3. 队列发射：审批提示 Msg 的 metadata（企微卡分发器与前端 ApprovalCard 的
   契约字段）、心跳 Msg、fail-soft（队列坏不挡审批主链）。
4. acting_middleware 接线：approval verdict → 泵；泵返回响应 → 短路不执行；
   泵故障 → fail-closed 硬阻断文本。
"""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from agentscope.message import TextBlock, ToolCallBlock
from agentscope.tool import ToolResponse

from coapis.agents import native_approval_pump as nap
from coapis.security.tool_guard.approval import ApprovalDecision
from coapis.security.tool_guard.models import (
    GuardSeverity,
    GuardThreatCategory,
)

from agentscope.tool import Toolkit


# ---------------------------------------------------------------- 替身


class _FakeApprovalService:
    """ApprovalService 进程单例的测试替身（同签名子集）。"""

    def __init__(self, decision: ApprovalDecision | None = None):
        self.decision = decision
        self.pending = None
        self.resolved: list = []
        self.stale_cancelled: list = []
        self.created_kwargs: dict | None = None

    async def cancel_stale_pending_for_tool_call(self, session_id, tc_id):
        self.stale_cancelled.append((session_id, tc_id))

    async def create_pending(self, **kw):
        self.created_kwargs = kw
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self.pending = type("PendingApproval", (), {})()
        self.pending.request_id = "req-aaaa-bbbb-cccc"
        self.pending.session_id = kw["session_id"]
        self.pending.root_session_id = kw["root_session_id"]
        self.pending.user_id = kw["user_id"]
        self.pending.channel = kw["channel"]
        self.pending.agent_id = kw["agent_id"]
        self.pending.tool_name = kw["tool_name"]
        self.pending.created_at = time.time()
        self.pending.future = fut
        self.pending.timeout_seconds = kw.get("timeout_seconds", 300.0)
        self.pending.status = "pending"
        self.pending.resolved_at = None
        self.pending.result_summary = "- [HIGH] fake finding"
        self.pending.findings_count = 1
        self.pending.severity = "high"
        self.pending.extra = kw.get("extra") or {}
        self.pending.owner_user_id = kw["user_id"]
        if self.decision is not None:
            fut.set_result(self.decision)
        return self.pending

    async def resolve_request(self, request_id, decision, actor=None):
        self.resolved.append((request_id, decision))
        if self.pending is not None and not self.pending.future.done():
            self.pending.future.set_result(decision)
        return self.pending


class _FakeAgent:
    def __init__(self, *, queue=None, disable_queue=False, channel="wecom"):
        self.name = "probe-agent"
        self._request_context = {
            "session_id": "sess-1",
            "user_id": "alice",
            "username": "alice",
            "channel": channel,
            "agent_id": "agent-x",
        }
        self._msg_queue = queue if queue is not None else asyncio.Queue()
        self._disable_msg_queue = disable_queue
        self.toolkit = Toolkit()
        self._policy_engine = None
        self.plan_notebook = None
        cfg_running = type("R", (), {
            "loop_protection_threshold": None, "max_iters": 15,
        })()
        self._agent_config = type("C", (), {
            "id": "agent-x", "language": "zh", "running": cfg_running,
        })()


class _BoomQueue:
    """put 必炸的队列——验证 _emit fail-soft。"""

    async def put(self, item):
        raise RuntimeError("queue down")


def _make_tool_call(command="cat /etc/shadow", tc_id="tc1",
                    tool="execute_shell_command"):
    return ToolCallBlock(
        id=tc_id, name=tool,
        input=json.dumps({"command": command}, ensure_ascii=False),
    )


_DETAILS = {
    "level": "L4",
    "rule_ids": "CRED_1",
    "reason": "credential file",
    "engine_result": {
        "action": "confirm",
        "level": "L4",
        "reason": "credential file",
        "matched_rules": [{
            "id": "CRED_1", "severity": "HIGH",
            "description": "凭据文件读取", "matched_text": "/etc/shadow",
        }],
    },
    "params": {"command": "cat /etc/shadow"},
    "owner": "alice",
}


@pytest.fixture
def pump_env(monkeypatch):
    """桩掉服务单例 / chat_id / 审计 / 常量，返回 (fake_svc, audit_calls)。"""
    fake = _FakeApprovalService()
    monkeypatch.setattr(
        "coapis.app.approvals.service.get_approval_service", lambda: fake,
    )
    monkeypatch.setattr(
        "coapis.config.session_context.get_current_chat_id",
        lambda: "chat-uuid-1",
    )
    audit_calls = []
    monkeypatch.setattr(
        nap, "_log_approval_audit",
        lambda tn, ti, gr, cr: audit_calls.append((tn, cr)),
    )
    return fake, audit_calls


def _drain_queue(queue):
    out = []
    while not queue.empty():
        out.append(queue.get_nowait())
    return out


# ---------------------------------------------------------------- 1. 裁决转换


def test_build_guard_result_severity_mapping():
    ue = {
        "level": "L4", "reason": "credential file",
        "matched_rules": [
            {"id": "CRED_1", "severity": "HIGH", "description": "凭据文件"},
            {"id": "R_2", "description": "无 severity 规则"},
        ],
    }
    gr = nap.build_guard_result(
        "execute_shell_command", {"command": "cat /etc/shadow"}, ue,
    )
    assert gr.findings_count == 2
    assert gr.findings[0].severity is GuardSeverity.HIGH   # 规则自带优先
    assert gr.findings[1].severity is GuardSeverity.CRITICAL  # L4 兜底
    assert gr.max_severity is GuardSeverity.CRITICAL
    assert gr.findings[0].guardian == "unified_tool_guard_engine"


def test_build_guard_result_empty_rules_defensive():
    gr = nap.build_guard_result("t", {}, {"level": "L3", "matched_rules": []})
    assert gr.findings_count == 1
    assert gr.findings[0].rule_id == "native_confirm"
    assert gr.max_severity is GuardSeverity.HIGH  # L3 兜底


def test_build_guard_result_bad_enum_values_fallback():
    ue = {"level": "L3", "matched_rules": [{
        "id": "X", "severity": "WEIRD", "category": "NOT_A_CATEGORY",
        "description": "d",
    }]}
    f = nap.build_guard_result("t", {"command": "x"}, ue).findings[0]
    assert f.severity is GuardSeverity.HIGH
    assert f.category is GuardThreatCategory.COMMAND_INJECTION


# ---------------------------------------------------------------- 2. 裁决路径


async def test_approved_returns_none_and_emits_prompt(pump_env):
    fake, audits = pump_env
    fake.decision = ApprovalDecision.APPROVED
    agent = _FakeAgent()
    resp = await nap.request_approval(
        agent, _make_tool_call(), "execute_shell_command", _DETAILS,
    )
    assert resp is None  # 批准 → 中间件继续执行
    assert audits == [("execute_shell_command", "approved")]
    assert fake.stale_cancelled == [("sess-1", "tc1")]
    kw = fake.created_kwargs
    assert kw["session_id"] == "sess-1"
    assert kw["root_session_id"] == "chat-uuid-1"
    assert kw["user_id"] == "alice"
    assert kw["channel"] == "wecom"
    assert kw["agent_id"] == "agent-x"
    assert kw["extra"]["tool_call"]["id"] == "tc1"
    assert kw["extra"]["tool_call"]["input"] == {"command": "cat /etc/shadow"}

    emitted = _drain_queue(agent._msg_queue)
    assert len(emitted) == 1
    msg, last, speech = emitted[0]
    assert last is True and speech is None
    meta = msg.metadata
    assert meta["message_type"] == "tool_guard_approval"
    assert meta["approval_request_id"] == "req-aaaa-bbbb-cccc"
    assert meta["tool_name"] == "execute_shell_command"
    assert meta["severity"] == "high"
    assert meta["findings_count"] == 1
    body = msg.get_text_content()
    assert "/approve" in body and "```json" in body  # wecom → markdown 形态


async def test_denied_returns_error_response(pump_env):
    fake, audits = pump_env
    fake.decision = ApprovalDecision.DENIED
    agent = _FakeAgent(channel="console")
    resp = await nap.request_approval(
        agent, _make_tool_call(), "execute_shell_command", _DETAILS,
    )
    assert isinstance(resp, ToolResponse) and resp.state == "error"
    text = resp.content[0].text
    assert "审批拒绝" in text and "cat /etc/shadow" in text
    assert audits == [("execute_shell_command", "denied")]
    # console 非 markdown 渠道 → 纯文本形态（无 ```json 围栏）
    msg = _drain_queue(agent._msg_queue)[0][0]
    assert "```json" not in msg.get_text_content()


async def test_timeout_persists_and_returns_error(pump_env, monkeypatch):
    fake, audits = pump_env
    monkeypatch.setattr(
        "coapis.constant.TOOL_GUARD_APPROVAL_TIMEOUT_SECONDS", 0.25,
    )
    monkeypatch.setattr(
        "coapis.constant.TOOL_GUARD_APPROVAL_HEARTBEAT_INTERVAL", 0.05,
    )
    agent = _FakeAgent()
    resp = await nap.request_approval(
        agent, _make_tool_call(), "execute_shell_command", _DETAILS,
    )
    assert isinstance(resp, ToolResponse) and resp.state == "error"
    assert "审批超时" in resp.content[0].text
    # 超时落账（v1 实锤教训：不落账则记录永远 pending）
    assert fake.resolved == [("req-aaaa-bbbb-cccc", ApprovalDecision.TIMEOUT)]
    assert audits == [("execute_shell_command", "timeout")]
    # 等待期心跳已发射
    heartbeats = [
        item for item in _drain_queue(agent._msg_queue)
        if item[0].metadata.get("message_type") == "tool_guard_heartbeat"
    ]
    assert heartbeats, "等待期应发出至少一条心跳"
    assert all(item[1] is False for item in heartbeats)  # v1: last=False


async def test_cancelled_auto_denies_and_reraises(pump_env, monkeypatch):
    fake, _audits = pump_env
    monkeypatch.setattr(
        "coapis.constant.TOOL_GUARD_APPROVAL_TIMEOUT_SECONDS", 30.0,
    )
    monkeypatch.setattr(
        "coapis.constant.TOOL_GUARD_APPROVAL_HEARTBEAT_INTERVAL", 0.05,
    )
    agent = _FakeAgent()
    started = asyncio.Event()
    orig_create = fake.create_pending

    async def create_and_signal(**kw):
        pending = await orig_create(**kw)
        started.set()
        return pending

    fake.create_pending = create_and_signal
    task = asyncio.create_task(nap.request_approval(
        agent, _make_tool_call(), "execute_shell_command", _DETAILS,
    ))
    await asyncio.wait_for(started.wait(), timeout=2)
    await asyncio.sleep(0.1)  # 确保进入等待循环的 chunk await
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # /stop 不留僵尸审批：取消即自动 DENIED（v1 对位）
    assert (fake.resolved == [("req-aaaa-bbbb-cccc", ApprovalDecision.DENIED)])


# ---------------------------------------------------------------- 3. fail-soft


async def test_queue_disabled_still_completes(pump_env):
    fake, _audits = pump_env
    fake.decision = ApprovalDecision.APPROVED
    agent = _FakeAgent(disable_queue=True)
    resp = await nap.request_approval(
        agent, _make_tool_call(), "execute_shell_command", _DETAILS,
    )
    assert resp is None  # 队列缺席不挡审批主链（前端轮询仍可见）


async def test_queue_put_boom_fail_soft(pump_env):
    fake, _audits = pump_env
    fake.decision = ApprovalDecision.APPROVED
    agent = _FakeAgent(queue=_BoomQueue())
    resp = await nap.request_approval(
        agent, _make_tool_call(), "execute_shell_command", _DETAILS,
    )
    assert resp is None


# ---------------------------------------------------------------- 4. 中间件接线


class _FakeAgentConfigMW:
    id = "agent-mw"
    language = "zh"

    def __init__(self):
        self.running = type("R", (), {
            "loop_protection_threshold": None, "max_iters": 15,
        })()


class _FakeAgentMW:
    def __init__(self):
        self.name = "mw-agent"
        self._request_context = {"username": "alice", "agent_id": "agent-x"}
        self._policy_engine = None
        self.plan_notebook = None
        self._agent_config = _FakeAgentConfigMW()
        self.toolkit = Toolkit()


def _run_mw(monkeypatch, pump_result, boom=False, tool="execute_shell_command"):
    """跑一遍 on_acting，返回 (产出列表, next_handler 产出, 泵入参)。"""
    from coapis.agents import acting_middleware as am
    import coapis.agents.native_security_gates as nsg

    monkeypatch.setattr(am, "record_tool_call", lambda **kw: None)
    monkeypatch.setattr(
        nsg, "security_gate_check",
        lambda *a, **k: ("approval", dict(_DETAILS)),
    )
    pump_calls = []

    async def fake_pump(agent_, tc, tn, det):
        pump_calls.append((tn, det))
        if boom:
            raise RuntimeError("pump down")
        return pump_result

    monkeypatch.setattr(nap, "request_approval", fake_pump)
    mw = am.CoApisActingMiddleware()
    agent = _FakeAgentMW()
    tc = _make_tool_call(tool=tool)
    executed = []

    async def next_handler(tool_call=None):
        executed.append(tool_call)
        yield ToolResponse(
            content=[TextBlock(text="executed")], state="success",
        )

    async def collect():
        return [
            item async for item in mw.on_acting(
                agent=agent,
                input_kwargs={"tool_call": tc},
                next_handler=next_handler,
            )
        ]

    out = asyncio.run(collect())
    return out, executed, pump_calls


def test_middleware_approval_denied_short_circuits(monkeypatch):
    from coapis.agents.acting_middleware import _error_response

    blocked = _error_response("[审批拒绝] probe")
    out, executed, pump_calls = _run_mw(monkeypatch, blocked)
    assert len(out) == 1 and out[0].state == "error"
    assert "审批拒绝" in out[0].content[0].text
    assert executed == []            # 拒绝 → 工具不执行
    assert len(pump_calls) == 1


def test_middleware_approved_continues_execution(monkeypatch):
    out, executed, pump_calls = _run_mw(
        monkeypatch, None, tool="web_search",
    )
    assert len(pump_calls) == 1
    assert len(executed) == 1        # 批准 → 继续执行链
    assert out and out[-1].state == "success"


def test_middleware_pump_failure_fail_closed(monkeypatch):
    out, executed, pump_calls = _run_mw(monkeypatch, None, boom=True)
    assert executed == []            # 泵故障 → 不放行
    assert len(out) == 1 and out[0].state == "error"
    assert "审批服务暂不可用" in out[0].content[0].text