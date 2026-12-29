# -*- coding: utf-8 -*-
# -*- coding: utf-8 -*-
# Copyright 2026 蜜蜂 & CoApis Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Tool message validation and sanitization utilities.

This module ensures tool_use and tool_result messages are properly
paired and ordered to prevent API errors.
"""
import json
import logging
from typing import Any

logger = logging.getLogger(__name__)


def extract_tool_ids(msg) -> tuple[set[str], set[str]]:
    """Return (tool_use_ids, tool_result_ids) found in a single message.

    Args:
        msg: A Msg object whose content may contain tool blocks.

    Returns:
        A tuple of two sets: (tool_use IDs, tool_result IDs).
    """
    uses: set[str] = set()
    results: set[str] = set()
    if isinstance(msg.content, list):
        for block in msg.content:
            if isinstance(block, dict) and block.get("id"):
                btype = block.get("type")
                if btype == "tool_use":
                    uses.add(block["id"])
                elif btype == "tool_result":
                    results.add(block["id"])
    return uses, results


def check_valid_messages(messages: list) -> bool:
    """
    Check if the messages are valid by ensuring all tool_use blocks have
    corresponding tool_result blocks.

    Args:
        messages: List of Msg objects to validate.

    Returns:
        bool: True if all tool_use IDs have matching tool_result IDs,
              False otherwise.
    """
    use_ids: set[str] = set()
    result_ids: set[str] = set()
    for msg in messages:
        u, r = extract_tool_ids(msg)
        use_ids |= u
        result_ids |= r
    return use_ids == result_ids


def _reorder_tool_results(msgs: list) -> list:
    """Move tool_result messages right after their corresponding tool_use.

    Handles duplicate tool_call_ids by consuming results FIFO.
    """
    results_by_id: dict[str, list[object]] = {}
    result_msg_ids: set[int] = set()
    for msg in msgs:
        if isinstance(msg.content, list):
            for block in msg.content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_result"
                    and block.get("id")
                ):
                    results_by_id.setdefault(block["id"], []).append(msg)
                    result_msg_ids.add(id(msg))

    consumed: dict[str, int] = {}
    reordered: list = []
    placed: set[int] = set()
    for msg in msgs:
        if id(msg) in result_msg_ids:
            continue
        reordered.append(msg)
        if not isinstance(msg.content, list):
            continue
        for block in msg.content:
            if not (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("id")
            ):
                continue
            bid = block["id"]
            candidates = results_by_id.get(bid, [])
            ci = consumed.get(bid, 0)
            if ci >= len(candidates):
                continue
            rm = candidates[ci]
            consumed[bid] = ci + 1
            if id(rm) not in placed:
                reordered.append(rm)
                placed.add(id(rm))

    return reordered


def _strip_unpaired_tool_blocks(msgs: list) -> bool:
    """块级清理孤儿 tool_use/tool_result（2.x 聚拢布局防线）。

    2.x 原生 ``append_context`` 把一轮的 text/thinking/tool_use/
    tool_result 全部聚拢进同一条 assistant 消息。旧防线
    ``_remove_unpaired_tool_messages`` 按 v1 分消息假设工作：在本条
    消息找 use、去**后续消息**找 result——聚拢布局下 result 就在同条
    消息里，后续消息（user）没有 result → 整条消息被判"未配对"删光，
    全部工具历史蒸发 → 模型看不到自己的调用 → 无限重试
    （2026-12-23 TaskCreate 死循环实锤：66 use/65 res 被清成 0）。

    本函数改为**块级**手术：全局统计 use/result id 集合，只删除
    无配对的孤儿块，消息本体、文本内容与成对工具历史全部保留。
    孤儿 use 通常是并行调用中单条 result 丢失或中断残留。

    与 ``extract_tool_ids`` 口径一致，仅识别 dict 块（调用点在
    compat 规范化之后，块均为 dict 形态）。

    Returns:
        True 若删除了至少一个孤儿块（调用方据此跳过消息级重建）。
    """
    all_uses: set[str] = set()
    all_results: set[str] = set()
    for msg in msgs:
        if not isinstance(getattr(msg, "content", None), list):
            continue
        u, r = extract_tool_ids(msg)
        all_uses |= u
        all_results |= r

    orphan_ids = (all_uses - all_results) | (all_results - all_uses)
    if not orphan_ids:
        return False

    removed = 0
    for msg in msgs:
        content = getattr(msg, "content", None)
        if not isinstance(content, list):
            continue
        kept = []
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") in ("tool_use", "tool_result")
                and block.get("id") in orphan_ids
            ):
                removed += 1
                continue
            kept.append(block)
        msg.content = kept

    logger.warning(
        "Stripped %d orphan tool block(s) (block-level, kept message "
        "bodies): orphan_ids=%d",
        removed,
        len(orphan_ids),
    )
    return removed > 0


def _remove_unpaired_tool_messages(msgs: list) -> list:
    """Remove tool_use/tool_result messages that aren't properly paired.

    Each tool_use must be immediately followed by tool_results for all
    its IDs.  Unpaired messages and orphaned results are removed.
    """
    to_remove: set[int] = set()

    i = 0
    while i < len(msgs):
        use_ids, _ = extract_tool_ids(msgs[i])
        if not use_ids:
            i += 1
            continue
        required = set(use_ids)
        j = i + 1
        result_indices: list[int] = []
        while j < len(msgs) and required:
            _, r = extract_tool_ids(msgs[j])
            if not r:
                break
            required -= r
            result_indices.append(j)
            j += 1
        if required:
            to_remove.add(i)
            to_remove.update(result_indices)
            i += 1
        else:
            i = j

    surviving_use_ids: set[str] = set()
    for idx, msg in enumerate(msgs):
        if idx not in to_remove:
            u, _ = extract_tool_ids(msg)
            surviving_use_ids |= u
    for idx, msg in enumerate(msgs):
        if idx in to_remove:
            continue
        _, r = extract_tool_ids(msg)
        if r and not r.issubset(surviving_use_ids):
            to_remove.add(idx)

    return [msg for idx, msg in enumerate(msgs) if idx not in to_remove]


def _dedup_tool_blocks(msgs: list) -> list:
    """Remove duplicate tool_use blocks (same ID) within a single message."""
    changed = False
    result: list = []
    for msg in msgs:
        if not isinstance(msg.content, list):
            result.append(msg)
            continue
        seen_ids: set[str] = set()
        new_blocks: list = []
        deduped = False
        for block in msg.content:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("id")
            ):
                if block["id"] in seen_ids:
                    deduped = True
                    continue
                seen_ids.add(block["id"])
            new_blocks.append(block)
        if deduped:
            msg.content = new_blocks
            changed = True
        result.append(msg)
    return result if changed else msgs


def _remove_invalid_tool_blocks(msgs: list) -> list:
    """Remove tool_use/tool_result blocks with invalid id/name.

    A valid tool_use block must have:
    - Non-empty, non-None id
    - Non-empty, non-None name

    A valid tool_result block must have:
    - Non-empty, non-None id

    Args:
        msgs: List of Msg objects to validate.

    Returns:
        List of Msg objects with invalid tool blocks removed.
    """
    changed = False
    result: list = []

    for msg in msgs:
        if not isinstance(msg.content, list):
            result.append(msg)
            continue

        new_blocks: list = []
        removed = False

        for block in msg.content:
            if not isinstance(block, dict):
                new_blocks.append(block)
                continue

            block_type = block.get("type")

            # Validate tool_use and tool_result blocks
            if block_type in ("tool_use", "tool_result"):
                block_id = block.get("id")
                block_name = block.get("name")

                # Check if id is valid (not None, not empty string)
                if not block_id:
                    logger.warning(
                        "Removing %s with invalid id: id=%r, name=%r",
                        block_type,
                        block_id,
                        block_name,
                    )
                    removed = True
                    continue

                # For tool_use, also check name is non-empty
                if block_type == "tool_use" and not block_name:
                    logger.warning(
                        "Removing tool_use with invalid name: id=%r, name=%r",
                        block_id,
                        block_name,
                    )
                    removed = True
                    continue

            new_blocks.append(block)

        if removed:
            msg.content = new_blocks
            changed = True

        result.append(msg)

    return result if changed else msgs


def _repair_empty_tool_inputs(
    msgs: list,
) -> list:
    """Repair tool_use blocks with empty input but valid raw_input.

    This fixes a bug in AgentScope 1.0.16dev where stream_tool_parsing
    may fail to parse arguments correctly, leaving input={} while
    raw_input contains valid JSON.

    Args:
        msgs: List of Msg objects to repair.

    Returns:
        List of Msg objects with repaired tool_use blocks.
    """
    # pylint: disable=too-many-nested-blocks
    changed = False
    result: list = []

    for msg in msgs:
        if not isinstance(msg.content, list):
            result.append(msg)
            continue

        new_blocks: list = []
        repaired = False

        for block in msg.content:
            if not isinstance(block, dict):
                new_blocks.append(block)
                continue

            # Check if this is a tool_use with empty input but valid raw_input
            if block.get("type") == "tool_use":
                input_field = block.get("input", {})
                raw_input = block.get("raw_input", "")

                # If input is empty but raw_input has content, try to parse
                if not input_field and raw_input and raw_input != "{}":
                    try:
                        parsed = json.loads(raw_input)
                        if isinstance(parsed, dict) and parsed:
                            # Success! Update the input field
                            block["input"] = parsed
                            repaired = True
                            logger.info(
                                "Repaired tool_use input from raw_input: "
                                "id=%s, name=%s, keys=%s",
                                block.get("id"),
                                block.get("name"),
                                list(parsed.keys()),
                            )
                    except (json.JSONDecodeError, TypeError) as e:
                        logger.warning(
                            "Failed to repair tool_use input from raw_input: "
                            "id=%s, name=%s, error=%s",
                            block.get("id"),
                            block.get("name"),
                            e,
                        )

            new_blocks.append(block)

        if repaired:
            msg.content = new_blocks
            changed = True

        result.append(msg)

    return result if changed else msgs


def _sanitize_tool_messages(msgs: list) -> list:
    """Ensure tool_use/tool_result messages are properly paired and ordered.

    Returns the original list unchanged if no fix is needed.
    """
    # First, repair tool_use blocks with empty input but valid raw_input
    msgs = _repair_empty_tool_inputs(msgs)
    # Then, remove invalid tool blocks (empty id, None name, etc.)
    msgs = _remove_invalid_tool_blocks(msgs)
    # Finally, remove duplicate tool blocks
    msgs = _dedup_tool_blocks(msgs)

    pending: dict[str, int] = {}
    needs_fix = False
    for msg in msgs:
        msg_uses, msg_results = extract_tool_ids(msg)
        # 先记账本消息的 use 再查 result（W2.3 修复，2026-12-22 实锤）：
        # 2.x 原生历史把 tool_result 与 tool_call 放在**同一条** assistant
        # 消息里；旧序先查 result 会把同条消息内的合法配对误判为"孤儿
        # result"，触发 _remove_unpaired_tool_messages 把整轮（含文本与
        # 工具调用）删光——模型看不到自己的工具调用与结果，死循环重试。
        # v1 分消息布局不受影响：result 所在消息自身无 use，记账先后
        # 无差别；跨消息的孤儿调用仍由末尾 pending 检查兜住。
        for uid in msg_uses:
            pending[uid] = pending.get(uid, 0) + 1
        for rid in msg_results:
            if pending.get(rid, 0) <= 0:
                needs_fix = True
                break
            pending[rid] -= 1
            if pending[rid] == 0:
                del pending[rid]
        if needs_fix:
            break
        if pending and not msg_results and not msg_uses:
            needs_fix = True
            break
    if not needs_fix and not pending:
        return msgs

    # 块级清理优先（2026-12-23 死循环断根）：孤儿 use/result 只删块、
    # 保留消息与成对历史；聚合布局下绝不再升级成消息级全删——
    # _remove_unpaired_tool_messages 不认同条消息内的配对，会把整条
    # 聚拢消息判死，全部工具历史蒸发（实锤见 _strip_unpaired_tool_blocks）。
    if _strip_unpaired_tool_blocks(msgs):
        return msgs

    logger.debug("Sanitizing tool messages: fixing order/pairing issues")
    return _remove_unpaired_tool_messages(_reorder_tool_results(msgs))


def _truncate_text(text: str, max_length: int) -> str:
    """Truncate text to max length, keeping head and tail portions.

    Args:
        text: The text to truncate
        max_length: Maximum allowed length

    Returns:
        Truncated text with middle replaced by [...truncated...]
    """
    text = str(text) if text else ""
    if not text:
        return text

    if len(text) <= max_length:
        return text

    half_length = max_length // 2
    truncated_chars = len(text) - max_length
    logger.info(
        "Text truncated: original %d chars, kept head %d + tail %d, "
        "removed %d chars.",
        len(text),
        half_length,
        half_length,
        truncated_chars,
    )
    return (
        f"{text[:half_length]}\n\n[...truncated {truncated_chars} "
        f"chars...]\n\n{text[-half_length:]}"
    )


# ---------------------------------------------------------------------------
# Interrupt closure (B2 · 中断收口)
# ---------------------------------------------------------------------------

#: Reason codes recognised by :func:`close_dangling_tool_calls`.  They are
#: literal strings stored in the transcript and read by the frontend, so
#: renaming one breaks old sessions.
INTERRUPT_REASONS: dict[str, str] = {
    "user_cancel": "已中断：用户停止",
    "timeout": "已中断：超时",
    "budget": "已中断：额度/预算耗尽",
}


def find_dangling_tool_calls(messages: Any) -> list[dict[str, str]]:
    """Return ``[{"id": …, "name": …}]`` for tool calls with no result.

    Pairing is computed over the whole conversation, exactly like
    :func:`_remove_unpaired_tool_messages`: a tool result that landed in a
    later message closes an earlier call, so scanning only the last turn
    would close calls that were already answered.
    """
    msgs = getattr(messages, "content", None)
    if msgs is None:
        msgs = messages
    msgs = msgs if isinstance(msgs, (list, tuple)) else []

    all_uses: list[dict[str, str]] = []
    all_results: set[str] = set()
    for msg in msgs:
        uses, results = extract_tool_ids(msg)
        all_results |= results
        content = getattr(msg, "content", None)
        if not isinstance(content, list):
            continue
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("id")
            ):
                all_uses.append(
                    {
                        "id": str(block["id"]),
                        "name": str(block.get("name") or ""),
                    },
                )

    seen: set[str] = set()
    dangling: list[dict[str, str]] = []
    for use in all_uses:
        if use["id"] in all_results or use["id"] in seen:
            continue
        seen.add(use["id"])
        dangling.append(use)
    return dangling


def close_dangling_tool_calls(
    messages: Any,
    *,
    reason: str = "user_cancel",
) -> list[Any]:
    """Build the terminal messages that close unanswered tool calls.

    A cancelled turn leaves the assistant message holding ``tool_use`` blocks
    whose ``tool_result`` never arrived.  The next request then fails
    vendor-side validation — the pairing is checked by the API, which is why
    a session stopped once kept erroring — and the tool card spins forever in
    the UI.  This returns one ``system`` message carrying a terminal
    ``tool_result`` for each dangling call, shaped like the denial path in
    ``tool_guard_mixin`` so the history renderer and the model both recognise
    the block.

    Returns the messages to append (empty list when nothing is dangling).
    """
    from coapis.compat import Msg, ToolResultBlock

    dangling = find_dangling_tool_calls(messages)
    if not dangling:
        return []

    text = INTERRUPT_REASONS.get(reason) or f"已中断：{reason}"
    blocks = [
        ToolResultBlock(
            type="tool_result",
            id=use["id"],
            name=use["name"],
            output=[{"type": "text", "text": text}],
        )
        for use in dangling
    ]
    msg = Msg(
        name="system",
        content=blocks,
        role="system",
        metadata={"interrupted": True, "cancellation_reason": reason},
    )
    return [msg]
