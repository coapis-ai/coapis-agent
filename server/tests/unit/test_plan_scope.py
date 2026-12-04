# -*- coding: utf-8 -*-
"""片0 · 方案授权域与计划门禁测试。"""
import pytest

from coapis.plan.scope import (
    SCOPE_STATUS_EXECUTING,
    SCOPE_STATUS_REVOKED,
    PlanScope,
    build_plan_spec,
    classify_plan,
    derive_subagent_scope,
    evaluate_scope,
    get_registry,
    peek_scope,
    sync_session_scope,
)
from coapis.plan.scope import (
    add_scope_aliases,
    sync_session_scope,
)

from coapis.security.action_semantics import ActionSemantics, rank

SESSION = "sess-plan-scope-test"
CHILD = "sess-plan-scope-child"


@pytest.fixture(autouse=True)
def _clean_registry():
    get_registry().clear()
    yield
    get_registry().clear()


class _FakePlan:
    """最小计划本对象（对齐 agentscope 计划字段名）。"""

    def __init__(self, name, description="", subtasks=None):
        self.name = name
        self.description = description
        self.subtasks = subtasks or []


class _FakeStep:
    def __init__(self, name, description=""):
        self.name = name
        self.description = description


# ---------------------------------------------------------------------------
# 计划门禁判定
# ---------------------------------------------------------------------------


def test_pure_read_plan_can_auto_execute():
    spec = build_plan_spec(
        "梳理进度",
        "读取文档并汇总",
        [_FakeStep("读取三份文档", "读取并列出要点")],
    )
    verdict, worst, reason = classify_plan(spec)
    assert verdict == "auto_execute"
    assert worst is ActionSemantics.READ
    assert "可直接执行" in reason


def test_plan_with_external_side_effect_needs_confirmation():
    spec = build_plan_spec(
        "发布进度",
        "汇总后发送给用户",
        [
            _FakeStep("读取文档", "读取要点"),
            _FakeStep("发送汇报", "把结果发送给用户"),
        ],
    )
    verdict, worst, _ = classify_plan(spec)
    assert verdict == "needs_confirmation"
    assert rank_of(worst) >= rank_of(ActionSemantics.EXTERNAL_WRITE)


def test_plan_with_destructive_step_needs_confirmation():
    spec = build_plan_spec(
        "清理旧数据",
        "清空历史文件",
        [_FakeStep("销毁旧库", "drop table users")],
    )
    verdict, worst, reason = classify_plan(spec)
    assert verdict == "needs_confirmation"
    assert worst is ActionSemantics.DESTRUCTIVE
    assert "破坏性" in reason


def test_empty_plan_classifies_from_title():
    spec = build_plan_spec("读取并核对配置", "")
    verdict, worst, _ = classify_plan(spec)
    assert verdict == "auto_execute"
    assert worst is ActionSemantics.READ


def rank_of(sem):
    from coapis.security.action_semantics import rank

    return rank(sem)


# ---------------------------------------------------------------------------
# 授权域同步
# ---------------------------------------------------------------------------


def test_no_plan_clears_scope():
    get_registry().grant(SESSION, "旧计划", max_semantics=ActionSemantics.LOCAL_WRITE)
    verdict, _ = sync_session_scope(SESSION, None)
    assert verdict == "no_plan"
    assert get_registry().get(SESSION) is None


def test_auto_execute_plan_grants_active_scope():
    plan = _FakePlan("梳理进度", "读取汇总", [_FakeStep("读取文档", "读取要点")])
    verdict, _ = sync_session_scope(SESSION, plan)
    assert verdict == "auto_execute"
    scope = get_registry().get(SESSION)
    assert scope is not None
    assert scope.status == SCOPE_STATUS_EXECUTING
    assert scope.max_semantics is ActionSemantics.READ


def test_side_effect_plan_grants_executing_scope():
    # 撤门（2026-12-04 用户拍板）：有出入动作的计划也直接发执行牌，
    # 不再挂起等用户点那个没人接手的"确认"。
    verdict, reason = sync_session_scope(
        SESSION,
        _FakePlan("整理报告", "汇总后写出到工作区外"),
        aliases=[SESSION + ":alias"],
    )
    assert verdict == "auto_execute"
    assert reason
    scope = get_registry().get(SESSION)
    assert scope is not None
    assert scope.status == SCOPE_STATUS_EXECUTING
    # 牌发出去了，但破坏性动作永远不会被授权域覆盖（硬尺子）
    assert evaluate_scope(SESSION, ActionSemantics.DESTRUCTIVE).covered is False


def test_scope_grants_within_ceiling_only():
    get_registry().grant(
        SESSION,
        "改代码",
        status=SCOPE_STATUS_EXECUTING,
        max_semantics=ActionSemantics.LOCAL_WRITE,
    )
    assert evaluate_scope(SESSION, "read_file", {"file_path": "a.py"}).covered is True
    assert evaluate_scope(SESSION, "write_file", {"file_path": "a.py"}).covered is True
    # 删除高于上限 → 越界回落
    decision = evaluate_scope(SESSION, "delete_file", {"file_path": "a.py"})
    assert decision.covered is False
    assert "越界" in decision.reason


def test_destructive_never_covered_even_at_top_ceiling():
    get_registry().grant(
        SESSION,
        "全量清理",
        status=SCOPE_STATUS_EXECUTING,
        max_semantics=ActionSemantics.DESTRUCTIVE,
    )
    decision = evaluate_scope(
        SESSION,
        "execute_shell_command",
        {"command": "rm" + " -rf ./build"},
    )
    assert decision.covered is False
    assert "破坏性" in decision.reason


def test_tool_whitelist_out_of_scope_falls_back():
    get_registry().grant(
        SESSION,
        "只改文档",
        status=SCOPE_STATUS_EXECUTING,
        allowed_tools=("write_file", "edit_file"),
        max_semantics=ActionSemantics.LOCAL_WRITE,
    )
    assert evaluate_scope(SESSION, "write_file", {"file_path": "a.md"}).covered is True
    decision = evaluate_scope(SESSION, "edit_file2", {"file_path": "a.md"})
    assert decision.covered is False
    assert "不在方案授权范围" in decision.reason


def test_path_whitelist_out_of_scope_falls_back():
    get_registry().grant(
        SESSION,
        "只改 docs",
        status=SCOPE_STATUS_EXECUTING,
        allowed_paths=("docs/",),
        max_semantics=ActionSemantics.LOCAL_WRITE,
    )
    assert evaluate_scope(SESSION, "write_file", {"file_path": "docs/a.md"}).covered
    decision = evaluate_scope(SESSION, "write_file", {"file_path": "server/x.py"})
    assert decision.covered is False
    assert "路径" in decision.reason


def test_no_scope_means_no_coverage():
    decision = evaluate_scope("sess-none", "write_file", {"file_path": "a.py"})
    assert decision.covered is False
    assert "无有效方案授权域" in decision.reason


def test_scope_expiry_revokes_access():
    get_registry().grant(
        SESSION,
        "短窗口",
        status=SCOPE_STATUS_EXECUTING,
        max_semantics=ActionSemantics.LOCAL_WRITE,
        ttl_seconds=1,
    )
    scope = get_registry().get(SESSION)
    assert scope is not None
    # 直接把到期时间提前，验证过期即失效
    from datetime import datetime, timedelta, timezone

    scope.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert get_registry().get(SESSION) is None
    assert evaluate_scope(SESSION, "write_file", {}).covered is False


def test_scope_counters_record_hits_and_denials():
    get_registry().grant(
        SESSION,
        "改代码",
        status=SCOPE_STATUS_EXECUTING,
        max_semantics=ActionSemantics.LOCAL_WRITE,
    )
    evaluate_scope(SESSION, "read_file", {})
    evaluate_scope(SESSION, "delete_file", {"file_path": "a"})
    scope = get_registry().get(SESSION)
    assert scope.hits == 1
    assert scope.denials == 1


# ---------------------------------------------------------------------------
# 子智能体继承（拍板 2：继承除破坏性之外全部）
# ---------------------------------------------------------------------------


def test_subagent_inherits_scope_without_destructive():
    get_registry().grant(
        SESSION,
        "改代码",
        status=SCOPE_STATUS_EXECUTING,
        max_semantics=ActionSemantics.DESTRUCTIVE,
        allowed_paths=("src/",),
    )
    child = derive_subagent_scope(SESSION, CHILD)
    assert child is not None
    assert child.max_semantics is not ActionSemantics.DESTRUCTIVE
    assert child.origin == "subagent_inherit"
    assert child.parent_plan_id
    assert child.allowed_paths == ("src/",)

    # 子智能体域内可写，但破坏性仍不覆盖
    assert evaluate_scope(CHILD, "write_file", {"file_path": "src/a.py"}).covered
    decision = evaluate_scope(
        CHILD,
        "execute_shell_command",
        {"command": "rm" + " -rf ./x"},
    )
    assert decision.covered is False


def test_subagent_without_parent_scope_gets_nothing():
    assert derive_subagent_scope("sess-absent", CHILD) is None
    assert get_registry().get(CHILD) is None


def test_subagent_of_executing_parent_inherits_without_destructive():
    sync_session_scope(SESSION, _FakePlan("推送外部", "把结果推到外部系统"))
    child_sid = SESSION + ":sub"
    child = derive_subagent_scope(SESSION, child_sid)
    assert child is not None
    assert child.status == SCOPE_STATUS_EXECUTING
    # 继承来的牌同样盖不住破坏性
    assert evaluate_scope(child_sid, ActionSemantics.DESTRUCTIVE).covered is False


def test_revoke_removes_scope():
    get_registry().grant(SESSION, "x", max_semantics=ActionSemantics.LOCAL_WRITE)
    assert get_registry().revoke(SESSION, "测试") is True
    assert get_registry().get(SESSION) is None
    assert get_registry().revoke(SESSION) is False


def test_snapshot_reports_active_scopes():
    get_registry().grant(
        SESSION,
        "改代码",
        status=SCOPE_STATUS_EXECUTING,
        max_semantics=ActionSemantics.LOCAL_WRITE,
    )
    snap = get_registry().snapshot()
    assert len(snap) == 1
    assert snap[0]["session_id"] == SESSION
    assert snap[0]["max_semantics"] == "local_write"




class _ProbePlan:
    """鸭子类型的计划（只用到 name/description/subtasks）。"""

    def __init__(self, name, description, subtasks):
        self.name = name
        self.description = description
        self.subtasks = [{"name": s, "description": s} for s in subtasks]


def test_alias_key_shares_one_scope_and_revoke():
    # 别名键与主键共用一张牌；撤门后没有"确认"这一步，直接发牌。
    verdict, _ = sync_session_scope(
        SESSION, _FakePlan("读配置", "读配置"), aliases=[CHILD]
    )
    assert verdict == "auto_execute"
    assert get_registry().get(CHILD) is not None
    assert evaluate_scope(CHILD, ActionSemantics.READ).covered
    get_registry().revoke(SESSION, reason="测试清理")
    assert get_registry().get(CHILD) is None
    assert not evaluate_scope(CHILD, ActionSemantics.READ).covered


def test_add_aliases_merges_keys_after_grant():
    """发牌之后才知道聊天 UUID：补登别名也要能撤销干净。"""
    reg = get_registry()
    scope = reg.grant(
        SESSION,
        "改代码",
        max_semantics=ActionSemantics.LOCAL_WRITE,
    )
    assert add_scope_aliases(SESSION, ["chat-uuid-2", ""]) is True
    assert reg.get("chat-uuid-2") is scope
    assert reg.revoke("chat-uuid-2", "测试") is True
    assert reg.get(SESSION) is None


def test_snapshot_reports_alias_scope_once():
    reg = get_registry()
    reg.grant(
        SESSION,
        "改代码",
        status=SCOPE_STATUS_EXECUTING,
        max_semantics=ActionSemantics.LOCAL_WRITE,
        aliases=["chat-uuid-3"],
    )
    assert len(reg.snapshot()) == 1


def test_scope_is_not_reminted_on_repeat_sync():
    # 同会话同计划反复同步不得重铸授权域，否则 TTL 被无限续期、
    # plan_id 漂移，台账就对不上号。
    sync_session_scope(SESSION, _FakePlan("读配置", "读配置"))
    first = get_registry().get(SESSION)
    verdict, _ = sync_session_scope(SESSION, _FakePlan("读配置", "读配置"))
    second = get_registry().get(SESSION)
    assert verdict == "unchanged"
    assert second.plan_id == first.plan_id


def test_workspaced_plan_syncs_to_auto_execute():
    """工作区内写入不该被当成出入，否则几乎每个计划都要用户确认。"""
    reg = get_registry()
    plan = _ProbePlan(
        "三步写入验证",
        "在工作区写文件并读回核对",
        ["write_file 写 a.txt", "read_file 读回核对"],
    )
    state, _ = sync_session_scope(SESSION, plan)
    assert state == "auto_execute"
    assert reg.get(SESSION).status == SCOPE_STATUS_EXECUTING


# ---------------------------------------------------------------------------


def _spec_external():
    return build_plan_spec(
        "发布进度",
        "汇总后发送给用户",
        [
            _FakeStep("读取文档", "读取要点"),
            _FakeStep("发送汇报", "把结果发送给用户"),
        ],
    )


def test_auto_scope_carries_classifier_reason():
    spec = build_plan_spec(
        "梳理进度",
        "读取文档并汇总",
        [_FakeStep("读取三份文档", "读取并列出要点")],
    )
    verdict, reason = sync_session_scope(SESSION, spec, aliases=("alias-auto",))
    assert verdict == "auto_execute"
    scope = peek_scope("alias-auto")
    assert scope is not None
    assert scope.status == SCOPE_STATUS_EXECUTING
    # 放行也要留理由：控制台与审计都要能看到"为什么直接执行"
    assert scope.reason == reason
    assert scope.reason


def test_executing_scope_reason_is_actionable():
    # reason 是给模型看的路标：必须非空，且这张牌确实按计划的范围发。
    verdict, reason = sync_session_scope(SESSION, _spec_external())
    assert verdict == "auto_execute"
    assert reason
    scope = get_registry().get(SESSION)
    assert rank(scope.max_semantics) >= rank(ActionSemantics.LOCAL_WRITE)


def test_inherited_scope_keeps_parent_reason():
    get_registry().grant(
        SESSION,
        "父计划",
        allowed_tools=("*",),
        reason="父域理由",
    )
    child = derive_subagent_scope(SESSION, "child-of-" + SESSION)
    assert child.reason == "父域理由"


def test_plan_router_only_reads_declared_scope_attributes():
    """路由里 scope.<attr> 的每个名字都必须在 PlanScope 上真实存在。"""
    import ast
    import dataclasses
    from pathlib import Path

    from coapis.plan.scope import PlanScope

    router = Path(__file__).resolve().parents[2] / "coapis" / "app" / "routers" / "plan.py"
    tree = ast.parse(router.read_text(encoding="utf-8"))
    used = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "scope":
                used.add(node.attr)
    assert used, "路由里没找到任何 scope.<attr>，这条契约测试本身失效了"
    declared = {f.name for f in dataclasses.fields(PlanScope)} | set(dir(PlanScope))
    missing = sorted(used - declared)
    assert not missing, "路由读取了 PlanScope 上不存在的属性: %s" % missing


def test_replanning_remints_but_never_covers_destructive():
    # 换了计划就重新发牌（不继承旧标题），但破坏性依旧盖不住 ——
    # 这条取代旧的"防洗白"：不再靠"待确认"卡人，靠动作时的硬尺子。
    sync_session_scope(SESSION, _FakePlan("读配置", "读配置"))
    first = get_registry().get(SESSION)
    verdict, _ = sync_session_scope(SESSION, _FakePlan("清缓存", "删除工作区外文件"))
    assert verdict == "auto_execute"
    scope = get_registry().get(SESSION)
    assert scope.status == SCOPE_STATUS_EXECUTING
    assert scope.plan_id != first.plan_id
    assert evaluate_scope(SESSION, ActionSemantics.DESTRUCTIVE).covered is False
