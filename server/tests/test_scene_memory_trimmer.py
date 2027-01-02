"""场景共享记忆容量修剪器：轮头是元数据，修剪不许吞掉它。

回归 2027-01-01 场景共享记忆审核定案里的「修剪器元数据销毁缺陷」。

旧解析器只保留第一个 ``- `` 条目块之前的行，因此其后每一个
``### <时间戳>`` 轮头（连同轮间空行）都被静默丢弃：修剪后的场景文件
退化成没有日期的扁平 bullet 列表，"何时学到这条经验"的元数据全失，
注入进系统提示的文本也同时失去时间上下文。

被测方法是 ``DualLayerEvolutionEngine._trim_to_capacity``——它不引用
``self``，是纯文件系统操作，所以这里直接按单元调它，不绕 ``evolve``
那条要 LLM 的重路径。
"""

from __future__ import annotations

import sys
from pathlib import Path

SERVER_ROOT = Path(__file__).resolve().parents[1]
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from coapis.evolution.dual_layer_evolution import (  # noqa: E402
    SCENE_MEMORY_MAX_TOKENS,
    DualLayerEvolutionEngine,
)
from coapis.evolution.memory_capacity import estimate_tokens  # noqa: E402

# 每条约 400 个汉字 ≈ 600 token，12 条 ≈ 7200 token，稳稳超过 4000 上限。
_ENTRY_CHARS = 400

ROUNDS = [
    ("2026-12-01 00:00", [1, 2, 3, 4]),
    ("2026-12-02 00:00", [5, 6, 7, 8]),
    ("2026-12-03 00:00", [9, 10, 11, 12]),
]


def _entry(idx: int) -> str:
    return f"条目{idx}：" + "内" * _ENTRY_CHARS


def _round_block(ts: str, idxs: list[int]) -> str:
    lines = [f"### {ts}", ""]
    for i in idxs:
        lines.append(f"- {_entry(i)}")
        lines.append("  - 来源: session-x")
        lines.append("  - 置信度: 0.70")
        lines.append("")
    return "\n".join(lines)


def _scene_file(rounds: list[tuple[str, list[int]]]) -> str:
    head = "# 场景共享记忆\n\n---\n\n## 进化记录\n\n"
    return head + "\n".join(_round_block(ts, idxs) for ts, idxs in rounds)


def _write_scene(tmp_path: Path, text: str) -> Path:
    d = tmp_path / "scene-x"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "MEMORY.md"
    f.write_text(text, encoding="utf-8")
    return f


def _trim(tmp_path: Path, f: Path) -> bool:
    engine = DualLayerEvolutionEngine(tmp_path / "data")
    return engine._trim_to_capacity(f, "scene-x")


def test_fixture_exceeds_ceiling(tmp_path):
    """夹具自身必须先越界，否则后面几条测的是空转。"""
    f = _write_scene(tmp_path, _scene_file(ROUNDS))
    assert estimate_tokens(f.read_text(encoding="utf-8")) > SCENE_MEMORY_MAX_TOKENS


def test_trim_keeps_round_headers(tmp_path):
    f = _write_scene(tmp_path, _scene_file(ROUNDS))
    assert _trim(tmp_path, f) is True
    out = f.read_text(encoding="utf-8")
    assert estimate_tokens(out) <= SCENE_MEMORY_MAX_TOKENS
    assert "## 进化记录" in out, "文件头被吞了"
    headers = [ln for ln in out.splitlines() if ln.startswith("### ")]
    assert headers, "所有轮头都被修剪器吞掉了（缺陷复发）"
    assert any("2026-12-03" in h for h in headers), "最新一轮的轮头必须活下来"


def test_trim_drops_oldest_entries_only(tmp_path):
    f = _write_scene(tmp_path, _scene_file(ROUNDS))
    _trim(tmp_path, f)
    out = f.read_text(encoding="utf-8")
    assert "条目1：" not in out, "最旧条目应被丢弃"
    assert "条目12：" in out, "最新条目必须保留"


def test_trim_leaves_no_dangling_round_header(tmp_path):
    """轮的头被丢了，轮本身也不能留——不许出现光有日期没有条目的轮。"""
    f = _write_scene(tmp_path, _scene_file(ROUNDS))
    _trim(tmp_path, f)
    lines = f.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        if line.startswith("### "):
            nxt = next((ln for ln in lines[i + 1:] if ln.strip()), "")
            assert nxt.startswith("- "), f"轮头 {line} 下面没有条目（悬挂）"


def test_trim_under_limit_is_noop(tmp_path):
    text = _scene_file([("2026-12-01 00:00", [1])])
    f = _write_scene(tmp_path, text)
    assert _trim(tmp_path, f) is False
    assert f.read_text(encoding="utf-8") == text, "没越界就不该动文件"


def test_trim_saves_backup_before_touching_file(tmp_path):
    f = _write_scene(tmp_path, _scene_file(ROUNDS))
    _trim(tmp_path, f)
    versions = list((tmp_path / "scene-x" / ".memory_versions").glob("*"))
    assert versions, "修剪是破坏性操作，必须先落备份"


def test_trimmed_output_is_still_injectable(tmp_path):
    """修剪后的文件必须还能被 FP-6 的装箱器吃掉，否则死区换个形式复发。"""
    from coapis.foundation.memory_injector import pack_scene_within_budget

    f = _write_scene(tmp_path, _scene_file(ROUNDS))
    _trim(tmp_path, f)
    out = f.read_text(encoding="utf-8")
    block, selected, total, _full = pack_scene_within_budget(
        out, SCENE_MEMORY_MAX_TOKENS, estimate_tokens,
    )
    assert block, "修剪后的共享记忆一条都注入不进去"
    assert 0 < selected <= total