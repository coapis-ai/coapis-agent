# -*- coding: utf-8 -*-
"""步骤命名清洗（2026-12-04 用户拍板）。

锁四件事：
1. 拿工具名当步骤名（「创建计划」「编辑文件」）必须被改掉——进度条里
   不能出现和工具、技能撞名的条目；
2. 「汇总」「整理」这种有名无实的词也要改，改名材料优先取这一步的产出；
3. 名字本来就具体的一律原样放过，不许自作聪明改写；
4. 数量、顺序恒定，兜底名也必须带序号（第 N 步）。
"""
from types import SimpleNamespace

from coapis.plan.naming import clean_subtask_names, derive_goal_phrase


def _step(name, outcome="", description=""):
    return SimpleNamespace(
        name=name,
        description=description,
        expected_outcome=outcome,
    )


def test_拿工具名当步骤名会被改掉():
    steps = [
        _step("创建计划", outcome="拿到本周热点清单"),
        _step("编辑文件", description="把结果写进 report.md"),
    ]
    out = clean_subtask_names(steps)
    assert out[0].name == "拿到本周热点清单"
    assert out[1].name == "把结果写进 report.md"
    assert "创建计划" not in [s.name for s in out]
    assert "编辑文件" not in [s.name for s in out]


def test_有名无实的泛词会被改掉():
    steps = [_step("汇总", outcome="汇总成一段人话结论")]
    out = clean_subtask_names(steps)
    assert out[0].name == "汇总成一段人话结论"


def test_名字具体的原样放过():
    keep = ["拉取上周订单数据", "比对三家竞品定价", "汇总结果并回答"]
    steps = [_step(n, outcome="无所谓") for n in keep]
    out = clean_subtask_names(steps)
    assert [s.name for s in out] == keep


def test_数量和顺序不变兜底名带序号():
    steps = [
        _step("整理"),          # 无产出无说明 → 第 1 步
        _step("正常的一步", outcome="产出 A"),
        _step("分析"),          # 无产出无说明 → 第 3 步
    ]
    out = clean_subtask_names(steps)
    assert len(out) == 3
    assert out[0].name == "第 1 步"
    assert out[1].name == "正常的一步"
    assert out[2].name == "第 3 步"


def test_兜底名过长会截断且不加怪符号():
    long_outcome = "这是一个特别长的产出描述" * 4
    out = clean_subtask_names([_step("处理", outcome=long_outcome)])
    assert len(out[0].name) <= 25
    assert out[0].name.endswith("…")
def test_derive_goal_phrase_提取问题核心():
    assert derive_goal_phrase("这张图里是什么", max_len=12) == "这张图里是什么"
    assert derive_goal_phrase("帮我看下这张图片", max_len=12) == "看下这张图片"
    assert derive_goal_phrase("请查询北京明天的天气", max_len=12) == "查询北京明天的天气"
    assert derive_goal_phrase("", max_len=12) == ""
    assert derive_goal_phrase(None, max_len=12) == ""
    assert derive_goal_phrase("帮我", max_len=12) == ""  # 纯寒暄无实义


def test_derive_goal_phrase_超长截断带省略号():
    out = derive_goal_phrase("分析这段代码的bug并给出修复建议越详细越好", max_len=12)
    assert len(out) <= 12
    assert out.endswith("…")
