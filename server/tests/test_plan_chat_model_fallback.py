# -*- coding: utf-8 -*-
"""D1：决策模型槽位没配时，前置规划改用当前会话的主模型。

2026-11-28 实测：判官槽位为空（``hit_layer=no_model``）时 ``compose_plan_steps``
直接返回空列表，计划卡退化成「事后回放工具调用」，用户看到的步骤名其实是
执行命令。判官是可选增强项，「复杂任务先出计划」是功能本身，因此：

- ``no_model`` 这一类降级必须用调用方传进来的 ``chat_model`` 兜底；
- 岗位被显式停用（``disabled``）时**不许**兜底——那是用户主动关的开关；
- 网关真产出过步骤时不许重复问一次主模型；
- 没传 ``chat_model`` 时行为与改动前完全一致。

尺子全部复用 ``parse_steps``，兜底产出的形状与网关一致。
"""
import asyncio
import json

import pytest

from coapis.decision.gateway import LAYER_NO_MODEL, JudgeReply
from coapis.plan import compose
from coapis.plan.compose import _call_chat_model, compose_plan_steps

GOAL = "把左侧栏的会话资源面板改版，去掉多余区块并支持折叠"

STEPS_JSON = json.dumps(
    {
        "steps": [
            {
                "name": "核对面板现状",
                "description": "读代码确认区块来源与渲染位置",
                "expected_outcome": "知道每个区块由哪个组件产出",
            },
            {
                "name": "统一区块结构",
                "description": "引用与产出收进同一处展示",
                "expected_outcome": "页面上不再出现重复区块",
            },
            {
                "name": "验证收起展开",
                "description": "浏览器实测两个方向",
                "expected_outcome": "收起展开都能正常操作",
            },
        ]
    },
    ensure_ascii=False,
)


class _Resp:
    """最小 ChatResponse：只有 content 属性。"""

    def __init__(self, text):
        self.content = [{"type": "text", "text": text}]


class _FakeChatModel:
    """伪装成会话主模型：可调用，返回带 content 的对象。"""

    def __init__(self, text=STEPS_JSON, raises=False, stream=False, delay=0.0):
        self.text = text
        self.raises = raises
        self.stream = stream
        self.delay = delay
        self.calls = []

    async def __call__(self, messages, **kwargs):
        self.calls.append(messages)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.raises:
            raise RuntimeError("主模型挂了")
        if self.stream:
            return self._gen()
        return _Resp(self.text)

    async def _gen(self):
        for piece in ("前半段", self.text):
            yield _Resp(piece)


class _FakeGateway:
    """伪装判断网关：按预设 hit_layer 返回。"""

    def __init__(self, hit_layer, value=None):
        self.hit_layer = hit_layer
        self.value = value
        self.kwargs = None

    async def judge(self, **kwargs):
        self.kwargs = kwargs
        return JudgeReply(
            ok=bool(self.value),
            value=self.value,
            hit_layer=self.hit_layer,
            reason="fake",
        )


def _patch_gateway(monkeypatch, hit_layer, value=None):
    fake = _FakeGateway(hit_layer, value)
    monkeypatch.setattr("coapis.decision.get_judge_gateway", lambda: fake)
    return fake


GATEWAY_STEPS = [
    {"name": "网关步骤一", "description": "甲", "expected_outcome": "乙"},
    {"name": "网关步骤二", "description": "丙", "expected_outcome": "丁"},
]


async def test_槽位没配时用主模型兜底(monkeypatch):
    _patch_gateway(monkeypatch, LAYER_NO_MODEL, value=None)
    model = _FakeChatModel()
    steps = await compose_plan_steps(GOAL, chat_model=model)
    assert len(steps) == 3, steps
    # 形状与网关产出一致，计划卡不用区分来源
    assert set(steps[0]) == {"name", "description", "expected_outcome"}
    assert steps[0]["name"] == "核对面板现状"
    assert len(model.calls) == 1
    # 提示词是同一份：system 讲清阶段，user 带着用户目标
    roles = [m["role"] for m in model.calls[0]]
    assert roles == ["system", "user"]
    assert GOAL in model.calls[0][1]["content"]


async def test_岗位被停用不兜底(monkeypatch):
    """disabled 是用户主动关的开关，兜底会绕过它——禁止。"""
    _patch_gateway(monkeypatch, "disabled", value=None)
    model = _FakeChatModel()
    steps = await compose_plan_steps(GOAL, chat_model=model)
    assert steps == []
    assert model.calls == []


async def test_网关有产出就不重复问主模型(monkeypatch):
    _patch_gateway(monkeypatch, "llm", value=GATEWAY_STEPS)
    model = _FakeChatModel()
    steps = await compose_plan_steps(GOAL, chat_model=model)
    assert [s["name"] for s in steps] == ["网关步骤一", "网关步骤二"]
    assert model.calls == []


async def test_没传主模型时维持现状(monkeypatch):
    """没接线的调用方（别的岗位、旧代码）行为不变，不会凭空多出一次调用。"""
    _patch_gateway(monkeypatch, LAYER_NO_MODEL, value=None)
    assert await compose_plan_steps(GOAL) == []


async def test_主模型输出不可解析则退回空(monkeypatch):
    _patch_gateway(monkeypatch, LAYER_NO_MODEL, value=None)
    model = _FakeChatModel(text="这不是 JSON，我也没法当计划用。")
    assert await compose_plan_steps(GOAL, chat_model=model) == []


async def test_主模型判定不用规划返回空(monkeypatch):
    _patch_gateway(monkeypatch, LAYER_NO_MODEL, value=None)
    model = _FakeChatModel(text='{"steps": []}')
    assert await compose_plan_steps(GOAL, chat_model=model) == []


async def test_直调吞掉超时不外抛():
    model = _FakeChatModel(delay=5.0)
    assert await _call_chat_model(model, "s", "u", timeout=0.05) == ""


async def test_直调吞掉异常不外抛():
    """兜底路径绝不能把主链带崩。"""
    model = _FakeChatModel(raises=True)
    assert await _call_chat_model(model, "s", "u") == ""


async def test_流式返回取末块全量():
    model = _FakeChatModel(stream=True)
    text = await _call_chat_model(model, "s", "u")
    assert text == STEPS_JSON


async def test_没有主模型时直调返回空():
    assert await _call_chat_model(None, "s", "u") == ""


def _many(n):
    return json.dumps(
        {
            "steps": [
                {
                    "name": "步骤%s" % chr(0x4E00 + i),
                    "description": "描述%s" % i,
                    "expected_outcome": "结果%s" % i,
                }
                for i in range(n)
            ]
        },
        ensure_ascii=False,
    )


async def test_兜底复用网关同一把尺子(monkeypatch):
    """条数尺子来自 parse_steps：2~6 条才认，兜底不能自己另立标准。"""
    _patch_gateway(monkeypatch, LAYER_NO_MODEL, value=None)
    model = _FakeChatModel(text=_many(compose.MAX_STEPS))
    assert len(await compose_plan_steps(GOAL, chat_model=model)) == compose.MAX_STEPS

    over = _FakeChatModel(text=_many(compose.MAX_STEPS + 4))
    assert await compose_plan_steps(GOAL, chat_model=over) == []


@pytest.mark.parametrize("layer", ["disabled", "breaker", "budget", "timeout"])
async def test_非槽位缺失一律不兜底(monkeypatch, layer):
    """兜底只在 no_model 这一类触发，别的降级各有其语义，不能一概重问。"""
    _patch_gateway(monkeypatch, layer, value=None)
    model = _FakeChatModel()
    assert await compose_plan_steps(GOAL, chat_model=model) == []
    assert model.calls == []
