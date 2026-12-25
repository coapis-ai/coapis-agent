"""A1（2026-12-25 甲案拍板）：思考语言增强契约锁。

两个部件：
1. ThinkingLanguageMiddleware — 出站侧给最后一条 user 消息追加中文思考约束，
   调用后还原（不写会话记忆）；lang!=zh / 无 user 消息 / 幂等 / 异常 / 流式
   路径全覆盖。
2. apply_task_tool_zh_descriptions — 中文环境把 Task 四工具英文库描述覆盖为
   对等中文；非中文环境零改动；覆盖失败不抛出。

背景（6 轮裸调 Q3 实验）：思考语言概率性，系统提示语言指令在工具场景
~1/3 生效，用户级指令最强（无工具 5/5）。
"""
import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentscope.message import Msg, TextBlock

from coapis.agents.native_middleware import ThinkingLanguageMiddleware
from coapis.agents.native_agent import apply_task_tool_zh_descriptions

SUFFIX = "（请全程使用中文进行思考）"


def _agent(lang="zh"):
    class _A:
        pass

    a = _A()
    if lang is not None:
        a._language = lang
    return a


def _msgs(text="帮我查天气"):
    return [
        Msg(name="user", content=[TextBlock(type="text", text=text)], role="user"),
    ]


def _run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


async def _aw(value):
    return value


class TestThinkingLanguageMiddleware:
    def test_zh_appends_and_restores(self):
        mw = ThinkingLanguageMiddleware()
        msgs = _msgs()
        seen = {}

        async def handler():
            seen["during"] = msgs[0].content[0].text
            return "ok"

        async def main():
            return await mw.on_model_call(_agent("zh"), {"messages": msgs}, handler)

        result = _run(main())
        assert result == "ok"
        assert seen["during"].endswith(SUFFIX)
        # 调用后还原，不污染记忆
        assert msgs[0].content[0].text == "帮我查天气"

    def test_non_zh_noop(self):
        mw = ThinkingLanguageMiddleware()
        msgs = _msgs()
        seen = {}

        async def handler():
            seen["during"] = msgs[0].content[0].text
            return "ok"

        async def main():
            return await mw.on_model_call(_agent("en"), {"messages": msgs}, handler)

        _run(main())
        assert seen["during"] == "帮我查天气"

    def test_missing_language_attr_defaults_zh(self):
        mw = ThinkingLanguageMiddleware()
        msgs = _msgs()
        seen = {}

        async def handler():
            seen["during"] = msgs[0].content[0].text
            return "ok"

        async def main():
            return await mw.on_model_call(_agent(None), {"messages": msgs}, handler)

        _run(main())
        assert seen["during"].endswith(SUFFIX)

    def test_idempotent_when_suffix_present(self):
        mw = ThinkingLanguageMiddleware()
        msgs = _msgs("帮我查天气" + SUFFIX)
        seen = {}

        async def handler():
            seen["during"] = msgs[0].content[0].text
            return "ok"

        async def main():
            return await mw.on_model_call(_agent("zh"), {"messages": msgs}, handler)

        _run(main())
        # 已带后缀 → 不重复追加
        assert seen["during"].count(SUFFIX) == 1

    def test_no_user_message_passthrough(self):
        mw = ThinkingLanguageMiddleware()

        async def handler():
            return "ok"

        async def main():
            return await mw.on_model_call(
                _agent("zh"), {"messages": []}, handler
            )

        assert _run(main()) == "ok"

    def test_exception_restores_text(self):
        mw = ThinkingLanguageMiddleware()
        msgs = _msgs()

        async def handler():
            raise RuntimeError("model down")

        async def main():
            with pytest.raises(RuntimeError):
                await mw.on_model_call(_agent("zh"), {"messages": msgs}, handler)

        _run(main())
        assert msgs[0].content[0].text == "帮我查天气"

    def test_streaming_restores_after_exhaust(self):
        mw = ThinkingLanguageMiddleware()
        msgs = _msgs()
        seen = {}

        async def gen():
            seen["during"] = msgs[0].content[0].text
            yield "chunk"

        async def handler():
            return gen()

        async def main():
            out = []
            result = await mw.on_model_call(
                _agent("zh"), {"messages": msgs}, handler
            )
            async for c in result:
                out.append(c)
            return out

        out = _run(main())
        assert out == ["chunk"]
        assert seen["during"].endswith(SUFFIX)
        assert msgs[0].content[0].text == "帮我查天气"

    def test_picks_last_user_with_text_block(self):
        """tool_result 型 user 消息（无 text 块）不应被注入。"""
        mw = ThinkingLanguageMiddleware()
        msgs = [
            Msg(name="user", content=[TextBlock(type="text", text="真实问题")], role="user"),
            # 无 text 块的 user 消息（如纯工具结果载体）→ 不应被注入
            Msg(name="user", content=[], role="user"),
        ]
        seen = {}

        async def handler():
            seen["t0"] = msgs[0].content[0].text
            return "ok"

        async def main():
            return await mw.on_model_call(_agent("zh"), {"messages": msgs}, handler)

        _run(main())
        # 注入落在含 text 块的那条上
        assert seen["t0"].endswith(SUFFIX)
        assert msgs[0].content[0].text == "真实问题"


    # ── 注入位贴近生成点（2026-12-25 增强：工具场景注入 tool_result 尾部）──

    def test_tool_result_str_output_gets_suffix(self):
        """工具场景：注入点=末尾 tool_result 的 output，而非远处的 user 消息。"""
        from agentscope.message import ToolCallBlock, ToolResultBlock

        mw = ThinkingLanguageMiddleware()
        seen = {}

        def make_msgs():
            return [
                Msg(name="user", content=[TextBlock(type="text", text="北京天气")], role="user"),
                Msg(name="assistant", content=[ToolCallBlock(type="tool_call", id="c1", name="weather", input="{}")], role="assistant"),
                Msg(name="assistant", content=[ToolResultBlock(type="tool_result", id="c1", name="weather", output="晴 25℃", state="success")], role="assistant"),
            ]

        msgs = make_msgs()

        async def handler():
            tr = msgs[-1].content[0]
            seen["during"] = tr.output
            return "ok"

        async def main():
            return await mw.on_model_call(_agent("zh"), {"messages": msgs}, handler)

        assert _run(main()) == "ok"
        assert seen["during"].endswith(SUFFIX)
        assert msgs[-1].content[0].output == "晴 25℃"  # 还原，不污染记忆

    def test_assistant_text_not_faked(self):
        """assistant 文本块跳过：不从尾伪造模型自己的话，回退到 user 文本。"""
        mw = ThinkingLanguageMiddleware()
        msgs = [
            Msg(name="user", content=[TextBlock(type="text", text="查天气")], role="user"),
            Msg(name="assistant", content=[TextBlock(type="text", text="我来查一下")], role="assistant"),
        ]
        seen = {}

        async def handler():
            seen["during"] = msgs[0].content[0].text
            seen["assistant_during"] = msgs[1].content[0].text
            return "ok"

        async def main():
            return await mw.on_model_call(_agent("zh"), {"messages": msgs}, handler)

        _run(main())
        assert seen["during"].endswith(SUFFIX)
        assert seen["assistant_during"] == "我来查一下"  # 未动

    # ── 参数级约束（2026-12-25 拍板：参数中加约束，不报错即可）──

    def test_param_constraints_injected_into_request(self):
        """直测 _inject_param_constraints 语义。

        注意：on_model_call 当前**不**调用它（2026-12-25 dev 实测 extra_body
        随 **kwargs 灌进 execute_chain 直接 TypeError，原生调用全挂，故停用
        调用点、保留方法）。待模型实例生成参数路径打通后重新接线。
        """
        mw = ThinkingLanguageMiddleware()
        kwargs = {}
        mw._inject_param_constraints(kwargs, "zh")
        eb = kwargs["extra_body"]
        assert eb["thinking_language"] == "zh"
        assert eb["chat_template_kwargs"]["thinking_language"] == "zh"

    def test_param_constraints_follow_language(self):
        mw = ThinkingLanguageMiddleware()
        kwargs = {}
        mw._inject_param_constraints(kwargs, "en")
        assert kwargs["extra_body"]["thinking_language"] == "en"

    def test_param_constraints_merge_existing(self):
        """已有 extra_body 字段不覆盖（setdefault 语义）。"""
        mw = ThinkingLanguageMiddleware()
        kwargs = {"extra_body": {
            "chat_template_kwargs": {"enable_thinking": True},
            "custom": 1,
        }}
        mw._inject_param_constraints(kwargs, "zh")
        eb = kwargs["extra_body"]
        assert eb["chat_template_kwargs"]["enable_thinking"] is True
        assert eb["chat_template_kwargs"]["thinking_language"] == "zh"
        assert eb["custom"] == 1

    def test_on_model_call_does_not_inject_extra_body(self):
        """回归锁：on_model_call 不得写 extra_body。

        2026-12-25 dev 实测：extra_body 随 **kwargs 灌进 execute_chain
        （签名固定为 current_model/messages/tools/tool_choice）直接
        TypeError，所有原生模型调用全挂。重新启用参数注入前必须先走
        模型实例生成参数路径，并删除本测试。
        """
        mw = ThinkingLanguageMiddleware()
        kwargs = {"messages": []}

        async def main():
            return await mw.on_model_call(
                _agent("zh"), kwargs, lambda: _aw("ok"),
            )

        _run(main())
        assert "extra_body" not in kwargs

    def test_param_constraints_never_break_call(self):
        """input_kwargs 畸形也不阻断模型调用。"""
        mw = ThinkingLanguageMiddleware()

        class Boom(dict):
            def get(self, key, default=None):
                if key in ("extra_body", "chat_template_kwargs"):
                    raise RuntimeError("boom")
                return super().get(key, default)

        async def main():
            return await mw.on_model_call(
                _agent("zh"), Boom(messages=_msgs()), lambda: _aw("still-ok"),
            )

        assert _run(main()) == "still-ok"


class TestTaskToolZhDescriptions:
    def _tools(self):
        from agentscope.tool import TaskCreate, TaskGet, TaskList, TaskUpdate

        return [TaskCreate(), TaskGet(), TaskList(), TaskUpdate()]

    def test_zh_overrides_all_four(self):
        from coapis.agents.native_agent import apply_task_tool_zh_descriptions as f

        tools = self._tools()
        n = f(tools, "zh")
        assert n == 4
        for t in tools:
            assert SUFFIX not in (t.description or "")
            # 描述为中文（含中文字符）且非原英文
            assert any("\u4e00" <= ch <= "\u9fff" for ch in t.description)

    def test_non_zh_untouched(self):
        from coapis.agents.native_agent import apply_task_tool_zh_descriptions as f

        tools = self._tools()
        before = [t.description for t in tools]
        n = f(tools, "en")
        assert n == 0
        assert [t.description for t in tools] == before

    def test_unknown_tools_ignored(self):
        from coapis.agents.native_agent import apply_task_tool_zh_descriptions as f

        class _Other:
            description = "x"

        assert f([_Other()], "zh") == 0

    def test_empty_list_safe(self):
        from coapis.agents.native_agent import apply_task_tool_zh_descriptions as f

        assert f([], "zh") == 0
        assert f(None, "zh") == 0