# -*- coding: utf-8 -*-
"""计划级「等你确认」门撤除后的反证锁（2026-12 拍板）。

要锁的三件事：
1. 后端不再存在"要求用户去点确认"的第二套确认机制（提示注入、话术、状态拦停）；
2. 仅存的拦停是执行域收口（stalled），且仍然写台账；
3. 前端不再引用确认接口与文案，四语言里不留孤儿键。

这里刻意用源码文本与 JSON 结构做断言：这些残留不会让测试变红，却会
在运行时变成"点了没反应"的装饰，只能靠静态锁住。
"""
import io
import json
import os

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SERVER = os.path.join(ROOT, "coapis")
CLIENT = os.path.join(ROOT, "..", "client", "src")


def _read(path):
    with io.open(path, encoding="utf-8") as fh:
        return fh.read()


def test_no_confirm_hint_injector_left():
    """注入"先取得用户确认"的函数必须整体消失，且无人调用它。"""
    src = _read(os.path.join(SERVER, "agents", "react_agent.py"))
    assert "_inject_plan_confirm_hint" not in src
    assert "取得用户确认" not in src


def test_gate_does_not_read_pending_status():
    """门禁不得再按 pending 拦停，也不得留"确认门/确认方案"这类幽灵话术。"""
    src = _read(os.path.join(SERVER, "agents", "tool_guard_mixin.py"))
    veto = src.split("def _plan_scope_veto", 1)[1].split("\n    def ", 1)[0]
    assert "SCOPE_STATUS_PENDING" not in veto
    assert "SCOPE_STATUS_STALLED" in veto
    for ghost in ("计划确认门", "确认方案后", "/plan confirm"):
        assert ghost not in src


def test_card_has_no_confirm_ui():
    """进度卡不得再出现确认条、确认按钮或确认接口调用。"""
    src = _read(os.path.join(CLIENT, "pages", "Chat", "components", "ChatPlanCard.tsx"))
    for tok in ("confirmPlan", "pendingConfirm", "setConfirming", "plan.confirm"):
        assert tok not in src, tok


def test_api_module_dropped_confirm_endpoint_client():
    src = _read(os.path.join(CLIENT, "api", "modules", "plan.ts"))
    assert "confirmPlan" not in src
    assert "ConfirmPlanResponse" not in src


def test_locale_has_no_orphan_confirm_keys():
    """四语言里 plan.confirm* 必须齐刷刷不存在（缺一家就是半套）。"""
    keys = ("confirmTitle", "confirmHint", "confirmAction",
            "confirmSuccess", "confirmFailed")
    for lang in ("zh.json", "en.json", "ja.json", "ru.json"):
        with io.open(os.path.join(CLIENT, "locales", lang), encoding="utf-8") as fh:
            data = json.load(fh)
        plan = data.get("plan", {})
        for k in keys:
            assert k not in plan, "%s plan.%s" % (lang, k)
