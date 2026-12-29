# -*- coding: utf-8 -*-
"""B5b W1.3 回归测试：ContextManagerMiddleware（v1 context_manager 五钩子 → 原生转发）.

清单验收口径：「context_manager 钩子触发台账（零业务逻辑改写，纯转发）」。
本文件用记录型 ``LedgerContextManager`` 建台账，只锁四件事：

1. **触发时序**：pre 钩子在 ``next_handler`` 之前、post 钩子在流耗尽之后；
   中间事件原样透传，一个不丢、一个不增。
2. **入参映射**（native → v1，实测契约对齐 2.0.12 ``agent/_agent.py``）：
   on_reply 的 ``input_kwargs={"inputs","structured_schema"}`` → pre_reply 收
   ``{"msg": inputs}``；on_reasoning ``{"tool_choice"}``、on_acting ``{"tool_call"}``
   原样透传；post 钩子的 output 从 ``state.context`` 尾消息兜底（原生事件流
   ReplyEnd/ModelCallEnd 不携带 Msg 本体）。
3. **安全降级**：任一钩子抛异常不得中断 reply；context_manager 缺某钩子静默跳过。
4. **分链隔离**：``is_implemented`` 只认领 on_reply/on_reasoning/on_acting，
   **不认领 on_model_call**——与最内层 ``_BlockNormalizeMiddleware`` 分链互不干扰。

⚠️ 语义边界（勿误读为功能完成）：v1 五钩子靠 ``agent.memory`` /
   ``agent.compression_config`` 驱动，原生 ``Agent`` 无这两属性，故钩子在 native 上
   **安全空转**；真正生效依赖 B5c 记忆/计划改道把 memory 对齐到 ``state.context``。
   本测试只证明「转发管道正确接线 + 触发台账」，不声称记忆/压缩在 native 已可用。
"""
from __future__ import annotations

import asyncio

import pytest

from coapis.agents.native_agent import ContextManagerMiddleware


# ---------------------------------------------------------------- 替身

class LedgerContextManager:
    """记录型 context_manager 替身：只记钩子触发台账，零业务逻辑。

    签名对齐 ``agents/context/base_context_manager.py`` 五钩子：
    ``pre_*(agent, kwargs)``；``post_*(agent, kwargs, output)``。
    ``fail_hooks`` 里的钩子会抛异常，用于验证安全降级。
    """

    def __init__(self, fail_hooks=()):
        self.calls = []  # 台账：(hook_name, kwargs, output)
        self.fail_hooks = set(fail_hooks)

    def _maybe_fail(self, name):
        if name in self.fail_hooks:
            raise RuntimeError(f"{name} boom")

    async def pre_reply(self, agent, kwargs):
        self._maybe_fail("pre_reply")
        self.calls.append(("pre_reply", kwargs, None))
        return None

    async def pre_reasoning(self, agent, kwargs):
        self._maybe_fail("pre_reasoning")
        self.calls.append(("pre_reasoning", kwargs, None))
        return None

    async def post_reasoning(self, agent, kwargs, output):
        self._maybe_fail("post_reasoning")
        self.calls.append(("post_reasoning", kwargs, output))
        return None

    async def post_acting(self, agent, kwargs, output):
        self._maybe_fail("post_acting")
        self.calls.append(("post_acting", kwargs, output))
        return None

    async def post_reply(self, agent, kwargs, output):
        self._maybe_fail("post_reply")
        self.calls.append(("post_reply", kwargs, output))
        return None


class FakeState:
    def __init__(self, context):
        self.context = context


class FakeAgent:
    """只提供 middleware 会读到的 ``state.context``。"""

    def __init__(self, context=None):
        self.state = FakeState(context if context is not None else [])


def _drain(agen):
    """耗尽异步生成器，收集全部产出。"""
    async def run():
        return [item async for item in agen]
    return asyncio.run(run())


# ---------------------------------------------------------------- 1. 触发时序


def test_on_reply_pre_before_stream_post_after():
    cm = LedgerContextManager()
    agent = FakeAgent(context=["TAIL"])
    mw = ContextManagerMiddleware(cm)
    seen_during_stream = {}

    async def next_handler():
        # 流开始迭代时：pre 必须已触发、post 必须未触发
        seen_during_stream["names"] = [c[0] for c in cm.calls]
        yield "e1"
        yield "e2"

    out = _drain(mw.on_reply(
        agent=agent,
        input_kwargs={"inputs": "USER_MSG", "structured_schema": None},
        next_handler=next_handler,
    ))
    assert out == ["e1", "e2"]                       # 事件原样透传
    assert seen_during_stream["names"] == ["pre_reply"]   # pre 先于流
    assert [c[0] for c in cm.calls] == ["pre_reply", "post_reply"]  # post 后于流


def test_on_reasoning_pre_before_post_after_exhaustion():
    cm = LedgerContextManager()
    agent = FakeAgent(context=["R"])
    mw = ContextManagerMiddleware(cm)
    checked = {}

    async def next_handler():
        yield "a"
        yield "b"

    async def run():
        gen = mw.on_reasoning(
            agent=agent,
            input_kwargs={"tool_choice": None},
            next_handler=next_handler,
        )
        out = []
        async for e in gen:
            out.append(e)
            if e == "a":  # 流未耗尽前 post 绝不能触发
                checked["mid"] = [c[0] for c in cm.calls]
        return out

    out = asyncio.run(run())
    assert out == ["a", "b"]
    assert checked["mid"] == ["pre_reasoning"]                    # 中途只有 pre
    assert [c[0] for c in cm.calls] == ["pre_reasoning", "post_reasoning"]


def test_on_acting_fires_only_post_acting():
    # v1 五钩子里 acting 只有 post_acting（无 pre_acting）——on_acting 不得虚构 pre。
    cm = LedgerContextManager()
    agent = FakeAgent(context=["TOOL_OUT"])
    mw = ContextManagerMiddleware(cm)

    async def next_handler():
        yield "t1"

    out = _drain(mw.on_acting(
        agent=agent,
        input_kwargs={"tool_call": {"name": "x"}},
        next_handler=next_handler,
    ))
    assert out == ["t1"]
    assert [c[0] for c in cm.calls] == ["post_acting"]   # 无 pre_acting


# ---------------------------------------------------------------- 2. 入参映射


def test_pre_reply_maps_inputs_to_msg():
    cm = LedgerContextManager()
    agent = FakeAgent()
    mw = ContextManagerMiddleware(cm)

    async def next_handler():
        yield "x"

    _drain(mw.on_reply(agent=agent, input_kwargs={"inputs": "M", "structured_schema": None},
                       next_handler=next_handler))
    pre = cm.calls[0]
    assert pre[0] == "pre_reply"
    assert pre[1] == {"msg": "M"}          # native inputs → v1 msg
    # post_reply 的 output 从 state.context 尾兜底（agent.context 为空 → None）
    assert cm.calls[1][2] is None


def test_post_output_captured_from_state_context_tail():
    cm = LedgerContextManager()
    agent = FakeAgent(context=["m1", "m2", "FINAL"])
    mw = ContextManagerMiddleware(cm)

    async def next_handler():
        yield "e"

    _drain(mw.on_reply(agent=agent, input_kwargs={"inputs": "M"}, next_handler=next_handler))
    assert cm.calls[1][0] == "post_reply"
    assert cm.calls[1][2] == "FINAL"       # context[-1]


def test_reasoning_kwargs_passthrough():
    cm = LedgerContextManager()
    agent = FakeAgent()
    mw = ContextManagerMiddleware(cm)
    tool_choice = {"type": "tool"}

    async def next_handler():
        yield "e"

    _drain(mw.on_reasoning(agent=agent, input_kwargs={"tool_choice": tool_choice},
                           next_handler=next_handler))
    # native 的 tool_choice 原样透传给 pre/post_reasoning
    assert cm.calls[0][1] == {"tool_choice": tool_choice}
    assert cm.calls[1][1] == {"tool_choice": tool_choice}


# ---------------------------------------------------------------- 3. 安全降级


def test_hook_exception_does_not_break_reply():
    cm = LedgerContextManager(fail_hooks={"pre_reply", "post_reply"})
    agent = FakeAgent()
    mw = ContextManagerMiddleware(cm)

    async def next_handler():
        yield "ok"

    out = _drain(mw.on_reply(agent=agent, input_kwargs={"inputs": "M"},
                             next_handler=next_handler))  # 不得抛
    assert out == ["ok"]


def test_reasoning_hook_exception_does_not_break_stream():
    cm = LedgerContextManager(fail_hooks={"pre_reasoning"})
    agent = FakeAgent()
    mw = ContextManagerMiddleware(cm)

    async def next_handler():
        yield "s1"
        yield "s2"

    out = _drain(mw.on_reasoning(agent=agent, input_kwargs={"tool_choice": None},
                                 next_handler=next_handler))
    assert out == ["s1", "s2"]


def test_missing_hook_tolerated():
    # context_manager 只实现 post_acting，其余钩子缺失 → 静默跳过，不报错。
    class Partial:
        def __init__(self):
            self.calls = []

        async def post_acting(self, agent, kwargs, output):
            self.calls.append(("post_acting", output))

    cm = Partial()
    agent = FakeAgent(context=["X"])
    mw = ContextManagerMiddleware(cm)

    async def next_handler():
        yield "t"

    out = _drain(mw.on_acting(agent=agent, input_kwargs={"tool_call": {}},
                              next_handler=next_handler))
    assert out == ["t"]
    assert cm.calls == [("post_acting", "X")]


def test_no_context_manager_hooks_at_all_tolerated():
    class Empty:
        pass

    mw = ContextManagerMiddleware(Empty())
    agent = FakeAgent()

    async def next_handler():
        yield "only"

    out = _drain(mw.on_reply(agent=agent, input_kwargs={"inputs": "M"},
                             next_handler=next_handler))
    assert out == ["only"]


# ---------------------------------------------------------------- 4. 分链隔离


def test_is_implemented_only_three_lifecycle_hooks():
    mw = ContextManagerMiddleware(LedgerContextManager())
    assert mw.is_implemented("on_reply") is True
    assert mw.is_implemented("on_reasoning") is True
    assert mw.is_implemented("on_acting") is True
    # 不认领 on_model_call —— 与最内层 _BlockNormalizeMiddleware 分链，互不干扰
    assert mw.is_implemented("on_model_call") is False


def test_tail_msg_helpers():
    assert ContextManagerMiddleware._tail_msg(FakeAgent(context=["a", "b", "c"])) == "c"
    assert ContextManagerMiddleware._tail_msg(FakeAgent(context=[])) is None

    class NoState:
        pass

    assert ContextManagerMiddleware._tail_msg(NoState()) is None


# ---------------------------------------------------------------- 5. 接线端到端
# 业务路径真构造 CoApisAgentNative（mock 重活装配），验证 ContextManagerMiddleware
# 按 is_implemented 分拣进 on_reply/on_reasoning/on_acting 三条链、且**不进**
# on_model_call 链（与最内层 _BlockNormalizeMiddleware 分链）。
# 模式对齐 test_b5b_w1_2_business_assembly.py 的 assembly_mocks。

from unittest import mock

from agentscope.tool import Toolkit

from coapis.agents import native_agent as na_module
from coapis.agents.agent_business import CoApisBusinessMixin
from coapis.agents.native_agent import CoApisAgentNative


class _FakeRunning:
    max_iters = 9


class _FakeAgentConfig:
    id = "agent-w13"
    language = "zh"
    running = _FakeRunning()


class _FakeModel:
    def __init__(self):
        self.model = "fake/model"


class _FakeFormatter:
    async def format(self, messages, **kwargs):  # pragma: no cover
        return messages


@pytest.fixture
def assembly_mocks(monkeypatch):
    """mock 重活装配 + 模型工厂（同 W1.2 测试模式），让业务路径可轻量构造。"""
    fake_toolkit = Toolkit()
    monkeypatch.setattr(CoApisBusinessMixin, "_create_toolkit",
                        lambda self, namesake_strategy="skip": fake_toolkit)
    monkeypatch.setattr(CoApisBusinessMixin, "_register_skills",
                        lambda self, tk: None)
    monkeypatch.setattr(CoApisBusinessMixin, "_build_sys_prompt",
                        lambda self: "MOCK-SYS-PROMPT")
    monkeypatch.setattr(CoApisBusinessMixin, "_register_plan_tools",
                        lambda self, tools: None)
    fake = mock.Mock(return_value=(_FakeModel(), _FakeFormatter()))
    monkeypatch.setattr(na_module, "create_model_and_formatter", fake)
    monkeypatch.setattr(na_module, "create_model_and_formatter_from_ref", fake)
    return fake_toolkit


def test_业务路径_有context_manager_挂进三条生命周期链(assembly_mocks):
    cm = LedgerContextManager()
    agent = CoApisAgentNative(
        agent_config=_FakeAgentConfig(),
        request_context={"binding_key": ""},
        context_manager=cm,
    )
    # on_reply/on_reasoning/on_acting 三链都有它
    assert any(isinstance(m, ContextManagerMiddleware)
               for m in agent._reply_middlewares)
    assert any(isinstance(m, ContextManagerMiddleware)
               for m in agent._reasoning_middlewares)
    assert any(isinstance(m, ContextManagerMiddleware)
               for m in agent._acting_middlewares)
    # 且它持有传入的 context_manager
    holder = [m for m in agent._reply_middlewares
              if isinstance(m, ContextManagerMiddleware)][0]
    assert holder._cm is cm


def test_业务路径_无context_manager_不挂(assembly_mocks):
    agent = CoApisAgentNative(
        agent_config=_FakeAgentConfig(),
        request_context={"binding_key": ""},
        # 不传 context_manager（默认 None）
    )
    assert not any(isinstance(m, ContextManagerMiddleware)
                   for m in agent._reply_middlewares)
    assert not any(isinstance(m, ContextManagerMiddleware)
                   for m in agent._reasoning_middlewares)
    assert not any(isinstance(m, ContextManagerMiddleware)
                   for m in agent._acting_middlewares)


def test_分链_ContextManagerMiddleware不进model_call链(assembly_mocks):
    agent = CoApisAgentNative(
        agent_config=_FakeAgentConfig(),
        request_context={"binding_key": ""},
        context_manager=LedgerContextManager(),
    )
    # model_call 链里只有块归一，没有 ContextManagerMiddleware（分链隔离）
    assert not any(isinstance(m, ContextManagerMiddleware)
                   for m in agent._model_call_middlewares)
    # 块归一仍在 model_call 链（两 middleware 共存、各管各的链）
    assert any(isinstance(m, na_module._BlockNormalizeMiddleware)
               for m in agent._model_call_middlewares)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))