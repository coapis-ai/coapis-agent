# -*- coding: utf-8 -*-
"""B5b W1.4 回归测试：ThinkingBudgetMiddleware（原生思考开支控制）。

把 ``CoPawAgent._reasoning`` 里「模型调用前施形状、调用后还原」的思考开支编排
抽成原生 middleware。判档与整形规则**复用 v1 同一批 helper**（不重抄），本测试
只锁 middleware 的编排时序与降级契约：

1. 非流式：apply 在 ``next_handler`` 之前、restore 在之后，restore 收到 apply 的凭证；
2. 流式：restore 必须在异步生成器**耗尽后**才触发（惰性生成器首次迭代才发请求）；
3. apply 失败 → 降级为「不控预算」，仍调用 next_handler，不掀翻会话；
4. next_handler 抛异常 → 仍先 restore 再向上抛；
5. 判档 effort 优先于规则兜底；
6. 无 model → 原样透传；
7. 真 helper 端到端：形状在调用中落到 generate_kwargs、调用后还原。

⚠️ 判档/整形规则本身（classify/apply/restore/shape 映射）由
   ``test_thinking_effort_c1.py`` 用真 helper 锁死，本文件不重复验证。
"""
from __future__ import annotations

import asyncio

import pytest

from coapis.agents.native_middleware import ThinkingBudgetMiddleware


class FakeMsg:
    """轻量 Msg 替身：只提供 middleware 会读到的接口（role/content/get_text_content）。"""

    def __init__(self, role, content, text=None):
        self.role = role
        self.content = content
        self._text = text

    def get_text_content(self, separator="\n"):
        if self._text is not None:
            return self._text
        parts = [getattr(b, "text", "") for b in (self.content or [])]
        return separator.join(p for p in parts if p)


# ---------------------------------------------------------------- 纯函数


def test_last_user_text_picks_latest_user():
    msgs = [
        FakeMsg("user", [], "first"),
        FakeMsg("assistant", [], "a"),
        FakeMsg("user", [], "second"),
    ]
    assert ThinkingBudgetMiddleware._last_user_text(msgs) == "second"


def test_last_user_text_empty_when_no_user():
    assert ThinkingBudgetMiddleware._last_user_text([FakeMsg("assistant", [], "a")]) == ""


def test_history_dicts_dumps_pydantic_blocks():
    from agentscope.message import TextBlock

    m = FakeMsg("user", [TextBlock(type="text", text="hi")])
    out = ThinkingBudgetMiddleware._history_dicts([m])
    assert len(out) == 1
    assert out[0]["role"] == "user"
    assert isinstance(out[0]["content"], list)
    # 原生块是 pydantic，必须转成 dict（classify 用 isinstance(block, dict) 探测）
    assert isinstance(out[0]["content"][0], dict)


# ---------------------------------------------------------------- 编排时序


def test_apply_before_call_restore_after(monkeypatch):
    import coapis.agents.plan_gate as pg
    import coapis.agents.utils.thinking_budget as tb

    calls = []
    sentinel = {"target": "fake"}

    def fake_apply(model, effort, model_label=None):
        calls.append(("apply", effort))
        return sentinel

    monkeypatch.setattr(tb, "apply_thinking_shape", fake_apply)
    monkeypatch.setattr(tb, "restore_thinking_shape", lambda r: calls.append(("restore", r)))
    monkeypatch.setattr(pg.ComplexityClassifier, "pop_effort", lambda text: "medium")

    mw = ThinkingBudgetMiddleware()

    async def next_handler():
        calls.append(("call",))
        return "RESP"

    result = asyncio.run(
        mw.on_model_call(
            agent=None,
            input_kwargs={
                "current_model": object(),
                "messages": [FakeMsg("user", [], "do stuff")],
            },
            next_handler=next_handler,
        )
    )
    assert result == "RESP"
    assert [c[0] for c in calls] == ["apply", "call", "restore"]
    assert calls[-1][1] is sentinel  # restore 收到 apply 返回的凭证


def test_streaming_restore_only_after_exhaustion(monkeypatch):
    import coapis.agents.plan_gate as pg
    import coapis.agents.utils.thinking_budget as tb

    calls = []
    monkeypatch.setattr(tb, "apply_thinking_shape", lambda *a, **k: {"t": 1})
    monkeypatch.setattr(tb, "restore_thinking_shape", lambda r: calls.append("restore"))
    monkeypatch.setattr(pg.ComplexityClassifier, "pop_effort", lambda text: "medium")

    mw = ThinkingBudgetMiddleware()

    async def gen():
        yield "c1"
        yield "c2"

    async def next_handler():
        return gen()

    async def run():
        result = await mw.on_model_call(
            agent=None,
            input_kwargs={
                "current_model": object(),
                "messages": [FakeMsg("user", [], "x")],
            },
            next_handler=next_handler,
        )
        # 生成器尚未被消费 —— restore 绝不能提前触发
        assert calls == [], "restore must not fire before the stream is consumed"
        chunks = [c async for c in result]
        return chunks

    chunks = asyncio.run(run())
    assert chunks == ["c1", "c2"]
    assert calls == ["restore"]


def test_apply_failure_degrades_to_no_control(monkeypatch):
    import coapis.agents.utils.thinking_budget as tb

    def boom(*a, **k):
        raise RuntimeError("shape fail")

    monkeypatch.setattr(tb, "apply_thinking_shape", boom)
    mw = ThinkingBudgetMiddleware()
    called = []

    async def next_handler():
        called.append(1)
        return "RESP"

    result = asyncio.run(
        mw.on_model_call(
            agent=None,
            input_kwargs={
                "current_model": object(),
                "messages": [FakeMsg("user", [], "x")],
            },
            next_handler=next_handler,
        )
    )
    assert result == "RESP"
    assert called == [1]


def test_next_handler_exception_still_restores(monkeypatch):
    import coapis.agents.plan_gate as pg
    import coapis.agents.utils.thinking_budget as tb

    calls = []
    monkeypatch.setattr(tb, "apply_thinking_shape", lambda *a, **k: {"t": 1})
    monkeypatch.setattr(tb, "restore_thinking_shape", lambda r: calls.append("restore"))
    monkeypatch.setattr(pg.ComplexityClassifier, "pop_effort", lambda text: "medium")

    mw = ThinkingBudgetMiddleware()

    async def next_handler():
        raise ValueError("model down")

    with pytest.raises(ValueError):
        asyncio.run(
            mw.on_model_call(
                agent=None,
                input_kwargs={
                    "current_model": object(),
                    "messages": [FakeMsg("user", [], "x")],
                },
                next_handler=next_handler,
            )
        )
    assert calls == ["restore"]  # 抛异常也必须先还原


def test_judge_effort_preferred_over_rules(monkeypatch):
    import coapis.agents.plan_gate as pg
    import coapis.agents.utils.thinking_budget as tb

    seen = {}

    def fake_apply(model, effort, model_label=None):
        seen["effort"] = effort
        return {"t": 1}

    monkeypatch.setattr(tb, "apply_thinking_shape", fake_apply)
    monkeypatch.setattr(tb, "restore_thinking_shape", lambda r: None)
    monkeypatch.setattr(pg.ComplexityClassifier, "pop_effort", lambda text: "high")

    mw = ThinkingBudgetMiddleware()

    async def next_handler():
        return "R"

    asyncio.run(
        mw.on_model_call(
            agent=None,
            input_kwargs={
                "current_model": object(),
                "messages": [FakeMsg("user", [], "x")],
            },
            next_handler=next_handler,
        )
    )
    assert seen["effort"] == "high"


def test_no_model_passthrough():
    mw = ThinkingBudgetMiddleware()
    called = []

    async def next_handler():
        called.append(1)
        return "RESP"

    result = asyncio.run(
        mw.on_model_call(
            agent=None,
            input_kwargs={"current_model": None, "messages": []},
            next_handler=next_handler,
        )
    )
    assert result == "RESP"
    assert called == [1]


# ---------------------------------------------------------------- 真 helper 端到端


def test_integration_real_helpers_shape_and_restore(monkeypatch):
    """接线证明：真 apply/restore 经 middleware 生效——调用中形状落地、调用后还原。

    只 monkeypatch ``model_slot_of`` 让厂形落到 ollama（已知形状），避免依赖
    ProviderManager 注册；apply/restore/effort_shape 全走真实现。
    """
    import coapis.agents.plan_gate as pg
    import coapis.agents.utils.thinking_budget as tb

    monkeypatch.setattr(
        tb,
        "model_slot_of",
        lambda m: {"pid": "p", "ptype": "ollama", "base_url": "", "model": "m"},
    )
    monkeypatch.setattr(pg.ComplexityClassifier, "pop_effort", lambda text: "minimal")

    class FakeModel:
        def __init__(self):
            self.generate_kwargs = {"temperature": 0.3}
            self.model_name = "test"

    model = FakeModel()
    mw = ThinkingBudgetMiddleware()
    observed = {}

    async def next_handler():
        # 模型调用发生的当下，ollama minimal 形状应已写进 generate_kwargs
        observed["during"] = dict(model.generate_kwargs)
        return "RESP"

    result = asyncio.run(
        mw.on_model_call(
            agent=None,
            input_kwargs={
                "current_model": model,
                "messages": [FakeMsg("user", [], "x")],
            },
            next_handler=next_handler,
        )
    )
    assert result == "RESP"
    # 调用中：ollama minimal = 关思考（enable_thinking=False）
    assert observed["during"].get("chat_template_kwargs", {}).get("enable_thinking") is False
    # 调用后：还原回原样（跨轮不粘滞）
    assert model.generate_kwargs == {"temperature": 0.3}


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))