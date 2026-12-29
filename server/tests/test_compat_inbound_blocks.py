"""入站块归一（agentscope 2.x → 内部 v1 形态）回归测试。

锁死本轮真流量实锤的三个缺陷：
1. ``msg.content = <原生 2.x 块>`` 绕过 ``__init__`` 的归一，导致
   ``json.dumps(block)`` 崩掉整轮对话（v1_agent_base._print_last_block）。
2. 2.x 的 ``tool_call`` 未被改名成内部主链认的 ``tool_use``，工具永不执行。
3. 2.x 把 Image/Audio/Video 合并成 ``DataBlock``，不还原则多模态不显示。
"""
import json

import pytest

from coapis.compat.msg import Msg, normalize_content

agentscope_msg = pytest.importorskip("agentscope.message")
ToolCallBlock = getattr(agentscope_msg, "ToolCallBlock", None)
ToolResultBlock = getattr(agentscope_msg, "ToolResultBlock", None)
TextBlock = agentscope_msg.TextBlock
DataBlock = getattr(agentscope_msg, "DataBlock", None)
URLSource = getattr(agentscope_msg, "URLSource", None)

if ToolCallBlock is None or DataBlock is None:
    # 1.x 没有 tool_call / DataBlock 这两个块类型，本文件只描述 2.x 入站形态。
    pytest.skip(
        "agentscope 1.x 无 tool_call / DataBlock 块，跳过 2.x 入站归一测试",
        allow_module_level=True,
    )


def _tool_call_block():
    return ToolCallBlock(
        id="call_1",
        name="get_current_time",
        input='{"city": "Shanghai"}',
    )


def _data_block(media_type):
    if URLSource is not None:
        return DataBlock(
            type="data",
            source=URLSource(
                type="url",
                url="https://example.com/a.bin",
                media_type=media_type,
            ),
        )
    return DataBlock(
        type="data",
        source={"type": "url", "url": "https://example.com/a.bin",
                "media_type": media_type},
    )


class TestToolCallAlias:
    def test_tool_call_renamed_to_tool_use(self):
        blocks = normalize_content([_tool_call_block()])
        assert blocks[0]["type"] == "tool_use"
        assert blocks[0]["name"] == "get_current_time"

    def test_input_decoded_to_dict(self):
        blocks = normalize_content([_tool_call_block()])
        assert blocks[0]["input"] == {"city": "Shanghai"}

    def test_broken_streaming_json_does_not_crash(self):
        # 流式分片是残缺 JSON：不许抛异常，也不许留下会让主链
        # block["input"].get(...) 崩掉的形态。
        block = ToolCallBlock(id="c2", name="t", input='{"a": ')
        blocks = normalize_content([block])
        assert isinstance(blocks[0]["input"], dict)

    def test_msg_reports_tool_use(self):
        msg = Msg("assistant", [_tool_call_block()], "assistant")
        assert msg.has_content_blocks("tool_use")
        blocks = msg.get_content_blocks("tool_use")
        assert blocks and blocks[0]["name"] == "get_current_time"


class TestContentAssignmentIsNormalized:
    """``msg.content = ...`` 必须和构造期一样过尺子（本轮真凶）。"""

    def test_assignment_normalized(self):
        msg = Msg("assistant", "hi", "assistant")
        msg.content = [_tool_call_block()]
        assert msg.content[0]["type"] == "tool_use"
        assert msg.has_content_blocks("tool_use")

    def test_assignment_is_json_serializable(self):
        # 旧行为：content 里躺着 pydantic ToolCallBlock，
        # v1_agent_base._print_last_block 的 json.dumps 当场崩。
        msg = Msg("assistant", "hi", "assistant")
        msg.content = [_tool_call_block(), TextBlock(type="text", text="x")]
        dumped = json.dumps(msg.content, ensure_ascii=False)
        assert "tool_use" in dumped

    def test_plain_string_content_still_works(self):
        msg = Msg("assistant", "hello", "assistant")
        msg.content = "changed"
        assert msg.get_text_content() == "changed"


class TestDataBlockMediaRestore:
    @pytest.mark.parametrize(
        "media_type,expected",
        [("image/png", "image"), ("audio/mpeg", "audio"),
         ("video/mp4", "video")],
    )
    def test_data_restored_to_v1_media_kind(self, media_type, expected):
        blocks = normalize_content([_data_block(media_type)])
        assert blocks[0]["type"] == expected
        assert blocks[0]["native_type"] == "data"
        assert blocks[0]["media_type"] == media_type
        assert blocks[0]["url"] == "https://example.com/a.bin"

    def test_nested_output_normalized(self):
        block = ToolResultBlock(
            type="tool_result",
            id="call_1",
            name="view_image",
            output=[_data_block("image/png")],
        )
        blocks = normalize_content([block])
        output = blocks[0]["output"]
        assert output[0]["type"] == "image"

    def test_string_output_untouched(self):
        block = ToolResultBlock(
            type="tool_result",
            id="call_2",
            name="shell",
            output="ok",
        )
        blocks = normalize_content([block])
        assert blocks[0]["output"] == "ok"
