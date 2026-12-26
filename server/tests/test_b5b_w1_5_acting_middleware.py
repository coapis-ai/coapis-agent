# -*- coding: utf-8 -*-
"""B5b W1.5 回归测试：CoApisActingMiddleware（v1 ``_acting`` 闸层 → 原生 on_acting）.

清单验收口径：「原生基座的工具执行保持与 v1 一致的 CoApis 治理能力」。本文件锁
六类行为（对齐 v1 ``react_agent.py`` ``_acting`` 2217-2500 的闸层顺序与语义）：

1. **分链隔离**：``is_implemented`` 只认领 on_acting（不与 ContextManager /
   ExperienceInjection / _BlockNormalize 抢链）。
2. **放行透传**：普通工具调用经 ``next_handler`` 原样执行、chunk 一个不丢。
3. **闸层拦截**：计划工具闸 / 循环保护 / 交付新鲜度 / 依赖预检命中时，产出 error
   ``ToolResponse`` 且**不**调 ``next_handler``（原生会把它转成 tool_result 喂回模型）。
4. **JSON 参修复**：create_plan/revise_current_plan 的 subtask 双重编码被修复后
   下传（2.x 的 ``ToolCallBlock.input`` 是 JSON 字符串，须解析→修复→重序列化）。
5. **缓存命中**：幂等工具命中缓存直接下发，不重复执行。
6. **安全兜底 + 台账**：``next_handler`` 抛异常转 error 响应不炸会话；放行/异常都
   记 ``record_tool_call`` 台账。

⚠️ 语义边界（勿误读为全部生效）：Policy 引擎在 v1/native 均恒 ``None``（v1
   ``_register_policy_rules`` 无定义）→ Policy 闸两侧休眠、行为一致；hub 工具闸 /
   判官 HINT / 计划回合认领属 v1 reply 循环机制，本批未迁（见 acting_middleware
   模块 docstring「与 v1 的行为对齐 / 已知差异」）。
"""
from __future__ import annotations

import asyncio
import json
from unittest import mock

import pytest

from agentscope.message import ToolCallBlock
from agentscope.tool import Toolkit, ToolResponse
from agentscope.message import TextBlock

from coapis.agents import acting_middleware as am
from coapis.agents.acting_middleware import (
    CoApisActingMiddleware,
    _error_response,
    _tool_name,
)


# ---------------------------------------------------------------- 替身 / 工具

def make_tool_call(name: str = "web_search", input_dict=None, tc_id: str = "tc1"):
    """构造 2.x ToolCallBlock（input 必须是 JSON 字符串，实测契约）."""
    if input_dict is None:
        input_dict = {"q": "x"}
    return ToolCallBlock(id=tc_id, name=name, input=json.dumps(input_dict, ensure_ascii=False))


class FakeRunning:
    def __init__(self, loop_threshold=None, max_iters=15):
        self.loop_protection_threshold = loop_threshold
        self.max_iters = max_iters


class FakeAgentConfig:
    id = "agent-w15"
    language = "zh"
    modes = []
    skills = []
    features = []

    def __init__(self, loop_threshold=None, max_iters=15):
        self.running = FakeRunning(loop_threshold, max_iters)


class FakeAgent:
    """只提供中间件会读到的属性（无 memory / compression_config）."""

    def __init__(self, *, plan_notebook=None, policy_engine=None,
                 loop_threshold=None, request_context=None):
        self.plan_notebook = plan_notebook
        self._policy_engine = policy_engine
        self._agent_config = FakeAgentConfig(loop_threshold)
        self._request_context = request_context or {"username": "u", "agent_id": "a"}
        self.toolkit = Toolkit()


def _drain(agen):
    """耗尽异步生成器，收集全部产出。"""
    async def run():
        return [item async for item in agen]
    return asyncio.run(run())


async def _collect(agen):
    """async 版 _drain：供 @pytest.mark.asyncio 测试内直接 await（auto 模式下
    测试已跑在事件循环里，不能再嵌套 asyncio.run）。"""
    return [item async for item in agen]


@pytest.fixture
def usage_recorder(monkeypatch):
    """拦 record_tool_call，避免测试写真实用量台账。"""
    calls = []
    monkeypatch.setattr(am, "record_tool_call",
                        lambda **kw: calls.append(kw))
    return calls


# ---------------------------------------------------------------- 1. 分链隔离

def test_is_implemented_only_on_acting():
    mw = CoApisActingMiddleware()
    assert mw.is_implemented("on_acting") is True
    assert mw.is_implemented("on_reply") is False
    assert mw.is_implemented("on_reasoning") is False
    assert mw.is_implemented("on_model_call") is False


# ---------------------------------------------------------------- 2. 放行透传

def test_passthrough_yields_chunks_untouched(usage_recorder):
    mw = CoApisActingMiddleware()
    agent = FakeAgent()
    tc = make_tool_call("web_search")
    resp = ToolResponse(content=[TextBlock(text="result")], state="success")

    async def next_handler(tool_call=None):
        assert tool_call is tc or _tool_name(tool_call) == "web_search"
        yield resp

    out = _drain(mw.on_acting(agent=agent, input_kwargs={"tool_call": tc},
                              next_handler=next_handler))
    assert out == [resp]                       # 原样透传
    assert len(usage_recorder) == 1            # 放行记一次台账
    assert usage_recorder[0]["tool_name"] == "web_search"
    assert usage_recorder[0]["success"] is True


def test_passthrough_multiple_chunks(usage_recorder):
    mw = CoApisActingMiddleware()
    agent = FakeAgent()
    tc = make_tool_call("read_file")
    r1 = ToolResponse(content=[TextBlock(text="a")], state="success")
    r2 = ToolResponse(content=[TextBlock(text="b")], state="success")

    async def next_handler(tool_call=None):
        yield r1
        yield r2

    out = _drain(mw.on_acting(agent=agent, input_kwargs={"tool_call": tc},
                              next_handler=next_handler))
    assert out == [r1, r2]


# ---------------------------------------------------------------- 3. 计划工具闸

def test_plan_gate_blocks_and_skips_next_handler(usage_recorder, monkeypatch):
    mw = CoApisActingMiddleware()
    agent = FakeAgent(plan_notebook=object())   # nb 非 None 才触发闸
    called = {"n": 0}

    async def next_handler(tool_call=None):
        called["n"] += 1
        yield ToolResponse(content=[TextBlock(text="x")], state="success")

    monkeypatch.setattr(am, "check_plan_tool_gate",
                        lambda nb, name: "计划闸拦截：先建计划再调工具")
    out = _drain(mw.on_acting(agent=agent, input_kwargs={"tool_call": make_tool_call("finish_subtask")},
                              next_handler=next_handler))
    assert called["n"] == 0                     # 未放行
    assert len(out) == 1
    assert out[0].state == "error"
    assert "计划闸拦截" in out[0].content[0].text
    assert len(usage_recorder) == 0             # 被拦截不记台账


def test_plan_gate_passes_when_none(usage_recorder, monkeypatch):
    mw = CoApisActingMiddleware()
    agent = FakeAgent(plan_notebook=object())
    monkeypatch.setattr(am, "check_plan_tool_gate", lambda nb, name: None)

    async def next_handler(tool_call=None):
        yield ToolResponse(content=[TextBlock(text="ok")], state="success")

    out = _drain(mw.on_acting(agent=agent, input_kwargs={"tool_call": make_tool_call()},
                              next_handler=next_handler))
    assert len(out) == 1 and out[0].state == "success"


def test_no_plan_notebook_skips_plan_gate(usage_recorder, monkeypatch):
    mw = CoApisActingMiddleware()
    agent = FakeAgent(plan_notebook=None)       # nb None → 闸跳过
    monkeypatch.setattr(am, "check_plan_tool_gate",
                        lambda nb, name: pytest.fail("nb=None 时不应调用"))

    async def next_handler(tool_call=None):
        yield ToolResponse(content=[TextBlock(text="ok")], state="success")

    out = _drain(mw.on_acting(agent=agent, input_kwargs={"tool_call": make_tool_call()},
                              next_handler=next_handler))
    assert out[0].state == "success"


# ---------------------------------------------------------------- 4. Policy 闸休眠

def test_policy_gate_dormant_when_engine_none(usage_recorder):
    mw = CoApisActingMiddleware()
    agent = FakeAgent(policy_engine=None)       # 恒 None（与 v1 一致）

    async def next_handler(tool_call=None):
        yield ToolResponse(content=[TextBlock(text="ok")], state="success")

    out = _drain(mw.on_acting(agent=agent, input_kwargs={"tool_call": make_tool_call()},
                              next_handler=next_handler))
    assert out[0].state == "success"            # 引擎 None → 放行


def test_policy_gate_denies_when_engine_blocks(usage_recorder, monkeypatch):
    mw = CoApisActingMiddleware()

    class FakeEngine:
        def evaluate(self, ctx):
            return False, "模式不允许"

    class FakeReg:
        pass

    class FakeToolkit:
        registry = {"danger_tool": FakeReg()}

    agent = FakeAgent(policy_engine=FakeEngine())
    agent.toolkit = FakeToolkit()
    called = {"n": 0}

    async def next_handler(tool_call=None):
        called["n"] += 1
        yield ToolResponse(content=[TextBlock(text="x")], state="success")

    out = _drain(mw.on_acting(agent=agent, input_kwargs={"tool_call": make_tool_call("danger_tool")},
                              next_handler=next_handler))
    assert called["n"] == 0
    assert out[0].state == "error"
    assert "PolicyDenied" in out[0].content[0].text


# ---------------------------------------------------------------- 5. 循环保护

def test_loop_protection_blocks_after_threshold(usage_recorder):
    # 2026-12-26 闸序迁移适配：同参重复调用现由 ToolCallGuard（4.5 闸）先短路
    # （镜像 v1 闸序，见 test_native_loop_gates_migration.py），循环保护闸的
    # 计数测试必须用**不同参数**才能到达本闸——循环闸按工具名计数、与参数无关。
    mw = CoApisActingMiddleware()
    agent = FakeAgent(loop_threshold=3)         # 阈值 3
    tcs = [make_tool_call("web_search", input_dict={"q": f"x{i}"}, tc_id=f"tc{i}")
           for i in range(4)]

    async def next_handler(tool_call=None):
        yield ToolResponse(content=[TextBlock(text="ok")], state="success")

    states = []
    for tc in tcs[:2]:
        out = _drain(mw.on_acting(agent=agent, input_kwargs={"tool_call": tc},
                                  next_handler=next_handler))
        states.append(out[0].state)
    assert states == ["success", "success"]      # 前 2 次放行执行
    out3 = _drain(mw.on_acting(agent=agent, input_kwargs={"tool_call": tcs[2]},
                               next_handler=next_handler))
    assert out3[0].state == "error"              # 第 3 次（计数达阈值 3）触发循环保护
    assert "循环保护" in out3[0].content[0].text


def test_loop_counter_resets_on_different_tool(usage_recorder):
    mw = CoApisActingMiddleware()
    agent = FakeAgent(loop_threshold=2)

    async def next_handler(tool_call=None):
        yield ToolResponse(content=[TextBlock(text="ok")], state="success")

    # A, B, A, B —— 交替不连续，永不触发
    for name in ["tool_a", "tool_b", "tool_a", "tool_b"]:
        out = _drain(mw.on_acting(agent=agent,
                                  input_kwargs={"tool_call": make_tool_call(name)},
                                  next_handler=next_handler))
        assert out[0].state == "success", f"{name} 不应被循环保护拦截"


# ---------------------------------------------------------------- 6. 交付新鲜度

@pytest.mark.asyncio
async def test_delivery_gate_blocks_finish_plan_done(usage_recorder, monkeypatch):
    mw = CoApisActingMiddleware()
    agent = FakeAgent(plan_notebook=object())
    called = {"n": 0}

    async def next_handler(tool_call=None):
        called["n"] += 1
        yield ToolResponse(content=[TextBlock(text="x")], state="success")

    # 直接打桩 _verify_delivery 返回违规清单，锁「闸接线 + 拦截 + 文案」。
    # 注意：monkeypatch.setattr 到**实例**属性不会自动绑 self，故替身收 (agent, outcome)。
    async def fake_verify(agent, outcome):
        return ["old_report.xlsx"]
    monkeypatch.setattr(mw, "_verify_delivery", fake_verify)

    tc = make_tool_call("finish_plan", {"state": "done", "outcome": "见 old_report.xlsx"})
    out = await _collect(mw.on_acting(agent=agent, input_kwargs={"tool_call": tc},
                                      next_handler=next_handler))
    assert called["n"] == 0
    assert out[0].state == "error"
    assert "交付校验未通过" in out[0].content[0].text


@pytest.mark.asyncio
async def test_delivery_gate_passes_when_no_violation(usage_recorder, monkeypatch):
    mw = CoApisActingMiddleware()
    agent = FakeAgent(plan_notebook=object())
    monkeypatch.setattr(mw, "_verify_delivery",
                        mock.AsyncMock(return_value=[]))

    async def next_handler(tool_call=None):
        yield ToolResponse(content=[TextBlock(text="x")], state="success")

    tc = make_tool_call("finish_plan", {"state": "done", "outcome": "新文件.xlsx"})
    out = await _collect(mw.on_acting(agent=agent, input_kwargs={"tool_call": tc},
                                      next_handler=next_handler))
    assert out[0].state == "success"


@pytest.mark.asyncio
async def test_delivery_gate_skips_finish_plan_not_done(usage_recorder, monkeypatch):
    mw = CoApisActingMiddleware()
    agent = FakeAgent(plan_notebook=object())
    monkeypatch.setattr(mw, "_verify_delivery",
                        mock.AsyncMock(side_effect=AssertionError("state!=done 不应校验")))

    async def next_handler(tool_call=None):
        yield ToolResponse(content=[TextBlock(text="x")], state="success")

    tc = make_tool_call("finish_plan", {"state": "in_progress"})
    out = await _collect(mw.on_acting(agent=agent, input_kwargs={"tool_call": tc},
                                      next_handler=next_handler))
    assert out[0].state == "success"


@pytest.mark.asyncio
async def test_verify_delivery_skips_without_plan():
    mw = CoApisActingMiddleware()
    agent = FakeAgent(plan_notebook=None)       # 无计划 → 跳过校验（宁漏勿误杀）
    result = await mw._verify_delivery(agent, "anything")
    assert result == []


# ---------------------------------------------------------------- 7. JSON 参修复

def test_json_args_fixed_and_passed_downstream(usage_recorder):
    mw = CoApisActingMiddleware()
    agent = FakeAgent()
    received = {}

    async def next_handler(tool_call=None):
        received["input"] = tool_use_input_safe(tool_call)
        yield ToolResponse(content=[TextBlock(text="ok")], state="success")

    # subtask 被模型双重编码成 JSON 字符串
    tc = make_tool_call("create_plan", {"subtask": "{\"steps\": [1,2]}", "goal": "g"})
    out = _drain(mw.on_acting(agent=agent, input_kwargs={"tool_call": tc},
                              next_handler=next_handler))
    assert out[0].state == "success"
    subtask = received["input"].get("subtask")
    assert isinstance(subtask, dict) and subtask == {"steps": [1, 2]}   # 已修复为 dict


def test_json_args_untouched_for_non_plan_tool(usage_recorder):
    mw = CoApisActingMiddleware()
    agent = FakeAgent()
    received = {}

    async def next_handler(tool_call=None):
        received["input"] = tool_use_input_safe(tool_call)
        yield ToolResponse(content=[TextBlock(text="ok")], state="success")

    tc = make_tool_call("web_search", {"subtask": "not-json"})
    _drain(mw.on_acting(agent=agent, input_kwargs={"tool_call": tc},
                        next_handler=next_handler))
    assert received["input"]["subtask"] == "not-json"   # 非计划工具不修复


def tool_use_input_safe(block):
    from coapis.compat import tool_use_input
    return tool_use_input(block)


# ---------------------------------------------------------------- 8. 缓存命中

def test_cache_hit_returns_cached_without_executing(usage_recorder, monkeypatch):
    mw = CoApisActingMiddleware()
    agent = FakeAgent()
    called = {"n": 0}
    cached_resp = ToolResponse(content=[TextBlock(text="cached")], state="success")

    class FakeCache:
        def get(self, name, params):
            return cached_resp if name == "get_weather" else None
        def put(self, *a, **k):
            pass
        def invalidate(self, *a, **k):
            pass

    monkeypatch.setattr(am, "is_idempotent", lambda name: name == "get_weather")
    monkeypatch.setattr(am, "get_cache", lambda: FakeCache())

    async def next_handler(tool_call=None):
        called["n"] += 1
        yield ToolResponse(content=[TextBlock(text="live")], state="success")

    tc = make_tool_call("get_weather", {"city": "SZ"})
    out = _drain(mw.on_acting(agent=agent, input_kwargs={"tool_call": tc},
                              next_handler=next_handler))
    assert called["n"] == 0                     # 命中缓存不执行
    assert out == [cached_resp]


def test_cache_put_on_idempotent_success(usage_recorder, monkeypatch):
    mw = CoApisActingMiddleware()
    agent = FakeAgent()
    stored = {}

    class FakeCache:
        def get(self, name, params):
            return None
        def put(self, name, params, result):
            stored["last"] = (name, result)
        def invalidate(self, *a, **k):
            pass

    monkeypatch.setattr(am, "is_idempotent", lambda name: name == "get_weather")
    monkeypatch.setattr(am, "get_cache", lambda: FakeCache())

    live = ToolResponse(content=[TextBlock(text="live")], state="success")

    async def next_handler(tool_call=None):
        yield live

    tc = make_tool_call("get_weather", {"city": "SZ"})
    _drain(mw.on_acting(agent=agent, input_kwargs={"tool_call": tc},
                        next_handler=next_handler))
    assert stored["last"][0] == "get_weather"
    assert stored["last"][1] is live            # 成功结果写入缓存


# ---------------------------------------------------------------- 9. 依赖预检（v1 bug 修正）

@pytest.mark.asyncio
async def test_dep_precheck_uses_singleton_no_typeerror(monkeypatch):
    mw = CoApisActingMiddleware()

    class FakeResult:
        def __init__(self, ok, hint):
            self.ok = ok
            self.hint = hint

    async def fake_ensure(name):
        return FakeResult(False, "依赖 X 安装失败")
    monkeypatch.setattr(am._dep_manager, "ensure_for_tool", fake_ensure)
    assert await mw._dep_precheck("some_tool") == "依赖 X 安装失败"

    async def ok_ensure(name):
        return FakeResult(True, "")
    monkeypatch.setattr(am._dep_manager, "ensure_for_tool", ok_ensure)
    assert await mw._dep_precheck("some_tool") is None


@pytest.mark.asyncio
async def test_dep_precheck_blocks_tool(usage_recorder, monkeypatch):
    mw = CoApisActingMiddleware()
    agent = FakeAgent()
    called = {"n": 0}

    class FakeResult:
        ok = False
        hint = "缺少依赖 Y，请先安装"

    async def fake_ensure(name):
        return FakeResult()
    monkeypatch.setattr(am._dep_manager, "ensure_for_tool", fake_ensure)

    async def next_handler(tool_call=None):
        called["n"] += 1
        yield ToolResponse(content=[TextBlock(text="x")], state="success")

    out = await _collect(mw.on_acting(agent=agent, input_kwargs={"tool_call": make_tool_call()},
                                      next_handler=next_handler))
    assert called["n"] == 0
    assert out[0].state == "error"
    assert "缺少依赖 Y" in out[0].content[0].text


# ---------------------------------------------------------------- 10. 异常兜底

def test_next_handler_exception_converted_to_error(usage_recorder):
    mw = CoApisActingMiddleware()
    agent = FakeAgent()

    async def next_handler(tool_call=None):
        raise RuntimeError("tool exploded")
        yield  # pragma: no cover - 让它成为生成器

    out = _drain(mw.on_acting(agent=agent, input_kwargs={"tool_call": make_tool_call()},
                              next_handler=next_handler))
    assert len(out) == 1
    assert out[0].state == "error"
    assert "Tool Error" in out[0].content[0].text
    assert "tool exploded" in out[0].content[0].text
    # 异常也记台账（success=False）
    assert len(usage_recorder) == 1
    assert usage_recorder[0]["success"] is False


# ---------------------------------------------------------------- 11. 辅助函数

def test_response_text_extraction():
    assert am._response_text(None) == ""
    r = ToolResponse(content=[TextBlock(text="hello")], state="success")
    assert am._response_text(r) == "hello"


def test_error_response_shape():
    er = _error_response("blocked")
    assert er.state == "error"
    assert er.content[0].text == "blocked"


def test_as_response_passthrough_toolresponse():
    r = ToolResponse(content=[TextBlock(text="x")], state="success")
    assert CoApisActingMiddleware._as_response(r) is r


def test_as_response_wraps_dict():
    out = CoApisActingMiddleware._as_response({"content": [{"type": "text", "text": "hi"}]})
    assert out.content[0].text == "hi"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))