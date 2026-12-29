# -*- coding: utf-8 -*-
"""片0 · 方案授权域接入工具守卫链路的接线测试。

只验证"接线"本身：授权域覆盖 → 免审；破坏性/越界 → 回落审批。
"""
import pytest

from coapis.agents.tool_guard_mixin import ToolGuardMixin
from coapis.plan.scope import (
    SCOPE_STATUS_EXECUTING,
    SCOPE_STATUS_STALLED,
    get_registry,
)
from coapis.security.action_semantics import ActionSemantics

SESSION = "sess-guard-wire"


class _Stub(ToolGuardMixin):
    """最小宿主：只提供授权域判定需要的上下文。"""

    def __init__(self, session_id: str):
        self._request_context = {"session_id": session_id, "user_id": "tester"}


@pytest.fixture(autouse=True)
def _clean_registry():
    get_registry().clear()
    yield
    get_registry().clear()


def test_covered_tool_skips_approval():
    get_registry().grant(
        SESSION,
        "改代码",
        status=SCOPE_STATUS_EXECUTING,
        max_semantics=ActionSemantics.LOCAL_WRITE,
    )
    stub = _Stub(SESSION)
    assert stub._plan_scope_covers("read_file", {"file_path": "a.py"}) is True
    assert stub._plan_scope_covers("write_file", {"file_path": "a.py"}) is True


def test_out_of_scope_tool_falls_back_to_approval():
    get_registry().grant(
        SESSION,
        "改代码",
        status=SCOPE_STATUS_EXECUTING,
        max_semantics=ActionSemantics.LOCAL_WRITE,
    )
    stub = _Stub(SESSION)
    assert stub._plan_scope_covers("delete_file", {"file_path": "a.py"}) is False


def test_destructive_never_covered_in_guard():
    get_registry().grant(
        SESSION,
        "全量清理",
        status=SCOPE_STATUS_EXECUTING,
        max_semantics=ActionSemantics.DESTRUCTIVE,
    )
    stub = _Stub(SESSION)
    command = "rm" + " -rf ./build"
    assert stub._plan_scope_covers("execute_shell_command", {"command": command}) is (
        False
    )


def test_executing_scope_respects_ceiling():
    """授权域覆盖面按上限算：上限只到 read 时，写动作不该被覆盖。

    这是撤门后"范围封顶"的实尺子——牌发出去了，但越出上限的动作仍要
    回落到逐次审批，不能因为"有个计划在跑"就免掉。
    """
    get_registry().grant(
        SESSION,
        "只读方案",
        status=SCOPE_STATUS_EXECUTING,
        max_semantics=ActionSemantics.READ,
    )
    stub = _Stub(SESSION)
    assert stub._plan_scope_covers("write_file", {"file_path": "a.py"}) is False


def test_ceiling_written_destructive_still_not_covered():
    """就算把上限写成 destructive，破坏性动作也永远不被覆盖（硬尺子）。"""
    get_registry().grant(
        SESSION,
        "清理临时文件",
        status=SCOPE_STATUS_EXECUTING,
        max_semantics=ActionSemantics.DESTRUCTIVE,
    )
    stub = _Stub(SESSION)
    assert stub._plan_scope_covers(
        "execute_shell_command", {"command": "rm -rf ./build"}
    ) is False


def test_without_scope_covers_nothing():
    stub = _Stub(SESSION)
    assert stub._plan_scope_covers("write_file", {"file_path": "a.py"}) is False


def test_missing_session_id_is_safe():
    stub = _Stub("")
    assert stub._plan_scope_covers("write_file", {}) is False


# ═══════════════════════════════════════════════════════════════════════
# 授权域只决定"免不免审批"，不决定"拦不拦"。
# 拦的那一刀归 stalled（执行域收口）和 tool_guard 审批分级；
# 撤门后不再有 pending 这个中间态，下面的用例全部按 EXECUTING 打。
# ═══════════════════════════════════════════════════════════════════════


def test_veto_without_session_id_is_silent():
    get_registry().grant(
        SESSION,
        "删除文件并生成汇总",
        status=SCOPE_STATUS_EXECUTING,
        max_semantics=ActionSemantics.DESTRUCTIVE,
    )
    assert _Stub("")._plan_scope_veto(
        "execute_shell_command",
        {"command": "rm -rf ./build"},
    ) is None


def test_executing_scope_does_not_veto_side_effect_writes():
    """撤门（2026-12-04 拍板）：授权域不拦停动作，只决定免不免审批。

    计划级「等你确认」门撤销后，动作一律回到既有审批分级逐条判断——
    低风险自动执行，高风险弹审批卡；这张牌本身从不否决任何东西。
    """
    stub = _Stub(SESSION)
    get_registry().grant(
        SESSION,
        "整理报表并写回目录",
        status=SCOPE_STATUS_EXECUTING,
        max_semantics=ActionSemantics.LOCAL_WRITE,
    )
    assert stub._plan_scope_veto(
        "write_file",
        {"file_path": "notes/a.txt", "content": "x"},
    ) is None


def test_destructive_is_left_to_approval_levels_not_the_gate():
    """破坏性动作不在这里拦：它归审批分级（L3/L4）管，门禁不另起一套。

    即使授权域上限写到 destructive，evaluate_scope 也永远判它没被覆盖。"""
    stub = _Stub(SESSION)
    get_registry().grant(
        SESSION,
        "清理临时文件",
        status=SCOPE_STATUS_EXECUTING,
        max_semantics=ActionSemantics.DESTRUCTIVE,
    )
    assert stub._plan_scope_veto(
        "execute_shell_command",
        {"command": "rm -rf ./build"},
    ) is None


def test_reads_and_writes_pass_the_gate_under_executing_scope():
    """门禁对已发牌会话一律放行；免审批面是否生效由 scope 判定（见 test_plan_scope.py）。"""
    stub = _Stub(SESSION)
    get_registry().grant(
        SESSION,
        "删除文件并生成汇总",
        status=SCOPE_STATUS_EXECUTING,
        max_semantics=ActionSemantics.DESTRUCTIVE,
    )
    assert stub._plan_scope_veto("read_file", {"path": "notes/a.txt"}) is None
    assert stub._plan_scope_veto(
        "write_file",
        {"file_path": "notes/a.txt", "content": "x"},
    ) is None


def test_stalled_scope_routes_to_approval_not_dead_end():
    """执行域收口（stalled）转交用户审批——2026-12-15 修复。

    原先走 auto_denied 死路，用户连"批准"的机会都没有，只能眼看任务卡死
    （"简单命令被拦还没审批"）。改为 needs_approval 走既有审批卡：用户可
    批准（执行）或拒绝/超时（拦下），始终握有最终决定权。
    """
    stub = _Stub(SESSION)
    get_registry().grant(
        SESSION,
        "整理报表并写回目录",
        status=SCOPE_STATUS_STALLED,
        max_semantics=ActionSemantics.LOCAL_WRITE,
    )
    action = stub._plan_scope_veto(
        "write_file",
        {"file_path": "notes/a.txt", "content": "x"},
    )
    assert action is not None and action.kind == "needs_approval"
    finding = action.guard_result.findings[0]
    assert finding.rule_id == "PLAN_SCOPE_STALLED"
    assert finding.guardian == "plan_scope"
