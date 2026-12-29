"""轨迹文本收集去重回归（2026-12-12）

锁死的问题：dev 实测 trajectory JSONL 里 566/626 条（90%）嵌套重复，
样本为同一段 325 字符答案精确重复 3 次。

根因：agentscope v1 适配层流式推理时对**同一个 Msg 对象**每个 chunk 都
print 一次，且 msg 内容随流式累积（print(msg, last=False) 每份都是
截至当前的全量快照），最后 last=True 再发一份最终快照。runner 的
_evolution_collect_text 对每份快照都 append → 同一答案被收集 N 次。

修法：buf 从 list 改为按 msg.id 键控的 dict（upsert 最新快照，
dict 保序不丢轮次顺序）。

三条反证测试：
1. 同一 msg 三次累积快照 → buf 只剩最新（最长）一份；
2. 不同 msg → 各自保留且保序；
3. 空文本 msg 不入 buf（不把垃圾键写进轨迹）。
"""

from __future__ import annotations

from coapis.app.runner.runner import _evolution_collect_text


class _FakeMsg:
    def __init__(self, text: str, msg_id: str = "m1"):
        self._text = text
        self.id = msg_id

    def get_text_content(self) -> str:
        return self._text


def test_cumulative_snapshots_of_same_msg_dedupe_to_latest():
    buf: dict[str, str] = {}
    _evolution_collect_text(_FakeMsg("你好", "m1"), buf)
    _evolution_collect_text(_FakeMsg("你好，我是", "m1"), buf)
    _evolution_collect_text(_FakeMsg("你好，我是蜜总裁。", "m1"), buf)
    assert buf == {"m1": "你好，我是蜜总裁。"}
    assert len(buf) == 1


def test_distinct_msgs_both_kept_in_order():
    buf: dict[str, str] = {}
    _evolution_collect_text(_FakeMsg("第一段", "m1"), buf)
    _evolution_collect_text(_FakeMsg("第二段", "m2"), buf)
    assert list(buf.keys()) == ["m1", "m2"]
    assert "".join(buf.values()) == "第一段第二段"


def test_empty_text_msg_not_collected():
    buf: dict[str, str] = {}
    _evolution_collect_text(_FakeMsg("", "m1"), buf)
    assert buf == {}