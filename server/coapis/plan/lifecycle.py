"""Plan lifecycle helpers shared by the runner and the API layer.

``finish_plan`` in AgentScope moves the plan into ``notebook.storage`` and
sets ``current_plan`` to ``None``. A hook that naively forwards ``None``
makes a finished plan vanish from the UI the moment it completes, so the
final snapshot has to be reconstructed here.

2026-11-19 (计划执行能力优化) — 这里原本只交回**最后一份**计划：一个会话跑过
多个计划时，前面的计划在 UI 上直接消失。实测（29 个真实会话）
``notebook.storage.plans`` 并不随会话状态落盘，所以"历史计划"必须由运行时
自己持久化到 ``agent.coapis_finished_plans``。本模块因此提供三件事：

* :func:`finished_plan_snapshots` —— 进程内可见的全部计划（最旧在前）；
* :func:`merge_finished_plan_snapshots` —— 持久化列表的唯一合并尺子；
* :func:`finished_plan_snapshot` —— 兼容旧调用，返回最新一份。
"""
from __future__ import annotations

import copy
import logging
import re
import os
import time
from typing import Any

from .schemas import outcome_pending, plan_to_response

logger = logging.getLogger(__name__)

#: Session-state key holding the legacy single finished-plan snapshot.
FINISHED_PLAN_KEY = "coapis_finished_plan"
#: Session-state key holding every finished-plan snapshot of a session.
FINISHED_PLANS_KEY = "coapis_finished_plans"
#: How many finished plans we keep per session (newest wins).
MAX_FINISHED_PLANS = 20

# ---------------------------------------------------------------------------
# 「这份计划还算当前吗」的唯一尺子
#
# 计划是会话级状态，面板却是轮次级的展示。两者不挂钩时，任何一次
# /plan/current 轮询都能把历史上最后一份计划捞出来当"当前计划"——用户
# 问"今天有哪些热点"，面板却显示三天前那份已完成的任务。下面的元数据
# 在每次落盘时盖章，读取侧统一按新鲜度裁决。
# ---------------------------------------------------------------------------
#: 随 notebook / 快照一起持久化：上次落盘的时刻（epoch 秒）
PLAN_META_SAVED_AT = "_qp_saved_at"

#: 距上次落盘超过这么久就不再算"当前计划"。默认 30 分钟：够覆盖"模型等
#: 用户确认"的正常停顿，又能挡住隔夜僵尸。设为 0 表示不看新鲜度。
PLAN_CURRENT_MAX_AGE_SECONDS = float(
    os.getenv("COAPIS_PLAN_CURRENT_MAX_AGE", "") or 1800.0,
)


#: v21-C 轮次归属：计划卡片只该出现在「真的动过计划的那一轮」。
#: 原来靠回放工具流水反推计划，把「模型这一轮干了什么」误当成「这一轮计划是
#: 什么」，于是换标题、换个话题都可能把上一份旧清单搬过来。现在改由智能体在
#: 本轮开始时记下当前轮次（``_qp_turn_now``）、在真正改动计划时记下同一次
#: 轮次（``_qp_turn_touch``）；两者相等才算本轮动过。两个属性都不持久化，
#: 进程重启后为空 —— 那时退回原有行为，不会误伤。
PLAN_TURN_NOW_ATTR = "_qp_turn_now"
PLAN_TURN_TOUCH_ATTR = "_qp_turn_touch"
# 本轮在办的那份计划（活对象引用）。收口那一轮 ``current_plan`` 已被
# ``finish_plan`` 清空，快照要靠它把卡留在**本轮**。
PLAN_TURN_PLAN_ATTR = "_coapis_plan_turn_plan"



def mark_plan_turn_now(notebook: Any, turn: Any) -> None:
    """本轮开始时记下轮次；``turn`` 为 None 时清掉，避免拿旧值误判。"""
    if notebook is None:
        return
    try:
        setattr(notebook, PLAN_TURN_NOW_ATTR, turn)
    except Exception:  # pragma: no cover - 属性写入一般不会失败
        logger.debug("plan: mark_plan_turn_now failed", exc_info=True)


def mark_plan_turn_touched(notebook: Any) -> None:
    """本轮真的动过计划（前置规划建计划、或模型调了计划工具）时打点。"""
    if notebook is None:
        return
    try:
        setattr(
            notebook,
            PLAN_TURN_TOUCH_ATTR,
            getattr(notebook, PLAN_TURN_NOW_ATTR, None),
        )
    except Exception:  # pragma: no cover
        logger.debug("plan: mark_plan_turn_touched failed", exc_info=True)
    # 顺手存下本轮正在办的那份计划（活对象引用）：``finish_plan`` 会把
    # ``current_plan`` 清空，快照要靠它在收口那一轮把卡留住。存引用而不是
    # 存名字，收口时看到的勾选状态才是最新的。
    live = getattr(notebook, "current_plan", None)
    if live is not None:
        setattr(notebook, PLAN_TURN_PLAN_ATTR, live)


def plan_touched_this_turn(notebook: Any) -> bool:
    """本轮是否动过计划。没打过点（属性为空）时返回 False，不猜测。"""
    if notebook is None:
        return False
    now = getattr(notebook, PLAN_TURN_NOW_ATTR, None)
    touch = getattr(notebook, PLAN_TURN_TOUCH_ATTR, None)
    return now is not None and touch is not None and now == touch


def stamp_plan_metadata(
    saved: dict,
    *,
    now: float | None = None,
) -> dict:
    """给 notebook 状态字典盖上落盘时刻戳（就地返回同一对象）。"""
    if not isinstance(saved, dict):
        return saved
    saved[PLAN_META_SAVED_AT] = time.time() if now is None else float(now)
    return saved


def plan_saved_at(saved: dict) -> float | None:
    """读出落盘时刻；兼容"计划被包在 SSE 信封里"的两种形状。"""
    if not isinstance(saved, dict):
        return None
    raw = saved.get(PLAN_META_SAVED_AT)
    if raw is None:
        inner = saved.get("plan")
        if isinstance(inner, dict):
            raw = inner.get(PLAN_META_SAVED_AT)
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def plan_age_seconds(saved: dict, *, now: float | None = None) -> float | None:
    """距上次落盘过了多久；没盖过章返回 ``None``。"""
    saved_at = plan_saved_at(saved)
    if saved_at is None:
        return None
    return max(0.0, (time.time() if now is None else float(now)) - saved_at)


def plan_is_current(
    saved: dict,
    *,
    max_age: float | None = None,
    now: float | None = None,
) -> bool:
    """能否把它当作"当前计划"展示。

    没盖过章的一律视为过期：那些正是本规则之前留下的僵尸，宁可少显示，
    也不能让它们跑到毫不相干的轮次上。
    """
    # 轮末退休章：快照冻结进消息后 runner 会撤下 current 并盖这个章
    # （2026-12-18 用户拍板「轮次完成后计划写入历史，不再一直存在」）。
    # 盖过章的一律拒认为当前计划，live 缓存 / 会话落盘兜底都别把它捞回来。
    if saved.get("retired_at_turn_end"):
        return False
    limit = (
        PLAN_CURRENT_MAX_AGE_SECONDS if max_age is None else float(max_age)
    )
    if limit <= 0:
        return True
    age = plan_age_seconds(saved, now=now)
    if age is None:
        return False
    return age <= limit


def retire_plan_at_turn_end(
    notebook: Any, snapshot: dict[str, Any] | None
) -> dict[str, Any] | None:
    """轮末退役：快照已冻结进消息 metadata 后，把本轮计划从 current 撤下。

    没有这一步，current_plan 会带着 in_progress 的步骤活过轮次边界：
    下一轮的 /plan/current 兜底、live 缓存、会话落盘状态都还可能把它捞回来
    冒充「当前计划」（用户 2026-12-18 拍板：轮次完成后计划写入历史，不再
    一直存在）。退役只改 current 归属与盖章，不动历史快照本身；盖上的
    retired_at_turn_end 章让 plan_is_current 一律拒认。

    返回盖过章的快照副本（供调用方持久化/广播），本轮没有计划时返回 None。
    """
    if notebook is None or not isinstance(snapshot, dict) or not snapshot:
        return None
    try:
        if getattr(notebook, "current_plan", None) is None:
            return None
        marked = dict(snapshot)
        marked["retired_at_turn_end"] = True
        # 塞进 last-plan 缓存：下一次 _persist_finished_plans 合并时
        # 退休章随快照进持久化列表，刷新后兜底也认不出它。
        notebook._qp_last_plan_data = marked
        if hasattr(notebook, "retire_current"):
            # B5 甲·甲案（2026-12-26 小蜜蜂拍板）：轮末退役只撤 current
            # 归属并给真值任务打退休标记，**不清空** ``tasks_context``——
            # 否则跨轮 TaskList 永远报"任务没了"（16:32 会话 75982cb1
            # 解剖实证）。归档/门禁的"彻底作废"语义仍走 clear_current。
            notebook.retire_current()
        else:
            notebook.current_plan = None
        return marked
    except Exception:  # pragma: no cover - 防御：退役失败不能炸轮末
        logger.debug("plan: retire at turn end failed", exc_info=True)
        return None


def _stored_plan_objects(notebook: Any) -> list[Any]:
    """Every plan object (or serialized dict) the notebook can still see."""
    stored: list[Any] = []
    try:
        plans = getattr(getattr(notebook, "storage", None), "plans", None)
        if isinstance(plans, dict):
            stored = list(plans.values())
        elif isinstance(plans, (list, tuple)):
            stored = list(plans)
    except Exception:  # pragma: no cover - defensive
        stored = []
    return stored


def _normalize_finished(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Truthfully restate a plan's final state and mark it as finished."""
    snapshot = dict(snapshot)
    states = [
        s.get("state")
        for s in (snapshot.get("subtasks") or [])
        if isinstance(s, dict)
    ]
    if not states:
        snapshot["state"] = "done"
    elif all(s == "done" for s in states):
        snapshot["state"] = "done"
    elif all(s == "todo" for s in states):
        snapshot["state"] = "abandoned"
    elif all(s == "retired" for s in states):
        # 甲案：整份轮末退休的计划——归档时如实报 retired，不冒充
        # abandoned（用户没放弃它，只是这轮结束了）。
        snapshot["state"] = "retired"
    else:
        snapshot["state"] = "in_progress"
    snapshot["finished"] = True
    return snapshot


def plan_really_done(snapshot: dict[str, Any]) -> bool:
    """「跑完了」的唯一尺子：state 是 done，**且每一步都真打上了勾**。

    为什么不能只看 id/finished：runner 只在新开一份计划时才清空
    ``current_plan``，于是本会话最后一份计划会永远「还是 current」。实测
    会话 1e9c20b7 四步全 done、finished_at 已落，卡片仍显示「进行中」且一直
    轮询——就是因为它无条件地把自己报成 unfinished。

    为什么也不能只看 state：``_normalize_finished`` 的 state 是按子任务**推断**
    的（全 todo 会被推成 abandoned），那种计划其实还没开工、仍可能由 runner
    继续推，不能当终点态（2026-11-20 面板停在「3/5」不动就是这么来的）。
    """
    if str(snapshot.get("state") or "") != "done":
        return False
    states = [
        str(s.get("state") or "")
        for s in (snapshot.get("subtasks") or [])
        if isinstance(s, dict)
    ]
    return bool(states) and all(s == "done" for s in states)


def finished_plan_snapshots(notebook: Any) -> list[dict[str, Any]]:
    """All plans this notebook still knows about, oldest first.

    Preference order per plan: the objects parked in ``notebook.storage``
    (agentscope keeps finished plans there with their true final state),
    then ``notebook._qp_last_plan_data`` — the last snapshot a change hook
    observed while the plan was still live.
    """
    snapshots: list[dict[str, Any]] = []
    for item in _stored_plan_objects(notebook):
        if isinstance(item, dict):
            snapshots.append(dict(item))
            continue
        try:
            snapshots.append(plan_to_response(item).model_dump())
        except Exception:
            logger.debug(
                "Could not serialize stored plan; trying the next one",
                exc_info=True,
            )

    last = getattr(notebook, "_qp_last_plan_data", None)
    if isinstance(last, dict) and last:
        ids = {s.get("id") for s in snapshots}
        if last.get("id") not in ids:
            snapshots.append(dict(last))

    if not snapshots:
        return []

    finished = [_normalize_finished(s) for s in snapshots]
    # The live plan, if any, is not "finished".
    try:
        current_id = getattr(getattr(notebook, "current_plan", None), "id", None)
    except Exception:  # pragma: no cover - defensive
        current_id = None
    if current_id is not None:
        for snap in finished:
            if snap.get("id") == current_id and not plan_really_done(snap):
                snap["finished"] = False

    try:
        notebook._qp_last_plan_data = finished[-1]
    except Exception:  # pragma: no cover - defensive
        pass
    return finished


def finished_plan_snapshot(notebook: Any) -> dict[str, Any] | None:
    """Rebuild the final snapshot of the most recently finished plan."""
    snapshots = finished_plan_snapshots(notebook)
    if not snapshots:
        return None
    for snap in reversed(snapshots):
        if snap.get("finished"):
            return snap
    return snapshots[-1]


def merge_finished_plan_snapshots(
    existing: Any,
    fresh: list[dict[str, Any]],
    limit: int = MAX_FINISHED_PLANS,
) -> list[dict[str, Any]]:
    """Merge freshly observed plans into the persisted list.

    Single source of truth for "what has this session planned so far":
    both the runner (writing) and the API (reading) go through it, so the
    two sides can never disagree about ordering or de-duplication.
    """
    merged: list[dict[str, Any]] = []
    if isinstance(existing, (list, tuple)):
        merged.extend(dict(s) for s in existing if isinstance(s, dict))
    elif isinstance(existing, dict) and existing:
        merged.append(dict(existing))

    seen = {s.get("id") for s in merged}
    for snap in fresh or []:
        if not isinstance(snap, dict):
            continue
        sid = snap.get("id")
        if sid in seen:
            # Refresh the newer copy in place, keeping chronological order.
            for idx, old in enumerate(merged):
                if old.get("id") == sid:
                    merged[idx] = {**old, **snap}
                    break
            continue
        seen.add(sid)
        # 只有首次进台账的快照才盖落盘时刻；已在台账里的沿用原时刻。
        # 这样"历史上的已完成计划"才会随时间变陈旧，不再冒充当前计划。
        if PLAN_META_SAVED_AT not in snap:
            snap[PLAN_META_SAVED_AT] = time.time()
        merged.append(dict(snap))

    if limit and len(merged) > limit:
        merged = merged[-limit:]
    return merged


# ---------------------------------------------------------------------------
# 跨轮持久化 / 恢复（2026-11-20 定位）
# ---------------------------------------------------------------------------

# agentscope 的 ``ReActAgent.__init__`` 只是把 ``plan_notebook`` 当普通属性
# 挂着（没有 ``register_state``），所以 ``agent.state_dict()`` 里根本没有它，
# ``load_session_state`` 也就无从恢复。实测 32 个会话文件里 ``current_plan``
# 全是 None：计划只在单轮内存里活着，用户回复"确认"的那一轮拿不到计划，
# 模型把三步全跑完、``finish_plan`` 仍报 "There is no plan to finish"，
# 前端卡片永远停在 0/3。下面两个函数是这条链路上唯一的落盘/恢复通路。

RESUMABLE_PLAN_STATES = ("todo", "in_progress")


def notebook_state_payload(notebook: Any) -> dict:
    """把计划本序列化成可写进 session store 的 dict；不可用时返回 ``{}``。"""
    if notebook is None:
        return {}
    try:
        state = notebook.state_dict()
    except Exception:  # pragma: no cover - SDK 内部结构变化
        logger.warning("plan notebook state_dict failed", exc_info=True)
        return {}
    # 盖上落盘时刻与轮次：读取侧据此判断"这份计划还是不是当前的"。
    return stamp_plan_metadata(dict(state))


def restore_notebook_state(notebook: Any, saved: Any) -> bool:
    """把上一轮持久化的计划本装回新建的实例。

    只恢复还没跑完的计划（``todo`` / ``in_progress``）：已完成或已放弃的计划
    不该在下一轮复活。返回 ``True`` 表示 ``notebook.current_plan`` 已可用。
    """
    if notebook is None or not isinstance(saved, dict) or not saved:
        return False
    current = saved.get("current_plan")
    if not isinstance(current, dict):
        return False
    if current.get("state") not in RESUMABLE_PLAN_STATES:
        return False
    # 状态白名单挡不住"一直挂着没动的僵尸"：再按新鲜度拦一道。
    if not plan_is_current(saved):
        return False
    try:
        notebook.load_state_dict(copy.deepcopy(saved), strict=False)
    except Exception:  # pragma: no cover - SDK 内部结构变化
        logger.warning("plan notebook restore failed", exc_info=True)
        return False
    return getattr(notebook, "current_plan", None) is not None


# ---------------------------------------------------------------- 本轮计划快照
# 计划卡过去只活在"当前会话"这一个视图里：刷新一次换一批，历史轮次里的计划
# 跟着一起消失。小蜜蜂 2026-11-24 拍板：计划和进度是聊天输出的一部分，应该
# 跟着那一轮的消息一起存进聊天记录，各轮独立。这里负责把"这一轮动过的计划"
# 取出来；落库点见 runner._annotate_turn_resources。

# 只认"真的动了计划"的工具。view_subtasks / get_subtask_count 这类只读的不算，
# 否则一个只是瞟了一眼进度的轮次也会凭空长出一张计划卡。
PLAN_TURN_TOOLS: frozenset[str] = frozenset(
    {
        "create_plan",
        "revise_current_plan",
        "update_subtask_state",
        "finish_subtask",
        # B5 甲：native 轨计划工具是原生 Task 四工具里的两个**写**工具
        # （TaskGet/TaskList 只读，动了也不长卡片）。v1 消息里不会出现
        # 这两个名字，加进来对 v1 轨零影响。
        "TaskCreate",
        "TaskUpdate",
    },
)


def plan_to_dict(raw: dict[str, Any]) -> dict[str, Any]:
    """计划字典 → 前端认识的快照（接口与落库共用这一把尺子）。

    /api/plan/updates 推的、/api/plan/current 给的、消息 metadata 里存的，
    必须是同一份字段：否则刷新一次，卡片上的"已完成"会自己变。
    """
    subtasks = []
    for st in raw.get("subtasks", []):
        if not isinstance(st, dict):
            continue
        entry = {
            "name": st.get("name", ""),
            "description": st.get("description", ""),
            "expected_outcome": st.get("expected_outcome", ""),
            "outcome": st.get("outcome"),
            "state": st.get("state", "todo"),
            "created_at": st.get("created_at"),
            "finished_at": st.get("finished_at"),
        }
        # Same ruler as plan_to_response, so a snapshot persisted before
        # this field existed still reports "结果待补" truthfully.
        entry["outcome_pending"] = bool(st.get("outcome_pending")) or (
            outcome_pending(
                entry["expected_outcome"],
                entry["outcome"],
                entry["state"],
            )
        )
        subtasks.append(entry)
    return {
        "id": raw.get("id", ""),
        "name": raw.get("name", ""),
        "description": raw.get("description", ""),
        "expected_outcome": raw.get("expected_outcome", ""),
        "state": raw.get("state", "todo"),
        "subtasks": subtasks,
        "created_at": raw.get("created_at"),
        "finished_at": raw.get("finished_at"),
        # finished 的唯一尺子见本文件 plan_really_done：runner 只在
        # 新开计划时才清 current，不能靠「它还是不是 current」判定在跑。
        "finished": bool(raw.get("finished")) or plan_really_done(raw),
        "outcome": raw.get("outcome"),
    }


def used_plan_tools(agent_messages: list) -> bool:
    """这一轮是否真的调用过计划工具。

    拿工具调用作证，不拿模型的自述当证据：模型说"我建了个计划"不算，
    真发了 create_plan 才算。
    """
    for msg in agent_messages or []:
        content = getattr(msg, "content", None)
        if content is None and isinstance(msg, dict):
            content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            block_type = getattr(block, "type", None) or (
                block.get("type") if isinstance(block, dict) else None
            )
            if block_type != "tool_use":
                continue
            name = getattr(block, "name", None) or (
                block.get("name") if isinstance(block, dict) else None
            )
            if name in PLAN_TURN_TOOLS:
                return True
    return False


def storage_plans(state: dict[str, Any]) -> list[dict[str, Any]]:
    """从 state_dict 里取出全部计划。

    agentscope 把 storage 存成 {"plans": {id: 计划}}，不是列表。按列表遍历
    只会拿到字符串键 "plans"，一个计划都取不出来。
    """
    storage = state.get("storage")
    if isinstance(storage, dict):
        plans = storage.get("plans")
        if isinstance(plans, dict):
            return [p for p in plans.values() if isinstance(p, dict)]
        if isinstance(plans, list):
            return [p for p in plans if isinstance(p, dict)]
    if isinstance(storage, list):
        return [p for p in storage if isinstance(p, dict)]
    return []


def turn_plan_snapshot(
    notebook: Any,
    agent_messages: list,
) -> dict[str, Any] | None:
    """这一轮的计划快照；这一轮没动计划就返回 None，前端也就不长卡片。

    「这一轮动没动计划」以前只认一件事：本轮助手消息里有没有计划工具调用。
    前置规划（v21-C 决策 D1）之后多了一条 —— 计划是进入推理循环**之前**由
    智能体建好的，模型一次计划工具都没调，卡片也该在。所以命中条件放宽为
    二者取其一：

    - 智能体打点说本轮动过计划（``plan_touched_this_turn``）；
    - 本轮助手消息里出现了计划工具调用（打点丢失时的兜底）。

    v21-C 决策 D3：**删掉**「计划办完后回退取 ``storage.plans[-1]``」这条路。
    它是幽灵计划的来源 —— 本轮既没建也没改，卡片却把上一份清单搬了回来，
    用户问「今天有哪些热点」，标题栏挂着「排查服务器负载高」。历史计划仍留在
    ``storage`` 里，用户主动打开计划面板照样能看，只是不该冒充本轮的计划。
    """
    if notebook is None:
        return None
    if not (plan_touched_this_turn(notebook) or used_plan_tools(agent_messages)):
        return None
    try:
        state = notebook_state_payload(notebook)
    except Exception:  # pragma: no cover - SDK 内部结构变化
        logger.warning("plan: snapshot state_dict failed", exc_info=True)
        return None
    current = state.get("current_plan")
    raw = current
    if not isinstance(raw, dict):
        # 唯一的例外是**办完的那一轮**必须有卡可看：``finish_plan`` 会把
        # ``current_plan`` 清成 ``None``（实测 agentscope ``_plan_notebook.py:727``
        # 只把计划存进 storage，界面上就不再显示）。本轮打点时存下的那份引用
        # 就是答案：它只可能是本轮办过的计划，其它轮次没存过。仍不允许「取最后
        # 一份历史计划」—— 那会把上一轮的幽灵计划画进新轮次（2026-11-28 实测
        # 会话 92a185e7：用户问「今天有哪些热点」，卡片标题却是上一轮的
        # 「排查服务器负载高」）。
        saved = getattr(notebook, PLAN_TURN_PLAN_ATTR, None)
        if saved is None:
            return None
        try:
            raw = dict(saved)
            if not isinstance(saved, dict):
                raw = plan_to_response(saved).model_dump()
        except Exception:  # pragma: no cover - 取不到就不显示，不猜
            return None
        raw.pop("current_plan", None)
    # 统一走 ``plan_to_dict`` 规范化：前端字段（finished / subtasks[].state
    # / outcome 等）都由它产出，自己拼 dict 会漏字段（实测漏过 finished，
    # 前端拿不到收口状态）。收口那份可能不带 id，故校验放宽到 id 或 name。
    if not raw.get("id") and not raw.get("name"):
        return None
    return plan_to_dict(raw)

# ---------------------------------------------------------------------------
# 本轮归属：一个计划只能被"认领它的那一轮"授权与收口
# ---------------------------------------------------------------------------

#: 计划对象上记录认领轮次的属性。刻意不进 ``state_dict``：进程重启后自然
#: 失效，重启后的第一次恢复只能走"显式认领"，不会带着旧授权复活。
PLAN_TURN_ATTR = "_coapis_claimed_turn"


def claim_plan_for_turn(
    notebook: "PlanNotebook",
    plan=None,
    turn: Optional[int] = None,
) -> Optional[int]:
    """给计划盖上"本轮"的章，返回章上的轮次（盖不上返回 ``None``）。

    只有盖过章、且章上轮次与本轮一致的计划，才算 ``current_plan_for_turn``
    的答案——授权域和收口都只认它。这样上一轮遗留的计划无论通过哪条路回到
    ``current_plan`` 上，都拿不到本轮的工具授权，也不会被本轮的工具证据勾掉
    步骤。
    """
    if plan is None:
        plan = getattr(notebook, "current_plan", None)
    if plan is None:
        return None
    if turn is None:
        turn = getattr(notebook, PLAN_TURN_NOW_ATTR, None)
    if not isinstance(turn, int):
        return None
    try:
        setattr(plan, PLAN_TURN_ATTR, turn)
    except Exception:  # pragma: no cover - 数据类加了 __slots__ 之类
        logger.warning("[plan] 计划无法记录认领轮次，授权与收口将跳过")
        return None
    return turn


def claimed_turn(plan) -> Optional[int]:
    """计划被哪一轮认领；没盖过章返回 ``None``。"""
    value = getattr(plan, PLAN_TURN_ATTR, None)
    return value if isinstance(value, int) else None


def current_plan_for_turn(notebook: "PlanNotebook"):
    """本轮的当前计划；不属于本轮一律当作"没有计划"。

    跨轮恢复只有两条合法出路：新话题时旧计划被丢弃（``plan_resume_allowed``
    返回 False），确认续跑时旧计划被显式认领到本轮（``adopt_resumed_plan``）。
    除此之外出现在 ``current_plan`` 上的计划都算来路不明，宁可当没有——
    漏放一次自动收口，比重复劳动危险得多。
    """
    plan = getattr(notebook, "current_plan", None)
    if plan is None:
        return None
    turn = getattr(notebook, PLAN_TURN_NOW_ATTR, None)
    stamp = claimed_turn(plan)
    if turn is None or stamp is None or stamp != turn:
        return None
    return plan


def adopt_resumed_plan(
    notebook: "PlanNotebook",
    turn: Optional[int] = None,
) -> Optional[int]:
    """把"刚跨轮恢复、还没盖本轮章"的计划认领到本轮。

    只认领没盖章的——那是 runner 判定为合法续跑后恢复进来的上一轮计划；
    已经盖过章的（本轮新建的计划）一律不碰。
    """
    plan = getattr(notebook, "current_plan", None)
    if plan is None or claimed_turn(plan) is not None:
        return None
    return claim_plan_for_turn(notebook, plan, turn)


#: 句子长过这个字数、又带着任务动词，就算"另起一件事"。
NEW_TASK_MIN_CHARS = 10

#: 短过这个字数、又不像在下任务，就当作对上一轮的答复（确认、选方案）。
SHORT_REPLY_CHARS = 8

#: 明确的"接着做"用词；句子再长也算回应，不是新任务。
_CONTINUATION_MARKERS = (
    "继续", "接着", "接下来", "然后呢", "还有呢", "照旧", "按原计划", "原计划",
    "好的", "行", "嗯", "对", "是的", "确认", "同意", "可以", "没问题", "没错",
    "执行吧", "跑吧", "做吧", "开始吧", "改吧", "查吧", "去吧", "就这样",
    "刚才", "上一轮", "上面", "那个计划", "这个计划", "第一步", "第二步",
    "第三步", "第四步", "步骤", "方案",
    "go", "ok", "okay", "yes", "sure", "continue", "resume",
)

#: 下任务的口气。长句里出现这些词，就不该被当成答复。
_TASK_MARKERS = (
    "请", "帮我", "麻烦", "分析", "看看", "看下", "查看", "查一下", "查查",
    "解释", "介绍", "什么", "如何", "怎么", "为什么", "哪些", "哪里", "列出",
    "对比", "总结", "评估", "设计", "实现", "修复", "优化", "部署", "讲讲",
    "说说", "读一下", "找找", "有哪些", "是否", "能否", "告诉我", "给我",
)

#: 光秃秃的选项答复："2"、"b"、"第三个"。
_OPTION_RE = re.compile(
    r"^(?:第?[0-9a-h]|[0-9a-h][个条项]?|第[一二三四五六七八九十][个条项]?)"
    r"[。.！!？?~～]?$",
)


def request_is_new_topic(text: str) -> bool:
    """这条消息是不是"另起一件事"——只用规则判断，不调决策模型。

    顺序不能反：先认任务口气（长句带「请/帮我/分析」就是新活，哪怕句子里
    混着"好""可以"这种词），再认明确的续跑用词和光秃秃的选项答复，最后
    兜底——长得像句话又不像答复的，按新话题处理。判不准时宁可丢旧计划：
    用户说一句"继续"就能续回来，而旧计划的授权域替新任务放行工具，是
    绕过审批。
    """
    stripped = (text or "").strip().lower()
    if not stripped:
        return False
    if len(stripped) >= NEW_TASK_MIN_CHARS and any(
        word in stripped for word in _TASK_MARKERS
    ):
        return True
    if any(word in stripped for word in _CONTINUATION_MARKERS):
        return False
    if _OPTION_RE.match(stripped):
        return False
    return len(stripped) > SHORT_REPLY_CHARS

def plan_resume_allowed(
    saved: Optional[dict],
    user_text: str,
    awaiting_confirmation: bool = False,
) -> tuple[bool, str]:
    """上一轮的计划能不能续到这一轮（跨轮恢复前问这个）。

    返回 ``(能续, 原因)``。新话题不续：那份计划描述的是另一件事，继承过来
    会拿走本轮的授权域，收口还会把不相干的步骤勾成"已完成"。上一轮正在等
    用户确认时（``awaiting_confirmation``）无条件续跑——那时用户说长说短
    都是在答复这次确认。
    """
    if not isinstance(saved, dict) or not saved:
        return False, "empty"
    # 存下来的是 ``state_dict()``：顶层只有 storage 和 current_plan，
    # 计划本本（含 state/name）在 current_plan 底下。
    current = saved.get("current_plan")
    if not isinstance(current, dict) or not current:
        return False, "empty"
    state = str(current.get("state") or "").lower()
    if state not in ("todo", "in_progress"):
        return False, "state=%s" % (state or "?")
    if awaiting_confirmation:
        return True, "awaiting_confirmation"
    if request_is_new_topic(user_text):
        return False, "new_topic"
    return True, "continuation"

def _make_claiming_wrapper(notebook: "PlanNotebook", original):
    """把建计划的调用包一层：计划一落地就盖上本轮的章。"""

    import functools

    @functools.wraps(original)
    async def wrapper(*args, **kwargs):
        result = await original(*args, **kwargs)
        claim_plan_for_turn(
            notebook,
            getattr(notebook, "current_plan", None),
        )
        return result

    return wrapper


def wrap_plan_creation(notebook: "PlanNotebook") -> bool:
    """让模型自己创建的计划也算「本轮建的」（只包一次）。

    ``list_tools()`` 交出的是绑定方法，一旦注册进工具箱就再也换不掉，
    所以必须在注册之前包。包晚了不会报错，只会让本轮新建的计划拿不到
    授权域、也等不到自动收口——那是安静地坏掉。
    """
    if getattr(notebook, "_coapis_wrapped", False):
        return False
    wrapped = 0
    for name in ("create_plan", "revise_current_plan"):
        original = getattr(notebook, name, None)
        if original is None:
            continue
        setattr(notebook, name, _make_claiming_wrapper(notebook, original))
        wrapped += 1
    notebook._coapis_wrapped = True
    return wrapped > 0