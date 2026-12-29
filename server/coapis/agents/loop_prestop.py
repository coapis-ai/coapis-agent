# -*- coding: utf-8 -*-
"""防提前收工自检闸（prestop gate，波次1，2026-12-26）。

**问题**：auto-continue 的续跑提示是 generic 的（"请继续，别停在半成品上"），
模型经常回一句"任务已完成"就草草收场——用户要的东西其实没交付。对面
QwenPaw 用 qualitative rubric + JSON 三字段做收尾自检，实测判官槽位常跑
0.6B~7B 小模型，JSON 是失败常态（D5·A3 已实证），照搬必翻车。

**本模块的做法**（结合 CoApis 特性的两处实证偏离）：

* **单字契约**：只要 ``DONE`` 或 ``CONTINUE: 句子``。解析不出就弃权
  （fail-open 回退现行为），绝不因格式问题卡住主链。
* **不做 reset_peers**：我方停滞/打转计数由**工具结果**喂数
  （ReasoningLoopDetector.observe_result），text-only 续跑不产生工具调用，
  天然不滚雪球。对面的子轮重置是它按迭代计数架构的补丁，搬过来是伪需求。

**三态灰度**（D1 拍板，默认 shadow 起步）：

* ``off``     —— 与改动前逐字节一致；
* ``shadow``  —— 行为不变，判定 fire-and-forget 后台入账攒灰度数据
                 （台账桶 ``premature_stop``，action=observe）；
* ``enforce`` —— 判 done 跳过续跑直接收尾（台账 action=finalize）；
                 判 continue 注入完成标准自检提示（含证据）后续跑。

**决策模型依赖铁律**：槽位空 → :func:`prestop_ready` 结构性不发射
（0 台账白跑行，对齐 fire_advisor 同款判据）；超时/解析失败/异常 →
:func:`judge_prestop` 返回 None → 调用方 fail-open 回退现行为。
判断本身走决策网关（预算/熔断/台账全包），不自建 HTTP 通道。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)

#: 后台影子任务的强引用（防 GC 半途回收；done 回调自清理）
_pending: set[asyncio.Task] = set()

#: 单字契约提示（D5·A3 同款取舍：不拼 JSON_ONLY——它是反向指令）
CONTRACT_PROMPT = (
    "如果用户的每一项要求都已完成，只回答：DONE\n"
    "如果还有没做完的，回答：CONTINUE: 缺什么（20字以内）\n"
    "只回答这两者之一，不要解释，不要输出其他内容。"
)


# ── 阈值读取（含 native 轨 hub 断链修复）────────────────────────────

def current_thresholds(agent: Any):
    """读本 agent 的生效闸阈值。

    **native 轨断链修复（2026-12-26 实测）**：``_decision_hub`` 是 v1
    react_agent 的方法，native 轨 MRO 全链 0 命中（三文件计数实证）——
    只认它的话，治理卡保存的阈值永远到不了 native 闸（只有 env 生效）。
    故 agent 级方法缺席时回落全局 :func:`get_hub_config`（决策中枢面板
    写的就是这份 decision_hub.json，30s TTL + 写时失效，保存即生效）。
    """
    from coapis.agents.loop_gates import GateThresholds

    getter = getattr(agent, "_decision_hub", None)
    hub = getter() if callable(getter) else None
    if hub is None:
        try:
            from coapis.decision.config import get_hub_config

            hub = get_hub_config()
        except Exception:  # noqa: BLE001 - 拿不到就按纯 env/默认判
            hub = None
    return GateThresholds.effective(hub)


# ── 结构性判据：决策模型在不在岗 ────────────────────────────────────

def prestop_ready(agent: Any) -> bool:
    """决策模型槽位是否在岗（结构性判据，判官不上岗就不发射）。

    判据与 :func:`coapis.decision.hub_advisor.fire_advisor` 同一句
    （provider_id / model），免得两处各判一套、又长出"写读键名不一致"。
    槽位空时若照打，网关每一发都在 no_model 层落一行台账，"台账 0 白跑行"
    这条验收就破了——所以**结构上不发射**，不是在台账侧过滤。

    供给总闸（``_supply_switch_off``）不用在这里判——
    :func:`get_judge_provider_config` 内部第一句就是它，熄火时返回 None，
    这里再判一遍就是第二把尺子。
    """
    try:
        from coapis.decision.config import get_hub_config

        hub = get_hub_config()
        if hub is None:
            return False
        if not hub.post_enabled("prestop"):
            return False
        from coapis.decision.resolver import get_judge_provider_config

        slot = get_judge_provider_config(hub)
        return bool(slot and slot.get("provider_id") and slot.get("model"))
    except Exception:  # noqa: BLE001 - 取不到判据按"没配"处理，宁可不问
        return False


# ── 单字契约解析 ─────────────────────────────────────────────────────

def parse_prestop(text: Any) -> tuple[str, str] | None:
    """解析 ``DONE`` / ``CONTINUE: 句子``；解析不出返回 None（弃权）。

    只认**整行**契约（首行）：混排表述（"DONE 还是 CONTINUE"）一律弃权
    ——小模型最常见的翻车方式就是把两种答案都写上，那种输出读不出意图，
    硬猜一半 done 一半 continue 比不判更坏。
    """
    s = str(text or "").strip()
    if not s:
        return None
    head = s.split("\n", 1)[0].strip()
    up = head.upper()
    if up in ("DONE", "DONE.", "DONE。"):
        return ("done", "")
    for prefix in ("CONTINUE:", "CONTINUE："):
        if up.startswith(prefix):
            return ("continue", head[len(prefix):].strip()[:200])
    return None


# ── 提示词 ───────────────────────────────────────────────────────────

def build_prompt(*, query: str, tail: str) -> str:
    """自检提示词：用户原话目标 + 待收尾的答复全文。

    证据只给"用户要什么"与"它答了什么"两端——不给工具流水（那是
    advisor 的活）；自检要判的是**交付完成度**，不是动作合理性。
    """
    q = (query or "").strip()[:600] or "（取不到用户原话，按答复自身完整性判）"
    t = (tail or "").strip()[:1500]
    return (
        "用户的目标：\n"
        f"{q}\n\n"
        "智能体当前的收尾答复（它想就此结束）：\n"
        f"{t}\n\n"
        "对照用户目标逐项检查：上面的答复是否已经把用户要求的事情**全部**"
        "做完？特别注意用户点名的东西（文件、测试、部署、多个子项）是否都有交代。\n\n"
        + CONTRACT_PROMPT
    )


# ── 判定（enforce 轨：同步 await）──────────────────────────────────

async def judge_prestop(
    agent: Any,
    tail_text: str,
    *,
    hub: Any = None,
) -> dict[str, Any] | None:
    """要一次「真完成还是早停」判定（永不抛异常）。

    Returns:
        ``{"judgment": "done"|"continue"|"abstain", "evidence": str,
        "layer": str}``；槽位空（结构性不发射）或异常返回 ``None``
        ——调用方对 None 一律 fail-open 回退现行为。
    """
    try:
        if not prestop_ready(agent):
            return None  # 结构上不发射：不占台账行、不烧预算
        from coapis.decision.config import get_hub_config

        cfg = hub if hub is not None else get_hub_config()

        def _parse(text: str) -> dict[str, Any] | None:
            hit = parse_prestop(text)
            if hit is None:
                return None  # 解析失败走网关 rule_fallback（L3 记账）
            judgment, evidence = hit
            return {"judgment": judgment, "evidence": evidence}

        from coapis.decision.gateway import get_judge_gateway

        reply = await get_judge_gateway().judge(
            purpose="prestop",
            # 不拼 JSON_ONLY：单字契约下它是反向指令（会逼模型吐 JSON），
            # 格式失败又吃 breaker 失败计数——advisor 批次的同款教训。
            system="你是交付完成度核查员。只回答 DONE 或 CONTINUE: 句子。",
            user=build_prompt(query=_resolve_query(agent), tail=tail_text),
            parse=_parse,
            rule_fallback=lambda: {
                "judgment": "abstain",
                "evidence": "",
            },
            describe=lambda v: str(v.get("judgment") or ""),
            hub=cfg,
            scope=_scope(agent),
        )
        value = getattr(reply, "value", None) or {}
        judgment = str(value.get("judgment") or "abstain")
        if judgment not in ("done", "continue", "abstain"):
            judgment = "abstain"
        layer = str(getattr(reply, "hit_layer", "") or "")
        return {
            "judgment": judgment,
            "evidence": str(value.get("evidence") or ""),
            "layer": layer or "model",
        }
    except Exception:  # noqa: BLE001 - 自检是增强项，异常不得影响主链
        logger.debug("[Prestop] 判定异常（已吞，按弃权回退）", exc_info=True)
        return None


# ── 影子轨（shadow：fire-and-forget，零延迟零行为变化）──────────────

def fire_prestop_shadow(
    agent: Any,
    tail_text: str,
    chain: Any,
) -> asyncio.Task | None:
    """发射一次影子自检（不 await；判定只入账攒灰度数据）。

    台账口径说实话：shadow 的行是"如果开了 enforce 会怎样"的灰度证据
    （action=observe），不是拦截记录——治理页读时用 action 列区分。
    """
    try:
        if not prestop_ready(agent):
            return None  # 结构上不发射：0 白跑行
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    task = loop.create_task(
        _run_shadow(agent, tail_text, chain),
        name="coapis-prestop-shadow",
    )
    _pending.add(task)
    task.add_done_callback(_pending.discard)
    return task


async def _run_shadow(agent: Any, tail_text: str, chain: Any) -> None:
    try:
        res = await judge_prestop(agent, tail_text)
        if res is None or chain is None:
            return
        chain.observe_prestop(
            judgment=res["judgment"],
            layer=res["layer"],
            evidence=res["evidence"],
            gated=False,
            mode="shadow",
        )
        logger.info(
            "[Prestop] shadow 判定=%s layer=%s evidence=%s",
            res["judgment"], res["layer"], res["evidence"][:60],
        )
    except Exception:  # noqa: BLE001 - 影子是旁路，异常不得影响任何事
        logger.debug("[Prestop] 影子任务异常（已吞）", exc_info=True)


# ── 小工具 ───────────────────────────────────────────────────────────

def _resolve_query(agent: Any) -> str:
    """取本轮用户原话（自检要对照的"目标"就是它）。"""
    try:
        q = str(getattr(agent, "_current_query", "") or "")
        if q:
            return q
        meth = getattr(agent, "_resolve_query", None)
        if callable(meth):
            return str(meth() or "")
    except Exception:  # noqa: BLE001
        pass
    return ""


def _scope(agent: Any) -> dict[str, Any]:
    """网关台账身份（与 advisor/fire 同款口径）。"""
    ctx = getattr(agent, "_request_context", None) or {}
    try:
        ctx = dict(ctx)
    except Exception:  # noqa: BLE001
        ctx = {}
    return {
        "user_id": str(ctx.get("user_id") or ""),
        "agent_id": str(ctx.get("agent_id") or getattr(agent, "name", "") or ""),
        "chat_id": str(ctx.get("chat_id") or ""),
        "session_id": str(ctx.get("session_id") or ""),
    }


__all__ = [
    "CONTRACT_PROMPT",
    "build_prompt",
    "current_thresholds",
    "fire_prestop_shadow",
    "judge_prestop",
    "parse_prestop",
    "prestop_ready",
]