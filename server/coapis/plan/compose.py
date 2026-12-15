# -*- coding: utf-8 -*-
"""前置规划器：先出任务清单，再动手（v21 批次 C · 决策 D1）。

**为什么要有这个模块**（2026-11-28 小蜜蜂实锤）：

计划卡长期是「事后回放」—— 由本轮已发生的工具调用反推出一份任务清单。
于是出现了两个后果：

1. **卡片永远跟在答案后面**，用户在收到答案前看不到任何计划，「先规划再执行」
   在链路上不成立；
2. **清单内容必然等于动作流水**。模型干了什么就写什么，没干的自然不在表上。
   用户问「今天有哪些热点」，看到的就不是计划，而是「检索了什么」。

所以这里改成**前置**：判档为复杂任务后、进入推理循环**之前**，先让模型只回答
「这个问题要分几步做完」，把答案写进计划本 —— 卡片当场出现，模型随后只做一件事：
每完成一项去把小方块勾上。

**与判定中枢的分工**：模型解析、超时、熔断、轮内预算、台账、计量全部复用
判断网关的既有通路 —— 一处开关能关掉它，台账里能查到它判过几次。
但「写计划」是生成任务，不是裁决：决策模型槽位没配、provider 缺失、熔断或
超时时，调用方可以把**当前会话正在用的主模型**传进来兜底（``chat_model``），
计划照出。2026-11-28 小蜜蜂拍板 D1 —— 槽位一空就把计划卡退化成「事后回放
工具调用」，用户看到的步骤名其实是执行命令，这条不能留。

**降级即现状**：网关关闭、岗位停用、解析失败、模型判定「这题不用规划」，
一律返回空列表，调用方回退到原来的骨架提示注入。任何情况下都不会比改动前差。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import traceback
from typing import Any, Callable, Mapping

logger = logging.getLogger("coapis.plan.compose")

__all__ = [
    "PLAN_COMPOSE_PURPOSE",
    "MAX_STEPS",
    "MIN_STEPS",
    "build_compose_prompt",
    "parse_steps",
    "describe_steps",
    "steps_to_plan_inputs",
    "plan_expected_outcome",
    "compose_plan_steps",
]

#: 判断网关岗位标识（须与 ``decision/config.py`` 的 ``POSTS`` 一致）
PLAN_COMPOSE_PURPOSE = "plan_compose"

#: 阶段数硬上下限。少于下限说明模型没真拆解，多于上限会把卡片撑成流水账。
#: 2026-12-15 小蜜蜂拍板：计划要「3-5 条交付粗线条」，不是动作流水账。
MIN_STEPS = 3
MAX_STEPS = 5

#: 目标文本上限：够写清一件事，不至于变成小作文。
MAX_GOAL_CHARS = 2000
MAX_ITEM_CHARS = 80
#: 计划名 = 用户问题的截断版，够认出来是哪件事就行。
MAX_PLAN_NAME_CHARS = 60

#: 阶段名里出现这些词 = 模型在列动作流水而不是拆任务。提示里禁止了，这里也得
#: 真判无效 —— 否则那句「会被判无效」就是空头承诺（2026-11-28 自查发现）。
_TOOL_NAME_RE = re.compile(
    r"web_search|browser_use|execute_shell|read_file|write_file|edit_file|"
    r"grep_search|glob_search|view_image|view_video|send_file|recall_history|"
    r"memory_search|spawn_subagent|materialize_skill|get_current_time|"
    r"call\s*with\s*agent|chat_with_agent|submit_to_agent|check_agent_task|"
    r"^\s*(调用|使用|执行)\s*[`\[\(\"'「『【]?\s*\w+_(?:search|file|command|tool|agent|task)",
    re.I,
)


# ---------------------------------------------------------------- 提示词

_SYSTEM = """你只做一件事：把一个任务拆成几块大方面（每块是一个交付物），输出 JSON。不回答问题本身。"""

_USER_TEMPLATE = """用户的问题：
\"\"\"{goal}\"\"\"

请回答：要把这件事**做完交付**，可以分成哪几块「大方面」？

每一块是一个**交付物**（做出来给人看的东西），不是动作流水。能合并的碎动作
就并成一块，宁可少写、写粗，不要把执行步骤逐条列出来。

输出严格 JSON，不要代码块标记，不要额外文字：
{{"steps": [
  {{"name": "交付物名（不超过 20 字）", "outcome": "一句话：做完长什么样"}},
  ...
]}}

硬性要求：
1. {min_steps}-{max_steps} 块，按交付顺序排列；
2. 每块都是「交付物」，不是「动作」。name 里**禁止**出现 web_search、
   execute_shell_command、read_file 这类工具名，也不要「先…再…然后…」式流水；
3. outcome 一句话点出「做完长什么样」即可，不用写成可量化的验收指标；
4. 碎动作往大里归：搜资料+读网页+摘要点 = 一块「资料与要点」，别拆成三步；
5. 只拆这一个任务，不要凑数，不要复述用户的问题。

反例（动作流水，会被判无效）：
  {{"name": "调用 web_search 搜索", "outcome": "获得搜索结果"}}
  {{"name": "执行命令", "outcome": "命令返回结果"}}
  {{"name": "先搜资料再读网页然后摘要点", "outcome": "逐步完成检索与阅读"}}
正例（交付粗线条）：
  {{"name": "当日热点清单", "outcome": "一份带出处的当天热点列表"}}
  {{"name": "分类梳理", "outcome": "热点按类别归好、去掉重复"}}
  {{"name": "结论汇总", "outcome": "给出可读的热点总结"}}"""


def build_compose_prompt(goal: str) -> str:
    """把用户问题拼成提示词。"""
    text = (goal or "").strip()[:MAX_GOAL_CHARS]
    return _USER_TEMPLATE.format(
        goal=text, min_steps=MIN_STEPS, max_steps=MAX_STEPS,
    )


# ---------------------------------------------------------------- 解析

_STEP_KEYS = ("name", "title")
_OUTCOME_KEYS = ("outcome", "expected_outcome", "expected", "result")


def _clean(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _pick(item: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = item.get(key)
        if value:
            return _clean(value)[:MAX_ITEM_CHARS]
    return ""


def parse_steps(raw: str) -> list[dict[str, str]]:
    """模型原文 → ``[{name, description, expected_outcome}, ...]``。

    只认 JSON 里的 ``steps`` 数组；不成 JSON 抛 ``ValueError``，交网关记
    ``parse_fail`` 并降级。空数组是合法回答（= 这题不用规划），不报错。
    """
    text = (raw or "").strip()
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ValueError(f"前置规划输出不是 JSON: {raw[:80]!r}")
    try:
        payload = json.loads(match.group(0))
    except Exception as exc:  # noqa: BLE001 - 交给网关记 parse_fail
        raise ValueError(f"前置规划输出解析失败: {raw[:80]!r}") from exc

    steps = payload.get("steps") if isinstance(payload, Mapping) else None
    if not isinstance(steps, list):
        raise ValueError(f"前置规划输出缺 steps 数组: {raw[:80]!r}")

    parsed: list[dict[str, str]] = []
    for item in steps:
        if isinstance(item, Mapping):
            name = _pick(item, _STEP_KEYS)
            outcome = _pick(item, _OUTCOME_KEYS)
        else:
            name = _clean(item)[:MAX_ITEM_CHARS]
            outcome = ""
        if not name:
            continue
        if _TOOL_NAME_RE.search(name):
            # 列的是动作流水，不是任务 —— 整份作废，回退骨架提示。
            logger.info("[PlanCompose] 阶段名是工具动作（%r），放弃本次规划", name)
            return []
        parsed.append({
            "name": name,
            "description": outcome or name,
            "expected_outcome": outcome or name,
        })

    # 阶段数不在区间内 = 模型没真拆解（或拆得太碎），按不规划处理。
    if 0 < len(parsed) < MIN_STEPS or len(parsed) > MAX_STEPS:
        logger.info("[PlanCompose] 阶段数 %d 不在 %d-%d，放弃本次规划",
                    len(parsed), MIN_STEPS, MAX_STEPS)
        return []
    return parsed


def describe_steps(steps: list[dict[str, str]]) -> str:
    """台账摘要（≤120 字）。"""
    if not steps:
        return "不前置规划"
    names = "、".join(s["name"] for s in steps[:3])
    return f"前置规划 {len(steps)} 步：{names}"[:120]


def steps_to_plan_inputs(
    steps: list[dict[str, str]],
    goal: str = "",
) -> tuple[str, list[dict[str, str]]]:
    """规划结果 → ``create_plan`` 入参：(plan_name, subtask_dicts)。

    计划名用**用户的问题**（截断），不用第一步的名字 —— 第一步只是过程中的
    一环，拿它当标题会让卡片看起来像流水账的第一行。
    """
    if not steps:
        return "", []
    name = _clean(goal) or steps[0]["name"]
    return name[:MAX_PLAN_NAME_CHARS], [dict(s) for s in steps]


def plan_expected_outcome(steps: list[dict[str, str]]) -> str:
    """整份计划的验收口径 = 最后一步的可验证结果。"""
    if not steps:
        return ""
    return steps[-1]["expected_outcome"]


# ---------------------------------------------------------------- 调用

# 主模型兜底直调的硬超时。这一步在主链上、答案开始之前，宁可没计划也不能
# 把回答拖死。网关那条路有自己的岗位超时，这里管的是直调。
CHAT_FALLBACK_TIMEOUT_SECONDS = 15.0

# 回填路径（_maybe_backfill_plan）的总预算：决策模型 + 主模型兜底都慢时
# 整体不超过这个秒数，超时即放弃 LLM 命名、退回模板。回填发生在用户等答案的
# 回合内，不能把回合拖长。
BACKFILL_COMPOSE_TIMEOUT_SECONDS = 20.0


def _text_from_response(res: Any) -> str:
    """把模型返回（ChatResponse / str / 内容块列表）拍平成纯文本。"""
    content = getattr(res, "content", res)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, dict):
                if blk.get("type") == "text":
                    parts.append(str(blk.get("text") or ""))
            else:
                txt = getattr(blk, "text", None)
                if txt:
                    parts.append(str(txt))
        return "".join(parts)
    return str(content or "")


async def _call_chat_model(
    model: Any,
    system: str,
    user: str,
    timeout: float = CHAT_FALLBACK_TIMEOUT_SECONDS,
) -> str:
    """直调调用方给的主模型，返回纯文本；任何异常都吞成空串。

    主模型的 token 计量在模型包装链里自动完成，这里不再自己记一次，
    否则用量翻倍。流式返回取最后一个块＝全量，和网关同一个读法。
    """
    if model is None:
        return ""
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    try:
        res = await asyncio.wait_for(model(messages), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning("[PlanCompose] 主模型兜底直调超时（%.0fs）", timeout)
        return ""
    except Exception:
        logger.warning("[PlanCompose] 主模型兜底直调失败:\n%s", traceback.format_exc())
        return ""
    if hasattr(res, "__aiter__"):
        last = None
        try:
            async for chunk in res:
                last = chunk
        except Exception:
            logger.warning("[PlanCompose] 主模型兜底流式读取失败:\n%s", traceback.format_exc())
            return ""
        res = last
    return _text_from_response(res)


async def compose_with_chat_model(chat_model: Any, goal: str) -> list[dict[str, str]]:
    """主模型兜底：同一份提示词直调会话主模型，走同一个 ``parse_steps`` 收口。

    复用 ``parse_steps`` 是有意的——阶段白名单、条数上限、去重、过短剔除
    全都同一把尺子，兜底产出的形状和网关产出的必须一模一样，否则计划卡
    会因来源不同而表现不同。
    """
    text = await _call_chat_model(chat_model, _SYSTEM, build_compose_prompt(goal))
    if not text.strip():
        return []
    try:
        steps = parse_steps(text)
    except Exception:  # noqa: BLE001 - 兜底失败就退回现状，绝不外抛
        logger.warning("[PlanCompose] 主模型输出解析失败，退回骨架提示", exc_info=True)
        return []
    if steps:
        logger.info("[PlanCompose] 决策模型不可用，主模型兜底产出 %d 步", len(steps))
    return steps


async def compose_plan_steps(
    goal: str,
    scope: dict | None = None,
    chat_model: Any = None,
) -> list[dict[str, str]]:
    """生成前置计划阶段。返回空列表 = 不建计划（调用方走原路径）。

    ``chat_model``：当前会话正在用的主模型。只在**决策模型槽位没配 /
    provider 缺失**（``hit_layer == no_model``）时才拿它兜底——那是
    「配了功能、没配增强项」的常态，不该让前置规划整个哑掉。岗位被显式
    停用（disabled）时不兜底：那是用户主动关的开关，得尊重。

    ``scope`` 是 ``{user_id, agent_id, chat_id, turn}``，交网关记台账。
    """
    if not (goal or "").strip():
        return []
    try:
        from coapis.decision import get_judge_gateway
    except Exception:  # noqa: BLE001 - 判定中枢未装配，维持现状
        logger.debug("[PlanCompose] 判断网关不可用，跳过前置规划")
        return []

    try:
        reply = await get_judge_gateway().judge(
            purpose=PLAN_COMPOSE_PURPOSE,
            system=_SYSTEM,
            user=build_compose_prompt(goal),
            parse=parse_steps,
            describe=describe_steps,
            scope=scope,
        )
    except Exception:  # noqa: BLE001 - 任何异常都退回现状，绝不影响回答
        logger.warning("[PlanCompose] 前置规划异常，退回骨架提示", exc_info=True)
        return []

    steps = list(getattr(reply, "value", None) or [])

    # 决策模型槽位没配 / provider 缺失 → 改用**当前会话的主模型**写这份计划。
    # 判官槽位是可选增强项，而「复杂任务先出计划」是功能本身；增强项一缺席
    # 就让计划卡退化成事后回放工具调用，用户看到的"步骤名"其实是执行命令
    # （2026-11-28 实测，小蜜蜂拍板 D1）。
    # 只在 no_model 这一类兜底：岗位被显式停用是用户主动关的开关，得尊重；
    # 模型真判过并给了空（判定"这题不用规划"）也不该被推翻再问一次。
    if not steps and chat_model is not None:
        from coapis.decision.gateway import LAYER_NO_MODEL

        if getattr(reply, "hit_layer", "") == LAYER_NO_MODEL:
            steps = await compose_with_chat_model(chat_model, goal)

    if steps:
        logger.info("[PlanCompose] 前置计划就绪 %d 步：%s",
                    len(steps), "、".join(s["name"] for s in steps[:6]))
    return steps
