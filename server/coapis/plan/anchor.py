"""任务意图锚点（Intent Anchor）— 批次 1 规则层。

背景（2026-12-12 意图识别深度分析）：全链路的"意图"一直等于**最后一条
消息的裸文本**——``_prepare_plan_gate`` 里 ``self._hub_goal = text``，
命名取 ``goal[:40]``，验收岗/顾问/经验抽取全都读这同一个值。后果：

- 用户中途纠正（"不是这个，我要的是 X"）时，``_prepare_plan_gate`` 因
  "已有活动计划"直接 return，纠正文本永远进不了 ``_hub_goal``，
  验收岗继续拿旧目标验收，越做越偏；
- 计划名 = 第一条消息前 40 字，长句截断后用户看不懂；
- 验收口径、交付物列表根本不存在于链路里。

本模块给出结构化锚点：目标（含用户原话）+ 交付物 + 验收口径 + 纠正记录。
规则层零模型调用（决策模型依赖铁律：模型 100% 不可用时功能必须成立），
LLM 增量抽取是批次 3 的事。

持久化：随计划本一起落盘（runner 在 ``notebook_state_payload`` 产物上
attach），恢复时随 ``restore_notebook_state`` 一起装回——单独存放会
出现"计划在、锚点没了"的裂缝。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- 纠正信号

# 规则层只判"这句话像不像在纠正/补充要求"，命中就追加一条 correction。
# 宁可多记（corrections 只是附加信息，验收岗会看到全量）也不漏记——
# 漏记的代价是拿着旧目标继续跑。
_CORRECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"不是这个"),
    re.compile(r"不对[，,。！？\s]"),
    re.compile(r"搞错"),
    re.compile(r"弄错"),
    re.compile(r"错了"),
    re.compile(r"重新(来|做|写|改)"),
    re.compile(r"我要的是"),
    re.compile(r"我是说"),
    re.compile(r"我的意思(是|是说)"),
    re.compile(r"其实是"),
    re.compile(r"应该是"),
    re.compile(r"改成"),
    re.compile(r"换成"),
    re.compile(r"不要(再|用|这个)"),
    re.compile(r"别(再|用|发)"),
    re.compile(r"说了?(很多|好)次"),
    re.compile(r"又(失败|不行|错)"),
    re.compile(r"还是不行"),
    re.compile(r"没(修好|解决)"),
)


def looks_like_correction(text: str) -> bool:
    """判断一条用户消息是否携带纠正/改道信号（纯规则，零模型调用）。"""
    if not text:
        return False
    stripped = text.strip()
    return any(p.search(stripped) for p in _CORRECTION_PATTERNS)


# ---------------------------------------------------------------- 锚点结构


@dataclass
class IntentAnchor:
    """一轮任务的结构化意图锚点，随会话跨轮存活。

    - ``goal``：任务目标，**永远从用户原话出发**（首见即建，含原话全文，
      不截断——截断是旧链路 ``goal[:40]`` 的病根之一）；
    - ``deliverables``：交付物列表（批次 3 由 LLM 抽取填充，规则层只保
      结构存在）；
    - ``acceptance``：验收口径（用户原话里的验收标准，同上）；
    - ``corrections``：中途纠正记录（append-only，永不替换原话）；
    - ``turn_count``：锚点刷新的轮数。
    """

    goal: str = ""
    deliverables: list[str] = field(default_factory=list)
    acceptance: str = ""
    corrections: list[str] = field(default_factory=list)
    turn_count: int = 0

    # ------------------------------------------------------------ 构造/刷新

    @classmethod
    def new(cls, first_text: str) -> "IntentAnchor":
        """首见即建：目标 = 用户第一条消息原文。"""
        goal = (first_text or "").strip()
        return cls(goal=goal, turn_count=1 if goal else 0)

    def refresh(self, text: str) -> None:
        """每轮用最新用户文本刷新锚点。

        规则层做两件事：计数 + 纠正检测。命中纠正信号就把**本轮原话**
        追加进 corrections（带轮次前缀），goal 不动——目标是底座，
        纠正是叠加层，验收岗看得到"用户后来又要了什么"。
        """
        text = (text or "").strip()
        if not text:
            return
        self.turn_count += 1
        if looks_like_correction(text):
            entry = "第%d轮：%s" % (self.turn_count, text)
            if entry not in self.corrections:
                self.corrections.append(entry)

    # ------------------------------------------------------------ 消费口径

    def as_goal_text(self) -> str:
        """给下游（``_hub_goal``/验收岗/顾问）的消费文本。

        拼接顺序：目标 → 验收口径 → 纠正记录。没有任何附加信息时
        就返回目标本身——与旧行为逐字兼容（保底路径）。
        """
        parts = [self.goal.strip()] if self.goal.strip() else []
        if self.acceptance.strip():
            parts.append("验收口径：%s" % self.acceptance.strip())
        if self.corrections:
            parts.append("用户中途纠正：\n" + "\n".join(self.corrections))
        return "\n".join(parts)

    # ------------------------------------------------------------ 序列化

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "deliverables": list(self.deliverables),
            "acceptance": self.acceptance,
            "corrections": list(self.corrections),
            "turn_count": self.turn_count,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "IntentAnchor | None":
        """从落盘 dict 恢复；形状不对返回 None（调用方走保底路径）。"""
        if not isinstance(data, dict):
            return None
        goal = data.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            return None

        def _str_list(key: str) -> list[str]:
            raw = data.get(key)
            if not isinstance(raw, list):
                return []
            return [x for x in raw if isinstance(x, str)]

        acceptance = data.get("acceptance")
        turn = data.get("turn_count")
        return cls(
            goal=goal,
            deliverables=_str_list("deliverables"),
            acceptance=acceptance if isinstance(acceptance, str) else "",
            corrections=_str_list("corrections"),
            turn_count=turn if isinstance(turn, int) and turn >= 0 else 0,
        )


# ---------------------------------------------------------------- 落盘接线


def attach_to_payload(payload: dict[str, Any], anchor: Any) -> dict[str, Any]:
    """把锚点挂到计划本落盘产物上（runner 三个落盘点统一走这里）。

    ``payload`` 为空 dict（计划本不可用）时也照常挂——锚点与计划本
    生死绑定是有意设计：没有计划本的会话不需要跨轮锚点，恢复侧
    拿不到就当没有，走保底。
    """
    if anchor is None or not payload:
        return payload
    try:
        payload["intent_anchor"] = anchor.to_dict()
    except Exception:  # pragma: no cover - 锚点序列化不该炸落盘主链
        logger.warning("intent anchor attach failed", exc_info=True)
    return payload


def anchor_from_payload(saved: Any) -> IntentAnchor | None:
    """从恢复侧读到的 session 状态里取锚点；没有/坏形状返回 None。"""
    if not isinstance(saved, dict):
        return None
    return IntentAnchor.from_dict(saved.get("intent_anchor"))