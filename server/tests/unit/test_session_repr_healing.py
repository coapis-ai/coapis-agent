"""读侧净化：2.x pydantic 块被 ``str()`` 后误存为正文的会话记录必须自愈。

agentscope 2.x 的 block 是 pydantic 模型，不是 dict；任何 1.x 时代残留的
``str(content)`` 兜底都会把对象 repr 当成正文写进 message.content。
后果有两层：UI 原样打印这串 repr，模型则把它读成"上一轮记录是个对象"。
"""

from coapis.app.runner.session import _sanitize_repr_content, _unwrap_repr_text

# 从 dev 真实落盘文件里取的原样样本（workspaces/admin/sessions/admin_75982cb1*）
POLLUTED = (
    "name='user' content=[TextBlock(type='text', text='今天有哪些热点', "
    "id='call_2b11', created_at='2026-12-03T15:02:17.000000Z', "
    "finished_at=None)] role='user' id='msg_00e7663c' metadata={}"
)


def _state(msg: dict) -> dict:
    return {"agent": {"memory": {"content": [[msg]]}}}


def test_unwrap_recovers_plain_text_from_msg_repr():
    assert _unwrap_repr_text(POLLUTED) == "今天有哪些热点"


def test_plain_text_is_left_alone():
    assert _unwrap_repr_text("今天天气不错") is None


def test_empty_and_none_inputs_are_left_alone():
    assert _unwrap_repr_text("") is None
    assert _unwrap_repr_text("   ") is None


def test_prose_mentioning_block_class_is_not_healed():
    # 讨论代码时正常会写出 TextBlock( 字样，不能被误伤
    assert _unwrap_repr_text("请把 TextBlock(text='x') 换成 dict") is None


def test_sanitize_promotes_polluted_content_to_text_block():
    state = _state({"role": "assistant", "name": "assistant", "content": POLLUTED})
    _sanitize_repr_content(state)
    msg = state["agent"]["memory"]["content"][0][0]
    assert msg["content"] == [{"type": "text", "text": "今天有哪些热点"}]


def test_sanitize_heals_polluted_text_inside_block():
    state = _state({
        "role": "assistant",
        "content": [{"type": "text", "text": POLLUTED}],
    })
    _sanitize_repr_content(state)
    assert state["agent"]["memory"]["content"][0][0]["content"][0]["text"] == "今天有哪些热点"


def test_sanitize_leaves_healthy_content_untouched():
    healthy = [{"type": "text", "text": "正常消息"}]
    state = _state({"role": "user", "content": healthy})
    _sanitize_repr_content(state)
    assert state["agent"]["memory"]["content"][0][0]["content"] == healthy


def test_sanitize_tolerates_non_list_content_and_missing_keys():
    state = {"agent": {"memory": {"content": "not-a-list"}}}
    assert _sanitize_repr_content(state) is state
    assert _sanitize_repr_content({}) == {}
