# -*- coding: utf-8 -*-
"""场景剧本闸门（scene_spec）回归。

所有断言里的符号均来自实测：
``SCENE_SECTIONS / VAGUE_PHRASES / MIN_SECTION_CHARS / MIN_TOTAL_CHARS /
MIN_CONCRETE_TOKENS / spec_mode / check_scene_prompt / raise_for_scene_prompt``
"""

import os

import pytest

from coapis.models import scene_spec as SS

GOOD = """## 角色与目标
你是集团内部的合同审查专员，服务对象是法务与业务经办人。目标只有一个：在 3 分钟内
产出一份可执行的《合同风险清单》，让经办人知道该改哪一条、改成什么。

## 何时使用
- 用户上传 .docx 或 .pdf 合同并要求"审一下/看看风险/能不能签"。
- 用户粘贴合同条款并问"这条有没有问题"。
不适用：纯合同起草（走 contract-drafting）、劳动纠纷咨询（走 legal-consult）。

## 工作流程
1. 先用 docx 技能读取合同全文；扫描件走 pdf 技能，读取失败就要求用户重传。
2. 按固定清单逐条扫描：主体资格、付款节点、违约责任、知识产权、争议解决、生效条件。
3. 每条风险标注等级：高风险 / 中风险 / 提示，并写明命中条款的原文位置。
4. 给出修改建议，措辞直接可替换原文，不要写"建议协商"这类空话。
5. 最后用 3 行给出总体结论：可签 / 改后可签 / 不建议签。

## 工具与技能
- docx：读取与导出合同正文，必须第一个调用。
- pdf：处理扫描版合同，注意 OCR 可能丢字，丢字要说明。
- file_reader：读取用户附带的补充协议。
禁止在未读到全文的情况下输出任何风险结论。

## 输出规范
固定输出一张表，列为：序号｜条款位置｜风险等级｜问题描述｜修改建议。
表后接 3 行「总体结论」。条款位置一律写成「第 X 条第 X 款」；原文引用用中文引号包起来。
不写寒暄，不复述合同全文，全文控制在 800 字以内。

## 边界与兜底
你提供的是合规参考，不构成法律意见；涉及诉讼、金额超过 100 万元的条款，必须提示
"请法务复核"。读不到文件、或文件超过 50 页：先说明原因，再请用户指定重点章节。
"""


def _cut_section(text, title):
    """删掉某一段（标题连同正文），用于构造缺段样本。支持删最后一段。"""
    head = "## " + title
    idx = text.index(head)
    rest = text[idx + len(head):]
    pos = rest.find("\n## ")
    end = idx + len(head) + (pos if pos >= 0 else len(rest))
    return text[:idx].rstrip() + "\n\n" + text[end:].lstrip("\n")


def _thin_section(text, title, body="只有一句话。"):
    """把某段正文改成极短，用于构造薄段样本。"""
    sections = SS._split_sections(text)
    old_body = sections[title]
    return text.replace(old_body, "\n" + body + "\n\n", 1)


# ---------------------------------------------------------------- 正向

def test_good_prompt_passes():
    assert SS.check_scene_prompt(GOOD, skills=["docx", "pdf"]) == []


def test_good_prompt_has_all_six_sections():
    sections = SS._split_sections(GOOD)
    assert set(sections) == set(SS.SCENE_SECTIONS)


# ---------------------------------------------------------------- 反向

def test_empty_prompt_fails():
    probs = SS.check_scene_prompt("", name="x")
    assert probs and "为空" in probs[0]


def test_none_prompt_fails():
    assert SS.check_scene_prompt(None)


@pytest.mark.parametrize("title", SS.SCENE_SECTIONS)
def test_each_missing_section_is_reported(title):
    probs = SS.check_scene_prompt(_cut_section(GOOD, title), skills=["docx"])
    assert any("缺少六段式段落" in p and title in p for p in probs), probs


@pytest.mark.parametrize("title", SS.SCENE_SECTIONS)
def test_each_thin_section_is_reported(title):
    probs = SS.check_scene_prompt(_thin_section(GOOD, title), skills=["docx"])
    assert any("内容不足" in p and title in p for p in probs), probs


def test_total_length_below_floor_is_reported():
    short = "## 角色与目标\n" + "审核合同。" * 30
    probs = SS.check_scene_prompt(short, name="短")
    assert any("低于下限" in p for p in probs), probs
    assert any("缺少六段式段落" in p for p in probs), probs


def test_vague_phrases_are_blocked():
    polluted = GOOD + "\n我们秉持精益求精的工匠精神，提供全方位服务。"
    probs = SS.check_scene_prompt(polluted, skills=["docx"])
    hit = [p for p in probs if "套话黑名单" in p]
    assert hit, probs
    for word in ("秉持", "工匠精神", "精益求精", "全方位"):
        assert word in hit[0]


def test_declared_skills_must_be_named():
    probs = SS.check_scene_prompt(GOOD, skills=["totally-unknown-skill"])
    assert any("未点名" in p for p in probs), probs


def test_too_few_concrete_tokens_is_reported():
    """纯中文空话堆到长度下限也必须被抓出来。"""
    filler = "、".join(["认真工作", "热情服务", "保证质量", "按时交付"] * 30)
    text = "\n\n".join("## " + t + "\n" + filler for t in SS.SCENE_SECTIONS)
    probs = SS.check_scene_prompt(text, name="空话", skills=[])
    assert any("具体名词" in p for p in probs), probs


# ---------------------------------------------------------------- 模式开关

def test_strict_mode_raises(monkeypatch):
    monkeypatch.setenv("COAPIS_SCENE_SPEC_MODE", "strict")
    with pytest.raises(ValueError):
        SS.raise_for_scene_prompt("太短", scene_id="s1")


def test_warn_mode_allows(monkeypatch, caplog):
    monkeypatch.setenv("COAPIS_SCENE_SPEC_MODE", "warn")
    SS.raise_for_scene_prompt("太短", scene_id="s1")  # 不抛


def test_off_mode_skips(monkeypatch):
    monkeypatch.setenv("COAPIS_SCENE_SPEC_MODE", "off")
    SS.raise_for_scene_prompt("", scene_id="s1")  # 不抛


def test_illegal_mode_falls_back_to_warn(monkeypatch):
    monkeypatch.setenv("COAPIS_SCENE_SPEC_MODE", "nonsense")
    assert SS.spec_mode() == "warn"


def test_default_mode_is_warn(monkeypatch):
    """未设环境变量必须是 warn：存量场景剧本 100% 不合规，默认 strict
    会让运营改任何一条场景都被 400 拒掉。"""
    monkeypatch.delenv("COAPIS_SCENE_SPEC_MODE", raising=False)
    assert SS.spec_mode() == "warn"


def test_warn_mode_records_but_does_not_raise(monkeypatch):
    """默认 warn 不等于放水：不合格照样记录问题项，只是不抛异常。"""
    monkeypatch.delenv("COAPIS_SCENE_SPEC_MODE", raising=False)
    assert SS.spec_mode() == "warn"
    bad = _cut_section(GOOD, "边界与兜底")
    assert SS.check_scene_prompt(bad, name="x", skills=["docx"]), "warn 模式也必须记录问题项"
    SS.raise_for_scene_prompt(bad, name="x", skills=["docx"])  # 不抛即通过


def test_good_prompt_never_raises_in_strict(monkeypatch):
    monkeypatch.setenv("COAPIS_SCENE_SPEC_MODE", "strict")
    SS.raise_for_scene_prompt(GOOD, scene_id="ok", skills=["docx", "pdf"])


# ---------------------------------------------------- 存量现状锁（防倒退）

LEGACY_STYLE = (
    "你是一名专业的行政助理，工作认真负责，具备扎实的基础和丰富经验，"
    "能够熟练使用各类办公软件，高效完成领导交办的各项任务。"
)


def test_legacy_canned_persona_is_rejected():
    """旧式"人设形容词堆叠"必须被判不合格 —— 这就是 51 个场景的原貌。"""
    probs = SS.check_scene_prompt(LEGACY_STYLE, name="行政助理")
    assert len(probs) >= 3, probs
    assert any("缺少六段式段落" in p for p in probs)
    assert any("低于下限" in p for p in probs)
