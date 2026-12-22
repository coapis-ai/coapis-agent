# -*- coding: utf-8 -*-
"""回归测试：compat 出站边界的 wire-dict → 原生 Msg 兜底（2026-12-23）.

实锤缺陷链（聊天全面验证探针）：
``fit_prompt_to_budget`` 按 OpenAI wire 契约返回 ``dict(m)`` rows →
压缩路径直发 2.x 原生 ``generate_structured_output`` →
``copied_messages[-1].role`` 炸 ``AttributeError: 'dict' object has no
attribute 'role'`` → 后台压缩每次触发都失败、历史永不收敛。

修复：``to_native_msg`` 在出站边界把带 role 的 wire dict 重建回原生 Msg。
"""
from __future__ import annotations

import pytest

from agentscope.message import Msg as NativeMsg, TextBlock
from coapis.compat.native_blocks import (
    NATIVE_BLOCKS_AVAILABLE,
    native_messages,
    to_native_msg,
)

pytestmark = pytest.mark.skipif(
    not NATIVE_BLOCKS_AVAILABLE,
    reason="需要 agentscope 2.x 原生块",
)


def _block_text(block) -> str:
    """块文本提取：get_content_blocks 在不同装载顺序下可能返回 dict
    或 pydantic 块对象（全量跑时有测试污染此形态），断言做形态无关。"""
    if isinstance(block, dict):
        return block.get("text", "")
    return getattr(block, "text", "")


def _wire_row(role: str = "user", text: str = "hello", **extra):
    row = {
        "name": extra.pop("name", role),
        "content": [TextBlock(type="text", text=text)],
        "role": role,
        "id": extra.pop("id", "wire-id-1"),
        "metadata": extra.pop("metadata", {}),
    }
    row.update(extra)
    return row


class TestWireDictRebuild:
    def test_dict_with_role_rebuilt_to_native_msg(self):
        out = to_native_msg(_wire_row(text="压缩内容"))
        assert isinstance(out, NativeMsg)
        assert out.role == "user"
        assert out.name == "user"
        assert out.id == "wire-id-1"
        blocks = out.get_content_blocks()
        assert blocks and _block_text(blocks[0]) == "压缩内容"

    def test_dict_str_content_wrapped_to_block(self):
        row = _wire_row()
        row["content"] = "裸字符串内容"
        out = to_native_msg(row)
        assert isinstance(out, NativeMsg)
        blocks = out.get_content_blocks()
        assert blocks and _block_text(blocks[0]) == "裸字符串内容"

    def test_dict_without_role_passes_through(self):
        row = {"foo": "bar"}
        assert to_native_msg(row) is row

    def test_dict_missing_content_tolerated(self):
        out = to_native_msg({"role": "user"})
        assert isinstance(out, NativeMsg)
        assert out.role == "user"

    def test_native_msg_untouched_identity(self):
        # content 已是原生块列表时原对象返回（零拷贝热路径）
        msg2 = NativeMsg(
            name="u", role="user",
            content=[TextBlock(type="text", text="hi")],
        )
        assert to_native_msg(msg2) is msg2

    def test_native_messages_batch_mixed(self):
        native = NativeMsg(
            name="a", role="assistant",
            content=[TextBlock(type="text", text="ok")],
        )
        out = native_messages([_wire_row(), native, _wire_row(role="assistant", name="b")])
        assert len(out) == 3
        assert all(isinstance(m, NativeMsg) for m in out)
        assert out[0].role == "user"
        assert out[1] is native
        assert out[2].name == "b"

    def test_fit_prompt_output_shape_survives(self):
        """复现缺陷现场：dict(m) 形态的 rows 过出站边界后全部可用 .role。"""
        msgs = [
            NativeMsg(
                name="system", role="system",
                content=[TextBlock(type="text", text="sys")],
            ),
            NativeMsg(
                name="u", role="user",
                content=[TextBlock(type="text", text="历史一")],
            ),
        ]
        rows = [dict(m) for m in msgs]  # fit_prompt_to_budget 的产物形态
        assert isinstance(rows[0], dict)
        out = native_messages(rows)
        # 原生 GSO 的爆点契约：copied_messages[-1].role 必须可访问
        assert out[-1].role == "user"
        assert out[0].role == "system"