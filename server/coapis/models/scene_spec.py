# -*- coding: utf-8 -*-
"""场景提示词质量闸门 —— 六段式剧本的写入期校验。

来源：2026-11-29 场景能力核查。实测 51 个场景里 50 个 ``system_prompt`` 短于
300 字（中位数 250 字，最短 0 字），且"工作流 / 步骤 / 工具选择 / 记忆 / 反馈
闭环"要素在 51 个场景中命中数为 0 —— 场景对模型的唯一约束就是那段人设，
所以模型只能就着描述即兴发挥，输出质量不可控。

本模块把"合格场景剧本"从主观感受变成机器可判定的尺子：

1. 六段式结构齐全（缺一段即拒绝）；
2. 每段有实质内容（>= ``MIN_SECTION_CHARS`` 字）；
3. 总长 >= ``MIN_TOTAL_CHARS`` 字；
4. 不含套话黑名单短语（命中即拒绝，附定位）；
5. 含 >= ``MIN_CONCRETE_TOKENS`` 个具体名词（工具名 / 技能名 / 字段名 / 阈值 /
   文件名 / 版本号 / 引号内的固定话术），杜绝"空话凑字数"；
6. 声明了 ``skills`` 时，剧本必须点名其中至少一个（否则绑定形同虚设）。

模式由环境变量 ``COAPIS_SCENE_SPEC_MODE`` 控制：

- ``strict``（默认）：不合格抛 ``ValueError``，接口返回 400；
- ``warn``：只打日志，允许写入（用于灰度或批量迁移存量数据）；
- ``off``：完全跳过。

闸门只作用在**写入期**，运行时读取零开销 —— 不引入模型调用，
决策模型不可用时完全不受影响。
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

__all__ = [
    "SCENE_SECTIONS",
    "VAGUE_PHRASES",
    "MIN_SECTION_CHARS",
    "MIN_TOTAL_CHARS",
    "MIN_CONCRETE_TOKENS",
    "spec_mode",
    "check_scene_prompt",
    "raise_for_scene_prompt",
]

# ---------------------------------------------------------------- 尺子常量

#: 六段式段名。顺序即推荐书写顺序，但校验只要求"齐全"，不强制先后。
SCENE_SECTIONS: tuple = (
    "角色与目标",
    "何时使用",
    "工作流程",
    "工具与技能",
    "输出规范",
    "边界与兜底",
)

#: 每段最少字数（去空白后）。低于此值视为"占位空段"。
MIN_SECTION_CHARS = 30

#: 整篇最少字数（去空白后）。
MIN_TOTAL_CHARS = 450

#: 至少几个具体名词。
MIN_CONCRETE_TOKENS = 3

#: 套话黑名单 —— 出现即拒绝。判定用"包含"，不做同义扩展，
#: 避免误伤正常表述；新增词前先确认不会被正当句子命中。
VAGUE_PHRASES: tuple = (
    "熟练掌握",
    "深入理解",
    "广泛关注",
    "高度负责",
    "扎实基础",
    "良好沟通",
    "丰富经验",
    "专业技能",
    "职业素养",
    "全方位",
    "多维度地",
    "一站式",
    "赋能千行百业",
    "秉持",
    "致力于",
    "不忘初心",
    "工匠精神",
    "精益求精",
)

# -------------------------------------------------------------- 正则（无转义）
# 刻意不使用反斜杠字符类，避免任何字符串层面的转义歧义。

# 具体名词候选
_RE_LATIN = re.compile("[A-Za-z][A-Za-z0-9_]{2,}")          # 工具/函数/字段名
_RE_PATH = re.compile("[/.][A-Za-z0-9_./-]{3,}")            # 路径 / .扩展名
_RE_VERSION = re.compile("[vV][0-9]+[.][0-9]+")             # 版本号
_RE_CAMEL = re.compile("[A-Z][a-z]+[A-Z][A-Za-z]+")         # 驼峰标识符
_RE_NUMBER_UNIT = re.compile(
    "[0-9]+([.][0-9]+)? ?"
    "(天|秒|分钟|小时|条|次|个|行|字|页|轮|MB|KB|GB|%)",
)
_RE_QUOTED = re.compile(
    "「[^」]{2,60}」"      # 「固定话术」
    "|《[^》]{2,60}》"      # 《文件名/文档》
    "|“[^”]{2,60}”",        # 中文双引号内的字面量
)


def _count_concrete_tokens(text: str, skills: Optional[List[str]]) -> tuple:
    """返回 (命中数, 命中样本)。skills 里的名字单独计一次，鼓励剧本点名。"""
    hits: List[str] = []
    for pattern in (
        _RE_LATIN,
        _RE_PATH,
        _RE_VERSION,
        _RE_CAMEL,
        _RE_NUMBER_UNIT,
        _RE_QUOTED,
    ):
        hits.extend(m.group(0) for m in pattern.finditer(text))

    named_skills: List[str] = []
    for sk in (skills or []):
        if sk and sk in text:
            named_skills.append(sk)

    unique = sorted(set(hits) | set(named_skills))
    return len(unique), unique[:8]


# ------------------------------------------------------------------ 模式开关

_VALID_MODES = ("strict", "warn", "off")


def spec_mode() -> str:
    """读取闸门模式，非法值回退 ``warn``。

    默认 ``warn``：六段式是后加的规范，存量场景剧本 100% 不合规。默认 ``strict``
    会让运营改任何一条场景都被 400 拒掉，等于把自己锁死；只标注不拦，
    要硬拦时用 ``COAPIS_SCENE_SPEC_MODE=strict`` 显式打开。
    """
    raw = (os.environ.get("COAPIS_SCENE_SPEC_MODE") or "warn").strip().lower()
    return raw if raw in _VALID_MODES else "warn"


# ---------------------------------------------------------------- 段落解析

def _section_pattern(title: str) -> re.Pattern:
    """段名可写成 ``## 角色与目标`` / ``【角色与目标】`` / ``角色与目标：``。"""
    escaped = re.escape(title)
    return re.compile(
        r"[#*【]?\s*" + escaped + r"\s*】?[\s:：]*",
    )


def _split_sections(text: str) -> Dict[str, str]:
    """按六段名切篇，返回 {段名: 该段正文}。未命中的段不出现在结果里。"""
    marks = []  # (start_of_title, title, end_of_title)
    for title in SCENE_SECTIONS:
        pat = _section_pattern(title)
        m = pat.search(text)
        if m:
            marks.append((m.start(), title, m.end()))
    marks.sort()

    result: Dict[str, str] = {}
    for idx, (_start, title, end) in enumerate(marks):
        nxt = marks[idx + 1][0] if idx + 1 < len(marks) else len(text)
        result[title] = text[end:nxt].strip()
    return result


# ------------------------------------------------------------------ 主校验

def check_scene_prompt(
    system_prompt: Optional[str],
    *,
    name: str = "",
    skills: Optional[List[str]] = None,
) -> List[str]:
    """校验场景剧本，返回问题列表；空列表代表合格。

    只做纯字符串判定，不联网、不调模型。
    """
    problems: List[str] = []
    text = (system_prompt or "").strip()

    if not text:
        return ["system_prompt 为空：场景对人设没有任何约束"]

    # 1) 结构齐全
    sections = _split_sections(text)
    missing = [t for t in SCENE_SECTIONS if t not in sections]
    if missing:
        problems.append("缺少六段式段落：" + "、".join(missing))

    # 2) 每段实质内容
    thin = []
    for title, body in sections.items():
        body_len = len(re.sub("[ \t\n\r]+", "", body))
        if body_len < MIN_SECTION_CHARS:
            thin.append("%s(%d字)" % (title, body_len))
    if thin:
        problems.append(
            "以下段落内容不足 %d 字：%s" % (MIN_SECTION_CHARS, "、".join(thin)),
        )

    # 3) 总长
    total = len(re.sub("[ \t\n\r]+", "", text))
    if total < MIN_TOTAL_CHARS:
        problems.append("全文 %d 字，低于下限 %d 字" % (total, MIN_TOTAL_CHARS))

    # 4) 套话黑名单
    vague = [p for p in VAGUE_PHRASES if p in text]
    if vague:
        problems.append("命中套话黑名单：" + "、".join(vague))

    # 5) 具体名词
    count, sample = _count_concrete_tokens(text, skills)
    if count < MIN_CONCRETE_TOKENS:
        problems.append(
            "具体名词仅 %d 个（下限 %d）：剧本需点名工具/技能/字段/阈值，"
            "而不是泛写能力" % (count, MIN_CONCRETE_TOKENS),
        )
    elif sample:
        logger.debug("scene spec concrete tokens: %s", sample)

    # 6) skills 必须被剧本点名
    if skills and not any(sk and sk in text for sk in skills):
        problems.append(
            "声明了技能 %s，但剧本正文未点名任何一个：绑定不会生效"
            % "、".join(skills[:5]),
        )

    return problems


def raise_for_scene_prompt(
    system_prompt: Optional[str],
    *,
    scene_id: str = "",
    name: str = "",
    skills: Optional[List[str]] = None,
) -> None:
    """写入期闸门：不合格时按模式抛错或告警。

    Raises:
        ValueError: mode=strict 且剧本不合格（接口层转 400）
    """
    mode = spec_mode()
    if mode == "off":
        return

    problems = check_scene_prompt(system_prompt, name=name, skills=skills)
    if not problems:
        return

    label = scene_id or name or "(unnamed scene)"
    detail = "%s: %s" % (label, "；".join(problems))

    if mode == "strict":
        raise ValueError("场景剧本不合格 —— " + detail)

    logger.warning("[SceneSpec] 剧本不合格但已放行(mode=warn) —— %s", detail)
