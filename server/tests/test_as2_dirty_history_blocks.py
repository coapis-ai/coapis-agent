"""契约：脏历史（content 混裸字符串）不得打断聊天主链。

实测背景（2026-12-02 dev, agentscope 2.0.12）：旧版本落库的历史消息复原后
``content`` 里含裸字符串。v2 原生 ``Msg.get_content_blocks("tool_result")`` 在
推导块类型时对 str 取 ``.type``，抛 ``AttributeError``；v1 内核的记忆压缩阶段
正好调它，于是整轮聊天冒成 ``MODEL_EXECUTION_FAILED``，前端只剩一个空气泡。

compat 的尺子必须免疫这种历史，且 v1 内核不许再直接调用原生方法。
（B7 单轨后原生轨尺子默认卸场：脏历史免疫由 iter_blocks 的
  _norm_str_blocks 保底，装/卸两态均不丢块；原「原生方法直读
  不崩」测试随双轨退役删除，回归意图由下方 iter_blocks 测试承接。）
"""
import pathlib

import pytest

from agentscope.message import Msg as NativeMsg  # 故意用原生类复现问题

from coapis.compat.agentscope_v2 import block_type, iter_blocks
from coapis.compat._v1_impl.v1_react_agent import _blocks_by_type
from coapis.compat.msg import V2

DIRTY = ["旧版本存下来的纯文本内容",
         {"type": "tool_result", "id": "t1", "name": "execute_shell_command",
          "output": "ok"}]


def _mk(content, role="assistant"):
    """造一条"从持久层复原、没走校验"的消息 —— 真实脏历史就是这样进来的。

    v2 的 Msg 是 pydantic 模型，正常构造会拒收混合 content；历史数据是
    直接复原出来的，所以这里用 model_construct 还原同一形态。
    """
    if hasattr(NativeMsg, "model_construct"):
        return NativeMsg.model_construct(
            name="assistant", content=content, role=role)
    return NativeMsg(name="assistant", content=content, role=role)


@pytest.mark.skipif(not V2, reason="脏块净化只在 agentscope 2.x 适配层生效")
def test_ruler_never_loses_dirty_blocks():
    """尺子允许补字段，但不允许丢块（2026-12-04 实测修订）。

    原断言是"原样返回、一个字节都不动"。可净化层必须给 tool_result 补齐
    native 强制要求的 tool_use_id 等字段，否则模型调用直接 400，所以"不补
    字段"守不住。真正的底线是不丢内容：v1 遗留的裸字符串正文要升成 text
    block 留住，工具块的原字段要原样在。
    """
    blocks = iter_blocks(_mk(DIRTY))
    assert [b.get("type") for b in blocks] == ["text", "tool_result"]
    assert blocks[0]["text"] == "旧版本存下来的纯文本内容"
    tool_block = blocks[1]
    for key, value in DIRTY[1].items():
        assert tool_block[key] == value



def test_ruler_survives_pure_string_content():
    msg = _mk("只有一句话", role="user")
    # 两版本必须给出同一个答案：v1 归一成 text block，尺子不许把它拆成单字。
    assert iter_blocks(msg) == [{"type": "text", "text": "只有一句话"}]
    assert len(_blocks_by_type(msg, "text")) == 1
    assert _blocks_by_type(msg, "tool_result") == []
    assert _blocks_by_type(msg, "tool_use") == []


def test_ruler_keeps_working_on_clean_blocks():
    clean = [{"type": "tool_use", "id": "u1", "name": "x", "input": {}},
             {"type": "text", "text": "hi"}]
    msg = _mk(clean)
    assert len(_blocks_by_type(msg, "tool_use")) == 1
    assert len(_blocks_by_type(msg, "text")) == 1


def test_v1_kernel_never_calls_the_native_method():
    """用 AST 判定：内核代码里不许再出现 obj.get_content_blocks(...) 调用。"""
    import ast

    src = (
        pathlib.Path(__file__).resolve().parents[1]
        / "coapis" / "compat" / "_v1_impl" / "v1_react_agent.py"
    )
    tree = ast.parse(src.read_text(encoding="utf-8"))
    bad = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get_content_blocks"
    ]
    assert bad == [], f"v1 内核仍在直接调原生 get_content_blocks，行号 {bad}"
