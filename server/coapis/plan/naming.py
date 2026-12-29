# -*- coding: utf-8 -*-
"""步骤命名清洗 —— 别让步骤名和工具名、技能名撞车。

2026-12-04 用户拍板：进度条里的步骤名要切内容，不能写成「创建计划」「编辑文件」
这种工具动作名，也不能只剩「汇总」「整理」这类有名无实的词。

这里只做兜底改名：不增删步骤、不动顺序、不动状态，名字本来取得好就原样放过。
"""
from __future__ import annotations

import re

# 撞工具名 / 技能名的词（中英都挡，比较时统一小写去标点）
TOOLISH_WORDS = {
    "create_plan",
    "finish_plan",
    "revise_current_plan",
    "update_subtask_state",
    "finish_subtask",
    "view_subtasks",
    "get_subtask_ids",
    "todo_tool",
    "write_file",
    "read_file",
    "edit_file",
    "execute_shell_command",
    "web_search",
    "browser_use",
    "创建计划",
    "制定计划",
    "补充计划",
    "调整计划",
    "完成任务",
    "交付",
    "更新步骤",
    "调整进度",
    "调整安排",
    "编辑文件",
    "读取文件",
    "写文件",
    "执行命令",
    "运行命令",
    "联网搜索",
    "浏览器操作",
    "查看步骤",
    "查询步骤",
    "记待办",
}

# 有名无实的泛词：单独出现或只挂个短尾巴都算
VAGUE_WORDS = {
    "汇总",
    "整理",
    "分析",
    "处理",
    "查看",
    "执行",
    "运行",
    "完成",
    "继续",
    "开始",
    "准备",
    "检查",
    "测试",
    "写代码",
    "改代码",
    "计划",
    "安排",
    "步骤",
    "任务",
    "文件",
    "其它",
    "其他",
    "总结",
    "调研",
    "研究",
    "开发",
    "实现",
    "优化",
    "修改",
    "调整",
    "准备中",
}

MAX_NAME_LEN = 24

_PUNCT_TAIL = "。.！!？?、,，;；:： \t"


def _norm(text: object) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _is_bad_name(name: object) -> bool:
    """这个名字要不要兜底改名。"""
    raw = _norm(name)
    core = raw.rstrip(_PUNCT_TAIL).lower()
    if not core or len(core) <= 1:
        return True
    if core in TOOLISH_WORDS or core in VAGUE_WORDS:
        return True
    # 泛词起头且几乎没补充信息：「汇总一下」「整理文件」
    for word in VAGUE_WORDS:
        if core == word or (core.startswith(word) and len(core) <= len(word) + 3):
            return True
    # 中文工具名直接混在长名里：「帮我编辑文件」
    for word in TOOLISH_WORDS:
        if not word.isascii() and word in raw:
            return True
    return False


def _better_name(step: object, index: int) -> str:
    """从这一步的产出/说明里提炼一个能看懂的名字。"""
    for field in ("expected_outcome", "description"):
        text = _norm(getattr(step, field, ""))
        if not text:
            continue
        head = re.split(r"[。；;\n]", text)[0].strip().rstrip(_PUNCT_TAIL)
        if not head:
            continue
        if len(head) > MAX_NAME_LEN:
            head = head[:MAX_NAME_LEN].rstrip() + "…"
        if not _is_bad_name(head):
            return head
    return f"第 {index} 步"


_GOAL_PREFIX_NOISE = (
    "帮我", "帮忙", "麻烦", "请问", "请", "能不能", "我想", "我要",
    "给我", "你帮",
)


def derive_goal_phrase(goal: object, max_len: int = MAX_NAME_LEN) -> str:
    """从用户问题里提取核心短语（去寒暄、去首尾标点、截断到 max_len）。

    2026-12-10 用户要求：进度卡任务名称要"按照用户的问题"拟定。决策模型
    不可用时的保底路径用它给步骤挂"用户看得懂、和问题相关"的文案。纯规则、
    不走 LLM。提取不出（太短/纯噪声）时返回 ""，调用方自行退回通用文案。
    """
    text = _norm(goal)
    if not text:
        return ""
    text = text.strip(_PUNCT_TAIL)
    # 最多剥两层前缀噪声，避免误伤正文（如"请查询天气"剥掉"请"）。
    for _ in range(2):
        hit = False
        for noise in _GOAL_PREFIX_NOISE:
            if text.startswith(noise) and len(text) > len(noise) + 2:
                text = text[len(noise):].strip()
                hit = True
                break
        if not hit:
            break
        text = text.strip(_PUNCT_TAIL)
    if len(text) < 3:
        return ""
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip(_PUNCT_TAIL) + "…"
    return text


def clean_subtask_names(subtasks):
    """返回清洗过名字的步骤列表；数量、顺序、状态都不变。"""
    cleaned = []
    for index, step in enumerate(subtasks or [], start=1):
        if not _is_bad_name(getattr(step, "name", "")):
            cleaned.append(step)
            continue
        fixed = _better_name(step, index)
        try:  # pydantic v2
            step = step.model_copy(update={"name": fixed})
        except Exception:  # noqa: BLE001 - 非模型对象退回直接改
            try:
                step.name = fixed
            except Exception:  # noqa: BLE001
                pass
        cleaned.append(step)
    return cleaned


__all__ = ["clean_subtask_names", "TOOLISH_WORDS", "VAGUE_WORDS",
           "derive_goal_phrase"]
