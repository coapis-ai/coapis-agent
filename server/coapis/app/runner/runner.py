# -*- coding: utf-8 -*-
# pylint: disable=unused-argument too-many-branches too-many-statements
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

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections import OrderedDict
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncGenerator, Coroutine

import frontmatter as fm
from coapis.compat import Msg, TextBlock
from coapis.compat import is_msg
from coapis.compat.runtime_blocks import to_runtime_blocks
from coapis.app.runner.base import CoApisRunner
from coapis.compat.runtime_schemas import AgentRequest, Message
from coapis.app.runner.reasoning_guard import ReasoningCompletionGuard
from coapis.compat.runtime_exceptions import (
    AgentException,
    AppBaseException,
)
from dotenv import load_dotenv

from .command_dispatch import (
    _get_last_user_text,
    _is_command,
    run_command_path,
)
from .query_error_dump import write_query_error_dump
from .mission_dispatch import (
    maybe_handle_mission_command,
    detect_active_mission_phase,
)
from .session import SafeJSONSession
from .utils import build_env_context
from ..channels.schema import DEFAULT_CHANNEL
from ...agents import CoApisAgent  # B7 单轨：loader 恒解析原生 CoApisAgentNative
from ...exceptions import convert_model_exception
from ...agents.utils.file_handling import (
    read_text_file_with_encoding_fallback,
)
from ...config.config import load_agent_config
from ...constant import WORKING_DIR

if TYPE_CHECKING:
    from ...agents.memory import BaseMemoryManager
    from ...agents.context import BaseContextManager

logger = logging.getLogger(__name__)


def _reasoning_completed_event(msg_id: str) -> Message:
    """构造一条只翻状态、不带 content 的 reasoning completed 事件。

    供 ``ReasoningCompletionGuard`` 的悬空收尾使用（见 reasoning_guard 模块
    注释）。前端 ``Builder.handleMessage`` 在 ``data.content`` 为空时会回填
    已累积的 ``existingContent``（Object.assign 后保留旧 content），因此无需
    重发文本，思考内容不会丢。
    """
    m = Message(
        id=msg_id,
        object="message",
        type="reasoning",
        role="assistant",
    )
    m.completed()
    return m

# ── chat state epoch bookkeeping ───────────────────────────────────────────
# * ``_CHAT_STATE_EPOCH`` -- how many times this chat's state has been written.
#   Persistence uses it to detect a stale write: if the user sent another
#   message after this turn's state was captured, the older write is dropped
#   instead of rolling the newer turn back.
_CHAT_STATE_EPOCH: dict[str, int] = {}

# 知识库引用（citations）上下文：query_handler 内 enrich_chat_context 钩子
# 收集到的引用列表，经 ContextVar 传给外层 stream_query，最终挂到响应事件
# metadata.kb_citations，供前端展示。同一请求在同一任务内流转，ContextVar 安全。
_enrich_citations_ctx: ContextVar[list] = ContextVar("enrich_citations", default=[])


#: 每个会话"当前轮"的轮号（v26 · F5，拍板 D5）。
#:
#: 为什么是模块字典而不是 ContextVar：采集器侧写台账、runner 侧读台账**不在
#: 同一个 asyncio 上下文**里（ContextVar 跨侧恒空——上面 B2 的注释就是这次
#: 实测的结论）。轮号要跨侧可见，字典 + chat_id 作键是最笨也最稳的办法：
#: 同一会话同一时刻只跑一轮，键天然唯一。容量 FIFO 封顶，防无界增长。
_TURN_ID_BY_CHAT: "OrderedDict[str, str]" = OrderedDict()
_TURN_ID_CACHE_MAX = 512


def _normalize_selected_files(selected_files: Any) -> list:
    """把 selected_files 归一化成 [{"type", "name", "path"}, ...] 形态。

    前端真实形态是 [{"type": "file"|"folder", "name": ..., "path": ...}]，
    但外部 API / 异常客户端可能传字符串列表（如 ["files/x.xlsx"]）甚至单个
    字符串。下游 dir_refs/file_refs 一律对元素调 f.get(...)，字符串元素会
    AttributeError 炸掉整条会话（2026-12-09 实锤）。本函数把字符串元素
    归一成同形态；非 str/dict 元素丢弃并告警，绝不让坏元素炸会话。
    """
    if isinstance(selected_files, str):
        selected_files = [selected_files]
    if not isinstance(selected_files, list):
        return []
    normalized: list = []
    for item in selected_files:
        if isinstance(item, dict):
            normalized.append(item)
        elif isinstance(item, str) and item.strip():
            rel = item.strip().strip("/")
            normalized.append(
                {"type": "file", "name": rel.rsplit("/", 1)[-1], "path": rel}
            )
        else:
            logger.warning(f"selected_files 元素非字符串/字典，已丢弃: {item!r}")
    return normalized


def _remember_turn_id(chat_id: str, turn_id: str) -> None:
    """记录会话当前轮号（FIFO 封顶）。"""
    key = str(chat_id or "")
    if not key:
        return
    _TURN_ID_BY_CHAT[key] = str(turn_id or "")
    _TURN_ID_BY_CHAT.move_to_end(key)
    while len(_TURN_ID_BY_CHAT) > _TURN_ID_CACHE_MAX:
        _TURN_ID_BY_CHAT.popitem(last=False)


def _current_turn_id(chat_id: str) -> str:
    """会话当前轮号；查不到返回空串（本轮面退化为会话面口径，不猜）。"""
    return _TURN_ID_BY_CHAT.get(str(chat_id or ""), "")


def _begin_turn_resources(chat_id: str, username: str) -> str:
    """Start the per-turn resource collector (会话引用与产出资源 · B1).

    Fire-and-forget: a broken collector must never break the reply.

    返回本轮轮号（采集不可用时为 ""）。v26 · F5：轮号在这里生成，采集器写
    台账引用时带上它，收尾读台账时按它筛——"本轮产出"从此只看本轮触及的
    资源，不再把整个会话的历史行当本轮。
    """
    turn_id = uuid.uuid4().hex[:16]
    _remember_turn_id(chat_id, turn_id)
    try:
        # 同一条 ContextVar 链（chat_id 实测跨得过去）：文件钩子
        # （agents/tools/file_io → file_ledger.record_file_event）写台账引用时
        # 也要带轮号——它是 write_file/edit_file 入账的**主路径**。
        from ...config.session_context import set_current_turn_id

        set_current_turn_id(turn_id)
    except Exception:
        logger.debug("turn id context not set", exc_info=True)
    try:
        from ...agents.context.reference_collector import begin_turn

        begin_turn(chat_id=chat_id, username=username, turn_id=turn_id)
    except Exception:
        logger.debug("turn resource collector not started", exc_info=True)
    return turn_id


def _take_turn_resources() -> list:
    try:
        from ...agents.context.reference_collector import take_turn_resources

        return take_turn_resources()
    except Exception:
        return []


def _session_backfill_resources(chat_id: str, username: str) -> None:
    """会话收尾补扫（v20 · W4）：补登本轮生成但未登记的资源。

    技能脚本 / MCP / shell 生成的文件走不到采集钩子（v17 实测 64% 引用
    隐形）。补扫只登记新文件、带 25s 去抖与 200 文件上限，任何异常都
    吞掉——资源条是锦上添花，completed 事件是刚需。同步版给 await 位点
    （to_thread 里跑），生成器位点用 _session_backfill_resources_task。
    """
    try:
        if not chat_id or not username:
            return
        from ...foundation.resource_ledger import get_resource_ledger

        get_resource_ledger().backfill_chat_session(
            chat_id=chat_id, username=username
        )
    except Exception:
        logger.debug("session backfill skipped", exc_info=True)


async def _session_backfill_resources_task(chat_id: str, username: str) -> None:
    """v28 · 会话后台补扫——把同步扫描丢进线程池。

    原实现在这个协程里 ``asyncio.create_task`` 调用**它自己**：真正的
    ``_session_backfill_resources`` 一次都没跑过（脚本/MCP 生成的文件因此
    永不登记），而任务链自我投递、永不停歇，空转刷事件循环。
    """
    try:
        import asyncio

        await asyncio.to_thread(_session_backfill_resources, chat_id, username)
    except Exception:
        # 补齐失败只影响下一轮的会话面，不能把异常抛回本轮主链
        logger.exception("chat %s session 资源后台补齐失败（不影响本轮消息）", chat_id)


def _turn_resources_from_ledger(chat_id: str, username: str) -> list:
    """完成事件里的资源清单改从台账取（B2 兜底）。

    采集器把本轮条目也塞进 ContextVar，但采集发生在 agent 侧、事件在
    Runner 侧，两侧不保证同一个 asyncio 上下文 —— ContextVar 传过去是
    碰运气（实测恒空，资源条刷新后拿不到实时清单）。台账是权威源，
    采集写入是同步的，按 chat_id 查一定拿得到；形状与 completed 事件
    的 ``resources`` 保持一致。
    """
    if not chat_id:
        return []
    try:
        from ...foundation.resource_ledger import get_resource_ledger

        rl = get_resource_ledger()
        rows = rl.list_resources_for_chat(
            owner_scope="user",
            owner_id=username or "",
            chat_id=chat_id,
            limit=60,
            offset=0,
            # v26 · F5（拍板 D5）：**本轮面按轮筛**。旧实现按 chat 查=该会话
            # 全部历史行——本轮面板里混着前几轮的文件、已被后续轮改写的
            # 文件、补扫挂进来的历史文件（实测 dev 一个会话 122 行里本轮
            # 真产出只有 4 个）。轮号查不到时退回会话口径，不猜轮号。
            turn_id=_current_turn_id(chat_id),
        )
    except Exception:
        logger.debug("turn resources skipped for chat %s", chat_id[:16], exc_info=True)
        return []

    items = []
    for row in rows:
        kind = str(row.get("kind") or "")
        # 前端按首段分桶决定预览/下载走哪个分类，口径必须与
        # /chats/{id}/resources 完全一致。
        path = str(row.get("path") or "")
        if kind == "file":
            try:
                from ...constant import WORKSPACES_DIR
                from ...foundation.resource_ledger import workspace_relative_path
                from pathlib import Path

                path = workspace_relative_path(
                    path,
                    Path(WORKSPACES_DIR) / str(row.get("owner_id") or username),
                )
            except Exception:  # pragma: no cover - defensive
                pass
        items.append(
            {
                "kind": kind,
                "path": path,
                "title": row.get("title")
                or (path.rsplit("/", 1)[-1] if kind == "file" else path),
                "role": str(row.get("role") or "reference"),
            }
        )
    return items





# ------------------------------------------------------------------
# Evolution Engine Helpers (used in query_handler)
# ------------------------------------------------------------------
def _collector_item_to_row(item: Any) -> dict:
    """v29 · P0 词汇归一：采集器条目 → 台账/前端同口径的行。

    采集器吐的 ``ref`` 是工作区相对路径（``files/x.pdf``），但前端
    ``roundItems`` 按 ``path || url || source`` 取路径——缺 ``path`` 就落到
    ``source``（工具名 ``doc_reader``）→ 预览/下载坏链；去重尺子
    ``_resource_match_key`` 也只认 ``path/url`` → 同一文件双显（实测
    11:25 会话「文件采购需求.pdf」同文件两条）。合流出口统一归一成
    ``path``，一处修、前后端同时受益。原 ``ref`` 字段保留不删。
    """
    if not isinstance(item, dict):
        return item
    if str(item.get("path") or "").strip():
        return item
    ref = str(item.get("ref") or "").strip()
    if not ref:
        return item
    row = dict(item)
    row["path"] = ref
    return row


def _finalize_turn_resources(
    chat_id: str,
    username: str,
    chat_owner_id: str = "",
) -> list:
    """v28 · 方案A（小蜜蜂 2026-11-19 拍板）：本轮资源只留一把尺子。

    四个落点原先一律写成 ``台账 or 采集器``——台账取到东西就把采集器整份丢掉，
    台账取空又整份改用采集器。本轮卡片因此常「只剩引用组」：write_file /
    edit_file 的产出只入台账、不入采集器，台账这一头只要取空（归属或轮号任一
    端对不上），产出组就整组蒸发，而引用组恰好从采集器补上，看上去像「只显
    引用不显产出」。

    这里做三件事：

    1. **归属同一把尺子**：优先用会话登记的属主 ``ChatSpec.user_id``（工作区
       属主），回退登录名——与会话面板 ``chats.py`` 的 ``owner or username``
       对齐；登录名与工作区属主分裂时（如 wangjing / zrsz_189）不再读空。
    2. **合流而不是二选一**：台账(按轮) ∪ 采集器(本轮)，按路径/URL 去重。
    3. **producer 压过 reference**：同一条资源两侧口径冲突时，产出身份优先——
       生成过的东西不该被另一侧的引用登记洗成「引用」。
    """
    owner = (chat_owner_id or "").strip() or (username or "").strip()
    ledger_items = _turn_resources_from_ledger(chat_id, owner) if owner else []
    # v29 · P0：词汇归一（ref→path）先行——不归一则采集器条目去重键恒空
    # （双显），且前端把缺 path 的行解析成工具名（坏链）。
    collector_items = [_collector_item_to_row(x) for x in _take_turn_resources()]
    if not collector_items:
        return ledger_items
    if not ledger_items:
        return collector_items

    merged = list(ledger_items)
    index = {}
    for pos, row in enumerate(merged):
        key = _resource_match_key(row)
        if key:
            index[key] = pos

    for item in collector_items:
        key = _resource_match_key(item)
        if not key:
            merged.append(item)
            continue
        pos = index.get(key)
        if pos is None:
            index[key] = len(merged)
            merged.append(item)
            continue
        keep = dict(merged[pos])
        roles = {keep.get("role"), item.get("role")}
        if "producer" in roles:
            keep["role"] = "producer"
        # 台账侧字段（kind/size/mtime/role）为准，采集器只补台账没有的展示位。
        for field, value in item.items():
            if keep.get(field) in (None, "", [], 0) and value not in (None, "", [], 0):
                keep[field] = value
        merged[pos] = keep

    return merged


def _resource_match_key(row: dict) -> str:
    """资源去重的尺子：文件按归一化相对路径，网络引用按 URL。

    台账存工作区相对路径（``files/x.md``），采集器常给绝对路径
    （``/apps/ai/coapis/workspaces/u/files/x.md``）——同一份文件两种写法必须
    落到同一个键上，否则合流会显示成两条。
    """
    raw = (row.get("path") or "").strip().replace("\\", "/")
    if raw:
        low = raw.lower()
        marker = None
        for seg in ("/files/", "/media/", "/output/", "/temp/", "/downloads/"):
            pos = low.rfind(seg)
            if pos != -1:
                marker = pos + 1
                break
        tail = low[marker:] if marker else low
        if tail.startswith("./"):
            tail = tail[2:]
        return "file:" + tail.rstrip("/")
    url = (row.get("url") or "").strip()
    return "url:" + url.lower() if url else ""



def _evolution_collect_text(msg: Any, buf: dict[str, str]) -> None:
    """Upsert text content from a message into an id-keyed dict buffer.

    Streaming yields CUMULATIVE snapshots of the same Msg repeatedly
    (every chunk carries the full content so far, plus a final
    last=True repeat).  Appending each snapshot nested-duplicated the
    turn text (2026-12-12 measured: 566/626 entries duplicated, same
    answer x3).  Keying by msg.id keeps only the newest (hence most
    complete) snapshot; dict insertion order preserves turn sequence.
    Handles both AgentScope Msg objects and plain text.
    """
    try:
        parts: list[str] = []
        text = getattr(msg, "get_text_content", None)
        if callable(text):
            t = text()
            if t:
                parts.append(t)
        else:
            # Fallback: try content attribute
            content = getattr(msg, "content", None)
            if isinstance(content, str) and content:
                parts.append(content)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, str):
                        parts.append(block)
                    elif hasattr(block, "type") and hasattr(block, "text"):
                        if getattr(block, "type") == "text":
                            parts.append(getattr(block, "text", ""))
        joined = "".join(p for p in parts if p)
        if not joined:
            return
        key = str(getattr(msg, "id", "") or "") or f"__anon_{id(msg)}"
        buf[key] = joined
    except Exception:
        # Never let evolution collection break the main flow
        pass


def _evolution_trigger_turn_end(
    engine: Any,
    assistant_message: str,
) -> None:
    """Safely trigger EvolutionEngine.on_turn_end.
    
    Wraps in try/except so evolution never blocks the main flow.
    Also injects trigger causality data from TriggerTracker.
    """
    try:
        if engine.enabled:
            # Collect trigger data from TriggerTracker
            trigger_events = []
            trigger_outcomes = []
            try:
                from coapis.agents.utils.trigger_tracker import get_trigger_tracker
                tracker = get_trigger_tracker()
                # 2026-11-26：原先调的 get_session_trigger_events() /
                # get_session_trigger_outcomes() 在 TriggerTracker 里
                # 并不存在（全仓 0 命中），AttributeError 被下面的
                # except Exception: pass 吞掉，进化引擎因此从未拿到
                # 任何触发数据。改用真实存在的轮末结算入口。
                trigger_events, trigger_outcomes = tracker.settle_turn()
            except Exception:
                pass

            engine.on_turn_end(
                assistant_message=assistant_message,
                tool_calls=[],
                tool_results=[],
                tokens_used=0,
                trigger_events=trigger_events or None,
                trigger_outcomes=trigger_outcomes or None,
            )
            logger.debug(
                "EvolutionEngine: turn_end recorded (%d chars, %d triggers, %d outcomes)",
                len(assistant_message), len(trigger_events), len(trigger_outcomes),
            )
    except Exception:
        logger.warning(
            "EvolutionEngine.on_turn_end failed",
            exc_info=True,
        )


# Imported from shared module — keep aliases for backward compatibility
from ...agents.stream_utils import (
    cancel_streaming_task as _cancel_streaming_agent_task,
    stream_agent_messages as _stream_printing_messages_interruptible,
)


def _drop_ephemeral_messages(mem: Any) -> int:
    """Remove messages flagged ``metadata["ephemeral"]`` from an in-memory
    message list.

    Ephemeral messages (e.g. the per-turn knowledge-base context injected by
    the enterprise plugin) must be visible to the model for the current turn
    only; they are stripped both when loading a persisted session and when
    saving it, so they never leak into later conversations.

    Returns the number of removed messages.
    """
    content = getattr(mem, "content", None)
    if not isinstance(content, list) or not content:
        return 0
    keep = [
        item
        for item in content
        if not (getattr(item[0], "metadata", None) or {}).get("ephemeral")
    ]
    removed = len(content) - len(keep)
    if removed:
        mem.content = keep
    return removed


# 落库时要保留的用户媒体块类型。
# 与 server/coapis/agents/react_agent.py 的 _MEDIA_BLOCK_TYPES 同集合。
_USER_MEDIA_BLOCK_TYPES = ("image", "video", "audio")


def _rebuild_user_content_with_media(
    user_text: str,
    original_content: Any,
) -> Any:
    """把用户消息还原成「原文 + 媒体块」，别让媒体在落库时蒸发。

    背景：``_persist_chat_messages`` 过去把整条 content 压成一个纯字符串
    （``_first_msg.content = user_text``）。文本是干净了，媒体块也一起没了
    —— 于是刷新/重载历史后，用户那条消息只剩文字，图片缩略图无处渲染
    （前端读历史时拿不到任何 image 块）。

    为什么现在能留：入内存前 ``process_file_and_media_blocks_in_message`` 已把
    块归一成 ``source: {type:"url", url:"file://<abs>"}``，正是
    ``agentscope_msg_to_message`` 认的形态；前端 ``resolveContentItemUrl`` 会把
    ``file://…/files/media/x.png`` 折成预览 URL。

    非多模态模型不用担心多出来的块：``react_agent._reasoning`` 在送模型前会按
    capability 主动剥离（``_strip_media_blocks_from_memory`` / formatter 剥离），
    落库形态与送模形态本来就是两条路。

    无媒体时**原样返回字符串**，保持既有行为（绝大多数纯文本轮次零变化）。
    """
    if not isinstance(original_content, list):
        return user_text
    media_blocks = [
        block
        for block in original_content
        if isinstance(block, dict)
        and block.get("type") in _USER_MEDIA_BLOCK_TYPES
    ]
    if not media_blocks:
        return user_text
    return [{"type": "text", "text": user_text}, *media_blocks]


def _resolve_turn_identity(request) -> tuple:
    """本轮的 (chat_id, username)：session 上下文优先，request 兜底。"""
    try:
        from ...config.session_context import get_current_chat_id

        cid = get_current_chat_id() or getattr(request, "chat_id", None) or ""
    except Exception:
        cid = getattr(request, "chat_id", None) or ""
    try:
        from ...config.context import get_current_username

        uname = get_current_username() or ""
    except Exception:
        uname = ""
    return str(cid or ""), str(uname or "")


def _annotate_turn_resources(
    msgs: list,
    resources: list,
    citations: list,
    turn_interrupted: bool = False,
    plan_snapshot: dict | None = None,
) -> int:
    """把本轮产出/引用资源与知识库来源写进最后一条 assistant 消息的 metadata。

    方案 §12.2/§12.3（验收项 5「刷新后还在」）。此前这些信息只挂在 SSE
    ``completed`` 事件上，assistant 消息里没有 ``resources`` 字段 → 刷新页面
    后产出卡、引用资源、来源卡片整块消失。写入后经
    ``agentscope_msg_to_message`` 透传（前端读 ``metadata.metadata.resources``）。

    Returns:
        写入的字段数（0 表示没有可写信息，未改动任何消息）。
    """
    if not (resources or citations or turn_interrupted or plan_snapshot):
        return 0

    # 调用方有两种形状：整轮消息列表（Msg 对象）与单条 dict 消息
    # （_persist_chat_messages 的落库路径）。dict 没有 .role 属性，
    # 必须按形状取值，否则 last_asst 恒为 None → 静默不写。
    items = list(msgs) if isinstance(msgs, (list, tuple)) else [msgs]

    def _role(msg: Any) -> Any:
        if isinstance(msg, dict):
            return msg.get("role")
        return getattr(msg, "role", None)

    def _meta(msg: Any) -> dict:
        if isinstance(msg, dict):
            return dict(msg.get("metadata") or {})
        return dict(getattr(msg, "metadata", None) or {})

    def _set_meta(msg: Any, meta: dict) -> None:
        if isinstance(msg, dict):
            msg["metadata"] = meta
        else:
            msg.metadata = meta

    last_asst = None
    for msg in items:
        if _role(msg) == "assistant":
            last_asst = msg
    if last_asst is None:
        return 0

    meta = _meta(last_asst)
    if resources:
        meta["resources"] = resources
    if citations:
        meta["kb_citations"] = citations
    if turn_interrupted:
        # B1：流式被取消/异常收口 → 前端要显示"本轮已中断"。
        # 持久真值在 token_usage.stream_interrupted 列，这里是给回放用的
        # 即时副本（落库消息与写台账不在同一个调用里）。
        meta["interrupted"] = True
    if plan_snapshot:
        # 本轮计划快照。字段与 /api/plan/updates 同一把尺子
        # （coapis.plan.lifecycle.plan_to_dict），前端刷新后不必再
        # 去问 /plan/current——那问的是「现在」，不是「那一轮」。
        meta["plan_snapshot"] = plan_snapshot
    _set_meta(last_asst, meta)
    return (
        len(resources)
        + len(citations)
        + (1 if turn_interrupted else 0)
        + (1 if plan_snapshot else 0)
    )


def _msg_plain_text(msg) -> str:
    """
    取一条消息的纯文本，容错版。

    Msg.get_text_content() 只认带 type=text 的块；历史遗留或其它通道写进来的
    占位消息可能是 {text: ...} 这种缺 type 的块（甚至是裸字符串），它会返回空串，
    于是「同一条用户消息」在去重尺子里被判成不相等，会话里留下两个用户气泡。
    """
    try:
        text = msg.get_text_content() or ""
    except Exception:  # noqa: BLE001 - 取文本失败按空处理，交给下面的兜底
        text = ""
    if text.strip():
        return text
    content = getattr(msg, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            b.get("text") or ""
            for b in content
            if isinstance(b, dict) and b.get("text")
        ]
        return "\n".join(parts)
    return ""



def _drop_pre_persisted_placeholder(agent, user_text) -> None:
    """
    摘掉「预写」的占位用户消息。

    console 通道在跑任务前会先把用户这句话写进会话（刷新时不至于看不见），
    框架处理本轮输入时又会正常写一遍。会话落库有两条路径，其中后台压缩落库
    直接写 agent.memory 本身，于是同一条用户消息变成两条、界面上出现双气泡。
    这里在「会话已加载、框架尚未写入」这个窗口里把占位那份摘掉：
    上下文少一条冗余、两条落库路径口径一致；万一本轮异常中断，会话文件里
    仍留着占位，刷新照样看得见用户说过什么。
    """
    try:
        memory = getattr(agent, "memory", None)
        content = getattr(memory, "content", None)
        if not content or not (user_text or "").strip():
            return
        last = content[-1]
        msg = last[0] if isinstance(last, (tuple, list)) else last
        role = getattr(msg, "role", None)
        if getattr(role, "value", role) != "user":
            return
        if _msg_plain_text(msg).strip() != str(user_text).strip():
            return
        content.pop()
        logger.debug(
            "dropped pre-persisted user placeholder for turn (%d chars)",
            len(str(user_text)),
        )
    except Exception as e:  # noqa: BLE001 - 摘不摘都不影响本轮执行
        logger.debug("drop pre-persisted placeholder skipped: %s", e)



class AgentRunner(CoApisRunner):
    def __init__(
        self,
        agent_id: str = "default",
        workspace_dir: Path | None = None,
        task_tracker: Any | None = None,
    ) -> None:
        super().__init__()
        self.framework_type = "agentscope"
        self.agent_id = agent_id  # Store agent_id for config loading
        self.workspace_dir = (
            workspace_dir  # Store workspace_dir for prompt building
        )
        self._chat_manager = None  # Store chat_manager reference
        self._mcp_manager = None  # MCP client manager for hot-reload
        self._workspace: Any = None  # Workspace instance for control commands
        self.memory_manager: BaseMemoryManager | None = None
        self.context_manager: BaseContextManager | None = None
        self._task_tracker = task_tracker  # Task tracker for background tasks

    def set_chat_manager(self, chat_manager):
        """Set chat manager for auto-registration.

        Args:
            chat_manager: ChatManager instance
        """
        self._chat_manager = chat_manager

    def set_mcp_manager(self, mcp_manager):
        """Set MCP client manager for hot-reload support.

        Args:
            mcp_manager: MCPClientManager instance
        """
        self._mcp_manager = mcp_manager

    def _resolve_chat_manager(self):
        """Return ChatManager, self-healing late wiring when possible.

        ``Workspace.runner`` re-wires lazily-ready services on every
        access; this is the last-line fallback so a stale runner picks
        the manager up from its workspace instead of silently skipping
        history loading and message persistence (assistant replies
        would otherwise vanish when the user refreshes the chat).
        """
        if self._chat_manager is not None:
            return self._chat_manager
        ws = getattr(self, "_workspace", None)
        cm = getattr(ws, "chat_manager", None)
        if cm is not None:
            logger.warning(
                "Runner: ChatManager was missing; attached from workspace "
                "(agent_id=%s workspace_id=%s)",
                self.agent_id,
                getattr(ws, "workspace_id", "?"),
            )
            self._chat_manager = cm
            return cm
        return None

    def set_workspace(self, workspace):
        """Set workspace for control command handlers.

        Args:
            workspace: Workspace instance
        """
        self._workspace = workspace

    def _get_evolution_engine(self) -> Any | None:
        """Get evolution engine from Workspace if available.

        Returns:
            EvolutionEngine instance or None.
        """
        if self._workspace is None:
            return None
        engine = getattr(self._workspace, "evolution_engine", None)
        if engine is not None:
            return engine
        # Fallback: check ServiceManager services
        sm = getattr(self._workspace, "_service_manager", None)
        if sm is not None:
            return getattr(sm, "services", {}).get("evolution_engine")
        return None

    @staticmethod
    def _extract_summary_from_reasoning(reasoning_text: str, max_chars: int = 800) -> str:
        """Extract a user-visible summary from reasoning text.

        When the model puts all explanatory text in reasoning blocks
        and the message block is empty, this method extracts the last
        meaningful paragraph as a fallback summary.

        Args:
            reasoning_text: Full concatenated reasoning text
            max_chars: Maximum characters to extract

        Returns:
            Extracted summary text, or empty string if nothing useful
        """
        if not reasoning_text or not reasoning_text.strip():
            return ""

        text = reasoning_text.strip()

        # Split into paragraphs (double newline)
        paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]

        if not paragraphs:
            # Single paragraph — take last N chars
            return text[-max_chars:] if len(text) > max_chars else text

        # Take the last 1-3 paragraphs that fit within max_chars
        result_parts = []
        total_len = 0
        for p in reversed(paragraphs):
            if total_len + len(p) > max_chars and result_parts:
                break
            result_parts.append(p)
            total_len += len(p)

        result_parts.reverse()
        return "\n\n".join(result_parts)

    async def _persist_chat_messages(
        self,
        chat,
        session_id: str,
        user_id: str,
        channel: str,
        msgs: list,
        assistant_text: str,
        name: str = "New Chat",
        full_reasoning: list[str] | None = None,
        user_text_override: str = "",
        agent_messages: list | None = None,
        plan_notebook=None,
    ) -> None:
        """Persist chat messages to session state.

        After the agent finishes processing, this method saves the
        complete conversation (including tool_call, tool_output,
        reasoning, assistant) to the AgentScope session state file
        at workspaces/{username}/sessions/{chat_id}.json.

        This ensures:
        1. Chat history survives page reload with full structure
        2. Each user has completely isolated chat storage
        3. Chat title auto-renames from first user message
        4. chats.json only stores metadata (no embedded messages)
        """
        # Get the MultiAgentManager via workspace back-reference
        manager = getattr(self._workspace, "_manager", None)
        if manager is None:
            logger.warning(
                "_persist_chat_messages: no MultiAgentManager on workspace %s, "
                "messages will NOT be persisted! workspace_type=%s, "
                "has_runner=%s",
                getattr(self._workspace, '__class__', '?').__name__,
                type(self._workspace).__name__,
                hasattr(self._workspace, 'runner'),
            )
            return

        # For channel messages (e.g. WeCom, DingTalk), user_id is the channel
        # sender's ID, not a system user ID. Resolve to workspace owner if needed.
        effective_user_id = user_id
        ws_username = getattr(self._workspace, 'username', None)
        if ws_username and user_id != ws_username:
            logger.info(
                "_persist_chat_messages: user_id=%s resolved to workspace owner=%s",
                user_id, ws_username,
            )
            effective_user_id = ws_username

        # Use workspace's own ChatManager (physical isolation)
        cm = self._resolve_chat_manager()
        if cm is None:
            logger.error(
                "_persist_chat_messages: no ChatManager for user_id=%s — "
                "assistant reply NOT persisted; it will be missing when "
                "the user refreshes this chat",
                user_id,
            )
            return

        # Find the chat by UUID (chat.id)
        chat_id = getattr(chat, "id", None)
        user_chat = None
        if chat_id:
            user_chat = await cm.get_chat(chat_id)
        if user_chat is None:
            user_chat = await cm.get_or_create_chat(
                session_id, effective_user_id, channel,
                name=name, agent_id=self.agent_id,
            )

        # Extract user message text - prefer override (raw query) over msgs[-1]
        # because msgs contains agent internal messages (BOOTSTRAP, system prompts)
        # not the original user input.
        user_text = user_text_override.strip() if user_text_override else ""
        if not user_text and msgs:
            last_msg = msgs[-1]
            user_text = getattr(last_msg, "get_text_content", lambda: "")()
            if not user_text:
                user_text = str(getattr(last_msg, "content", ""))
        logger.info(
            "_persist_chat_messages: user_text_override=%r, final user_text=%r (len=%d), msgs_count=%d",
            user_text_override[:50] if user_text_override else "",
            user_text[:80], len(user_text), len(msgs) if msgs else 0,
        )

        # Auto-rename chat from first user message (if still "New Chat")
        current_name = getattr(user_chat, "name", "") or ""
        is_new_chat = not current_name or current_name in ("New Chat", "新聊天", "")
        if user_text and is_new_chat:
            first_line = user_text.strip().split("\n")[0].strip()
            quick_name = first_line[:30] + ("..." if len(first_line) > 30 else "")
            if quick_name:
                try:
                    from ..runner.models import ChatUpdate
                    await cm.patch_chat(user_chat.id, ChatUpdate(name=quick_name))
                    logger.debug(f"Quick-renamed chat to: {quick_name}")
                except Exception:
                    logger.debug("Failed to quick-rename chat", exc_info=True)
                try:
                    asyncio.create_task(
                        self._generate_llm_title(cm, user_chat.id, user_text, assistant_text),
                    )
                except Exception:
                    logger.debug("Failed to queue LLM title generation", exc_info=True)

        # ── Persist messages to session state (CoApis pattern) ──
        # Use chat_id (UUID) as session key for per-chat isolation.
        # session_id (e.g. "console:admin") is shared across all chats
        # and would cause messages to overwrite each other.
        # chat_id is unique per chat, stored at agents/{agent_id}/sessions/{chat_id}.json
        #
        # IMPORTANT: session file write is in its own try/except so that a
        # write failure (disk full, permission) does NOT prevent the chat
        # metadata (rename, etc.) from being committed above.
        try:
            session = self.session  # SafeJSONSession from Runner base
            if session is None:
                logger.warning("_persist_chat_messages: session is None, skip")
                return

            # Load existing session state using chat_id as key
            state = await session.get_session_state_dict(
                user_chat.id, user_id, allow_not_exist=True,
            )
            memory_state = (state or {}).get("agent", {}).get("memory", {})
            _existing_blocks = sum(
                len(msg.get("content", []))
                for batch in memory_state.get("content", [])
                if isinstance(batch, list) and batch
                for msg in [batch[0]]
                if isinstance(msg, dict)
            )
            logger.info(
                "_persist_chat_messages: loaded memory_state with %d batches, %d total blocks",
                len(memory_state.get("content", [])),
                _existing_blocks,
            )

            # ── Migration: session_id file → chat_id (UUID) file ──
            # When the session key format changed from session_id to chat_id
            # (UUID), old messages remain in the session_id file. Merge
            # them into the UUID file so Console can display full history.
            # Only merge when old file has more batches (one-time migration).
            # Note: old format used "{user}:{channel}:{ext_id}" as session_id,
            # new format uses "{channel}:{ext_id}". Try both.
            if session_id and session_id != user_chat.id:
                _candidates = [session_id]
                if effective_user_id and not session_id.startswith(effective_user_id + ":"):
                    _candidates.append(f"{effective_user_id}:{session_id}")
                old_memory = {}
                old_batches = []
                for _sid in _candidates:
                    old_state = await session.get_session_state_dict(
                        _sid, effective_user_id, allow_not_exist=True,
                    )
                    old_memory = (old_state or {}).get("agent", {}).get("memory", {})
                    old_batches = old_memory.get("content", [])
                    if old_batches:
                        break
                cur_batches = memory_state.get("content", [])
                if old_batches and len(old_batches) > len(cur_batches):
                    logger.info(
                        "_persist_chat_messages: merging %d old batches "
                        "(session_id=%s) into %d batches (chat_id=%s)",
                        len(old_batches), session_id,
                        len(cur_batches), user_chat.id,
                    )
                    # Prepend old batches before current ones
                    merged = list(old_batches) + [
                        b for b in cur_batches
                        if b not in old_batches
                    ]
                    merged_memory = dict(old_memory)
                    merged_memory["content"] = merged
                    await session.update_session_state(
                        session_id=user_chat.id,
                        key="agent.memory",
                        value=merged_memory,
                        user_id=effective_user_id,
                    )
                    memory_state = merged_memory

            # Use a FRESH InMemoryMemory to avoid cross-chat contamination.
            # self.memory_manager is shared across all chats and accumulates
            # messages from every request — using it would leak messages
            # between different users/chats.
            from coapis.compat import InMemoryMemory
            isolated_mem = InMemoryMemory()
            if memory_state:
                isolated_mem.load_state_dict(memory_state, strict=False)
            # Strip previously persisted ephemeral messages (e.g. knowledge-base
            # context from earlier turns) so they never reach a new turn.
            _stale = _drop_ephemeral_messages(isolated_mem)
            if _stale:
                logger.info(
                    "_persist_chat_messages: dropped %d stale ephemeral "
                    "message(s) from session memory",
                    _stale,
                )
            logger.info(
                "_persist_chat_messages: isolated_mem loaded with %d messages",
                len(isolated_mem.content),
            )

            # ── Add new messages ──
            # If agent_messages is provided (from agent.memory), use it directly.
            # This preserves ALL message types: tool_call, tool_output, mcp_call,
            # mcp_call_output, reasoning, assistant — not just user + assistant.
            if agent_messages:
                # Debug: log agent_messages structure
                logger.info(
                    "_persist_chat_messages: agent_messages count=%d",
                    len(agent_messages),
                )

                # CRITICAL: Replace user message in agent_messages with user_text_override
                # when user_text is available. agent_messages comes from agent.memory
                # which may have been modified by hooks (e.g. bootstrap), so we must
                # use the original user input for persistence.
                _agent_msgs = list(agent_messages)
                if user_text and user_text.strip() and _agent_msgs:
                    _first_msg = _agent_msgs[0]
                    if getattr(_first_msg, "role", "") == "user":
                        # Replace the first user message content with original user text
                        # Use string format (simplest) or dict format with 'type' field
                        # TextBlock() creates {'text': '...'} without 'type', which breaks get_text_content()
                        # 媒体块要留住，否则刷新后历史里图片蒸发（见 helper 注释）
                        _first_msg.content = _rebuild_user_content_with_media(
                            user_text, _first_msg.content,
                        )  # 无媒体 → 纯字符串；有媒体 → [text, image/video/audio...]
                        logger.info(
                            "_persist_chat_messages: replaced user message content "
                            "with original text (%d chars, %d media block(s) kept)",
                            len(user_text),
                            len(_first_msg.content) - 1
                            if isinstance(_first_msg.content, list)
                            else 0,
                        )

                # Dedup: skip if first new message is already the last in session
                _existing_count = len(isolated_mem.content)
                _skip_first = False
                if _existing_count > 0 and _agent_msgs:
                    _last_existing, _ = isolated_mem.content[-1]
                    _first_new = _agent_msgs[0]
                    # Check if they're the same user message
                    if (getattr(_last_existing, "role", "") == "user"
                            and getattr(_first_new, "role", "") == "user"):
                        _last_text = _msg_plain_text(_last_existing)
                        _first_text = _msg_plain_text(_first_new)
                        if _last_text.strip() == _first_text.strip():
                            _skip_first = True
                            # 占位消息只有纯文本；框架那份带原文与媒体块，回填进占位，
                            # 这样刷新后既不双份、也不丢图片。
                            try:
                                _last_existing.content = _first_new.content
                            except Exception:  # noqa: BLE001 - 回填失败不影响去重结果
                                pass
                            logger.info("_persist_chat_messages: skipped duplicate user message")
                    else:
                        # 方案B：对 assistant / reasoning 也做尾部去重，避免同角色消息整段重复追加
                        _last_role = getattr(_last_existing, "role", "")
                        _first_role = getattr(_first_new, "role", "")
                        if _last_role and _first_role and _last_role == _first_role:
                            _last_text = _msg_plain_text(_last_existing)
                            _first_text = _msg_plain_text(_first_new)
                            if _last_text.strip() == _first_text.strip():
                                _skip_first = True
                                logger.info(
                                    "_persist_chat_messages: skipped duplicate %s message",
                                    _last_role,
                                )

                _msgs_to_add = _agent_msgs[1:] if _skip_first else _agent_msgs

                # Filter out ephemeral bootstrap guidance system messages
                # to prevent them from being persisted into session history.
                from ...agents.prompt import _BOOTSTRAP_GUIDANCE_TAG
                _before_filter = len(_msgs_to_add)
                _msgs_to_add = [
                    m for m in _msgs_to_add
                    if not (
                        getattr(m, "role", "") == "system"
                        and _BOOTSTRAP_GUIDANCE_TAG in (
                            (m.get_text_content() or "")
                            if hasattr(m, "get_text_content")
                            else str(getattr(m, "content", "") or "")
                        )
                    )
                ]
                _filtered = _before_filter - len(_msgs_to_add)
                if _filtered:
                    logger.info(
                        "_persist_chat_messages: filtered %d bootstrap "
                        "guidance system messages", _filtered,
                    )

                # ── 中断垃圾消息过滤 ─────────────────────────────────────────
                # 流被用户停止时，agentscope 内核会在 finally 里把进行中的
                # assistant 消息（可能为空壳）add 进 memory，随后
                # handle_interrupt() 又追加一条固定打断应答
                # （metadata._is_interrupted=True）。两者对历史展示都没有价值，
                # 在此一并过滤。
                # 注意：保留配对的 tool_result 系统消息
                # （"The tool call has been interrupted by the user."）——
                # 它与前面的 tool_use 配对，保证下一轮上下文完整性。
                def _block_substantive(block):
                    if isinstance(block, dict):
                        btype = block.get("type")
                        btext = block.get("text")
                    else:
                        btype = getattr(block, "type", None)
                        btext = getattr(block, "text", None)
                    if btext is not None and str(btext).strip():
                        return True
                    # tool_use 等结构化块：块的存在本身就是实质内容
                    return btype is not None

                def _msg_substantive(m):
                    c = getattr(m, "content", None)
                    if isinstance(c, str):
                        return bool(c.strip())
                    if isinstance(c, (list, tuple)):
                        return any(_block_substantive(b) for b in c)
                    return False

                _kept_msgs = []
                _junk_count = 0
                for m in _msgs_to_add:
                    if getattr(m, "role", "") == "assistant":
                        md = getattr(m, "metadata", None)
                        is_interrupt_reply = (
                            isinstance(md, dict)
                            and md.get("_is_interrupted") is True
                        )
                        if is_interrupt_reply or not _msg_substantive(m):
                            _junk_count += 1
                            continue
                    _kept_msgs.append(m)
                if _junk_count:
                    logger.info(
                        "_persist_chat_messages: filtered %d interruption "
                        "junk assistant messages (empty shell / interrupt reply)",
                        _junk_count,
                    )
                _msgs_to_add = _kept_msgs

                # ── 刷新回放（方案 §12.2/§12.3，验收项 5）──────────────────
                # 本轮产出/引用资源与知识库来源此前只挂在 SSE completed 事件上，
                # assistant 消息里没有 resources 字段 → 刷新页面后产出卡、引用
                # 资源、来源卡片整块消失。写进最后一条 assistant 消息的 metadata，
                # get_chat 回放时经 agentscope_msg_to_message 透传给前端。
                try:
                    # 必须用 effective_user_id：台账 owner 是工作区属主（如 admin），
                    # 而请求侧 user_id 常是渠道名（wecom:xxx）或 default。
                    # 此处曾误写未定义的全局名 username → NameError 被下面的
                    # except Exception 吞成空列表 → 资源条恒空。
                    asyncio.create_task(
                        _session_backfill_resources_task(
                            chat.id, effective_user_id
                        )
                    )
                    _turn_res = _finalize_turn_resources(
                        chat.id,
                        effective_user_id,
                        getattr(chat, "user_id", ""),
                    )
                    _kb_cites = _enrich_citations_ctx.get() or []
                    from ...token_usage.turn_usage import (
                        clear_turn_interrupted,
                        turn_was_interrupted,
                    )

                    _interrupted = bool(turn_was_interrupted(chat.id))
                    from coapis.plan.lifecycle import turn_plan_snapshot

                    # 计划及进度是本轮聊天输出的一部分：跟着这条 assistant 消息
                    # 一起进聊天记录，各轮独立（小蜜蜂 2026-11-24 拍板）。
                    _plan_snap = turn_plan_snapshot(plan_notebook, agent_messages)
                    _annotated = _annotate_turn_resources(
                        _msgs_to_add,
                        _turn_res,
                        _kb_cites,
                        turn_interrupted=_interrupted,
                        plan_snapshot=_plan_snap,
                    )
                    # R1 轮末退役（2026-12-18 用户拍板）：快照已冻结进本条
                    # assistant 消息的 metadata，把本轮计划从 current 撤下并
                    # 给 live 缓存盖退休章，下一轮不再冒充「当前计划」。
                    from ...plan.broadcast import retire_live_plan
                    from ...plan.lifecycle import retire_plan_at_turn_end

                    _retired_plan = retire_plan_at_turn_end(
                        plan_notebook, _plan_snap
                    )
                    if _retired_plan is not None:
                        retire_live_plan(
                            self.agent_id,
                            [session_id, getattr(chat, "id", "")],
                            _retired_plan.get("id"),
                        )
                        logger.info(
                            "plan retired at turn end: id=%s",
                            _retired_plan.get("id"),
                        )
                        # B5 甲补丁：v1 靠 StateModule 把 retire 后的
                        # current_plan=None 随 agent.state_dict() 自动落盘；
                        # native 轨 state_dict 只含 memory，retire 清空
                        # tasks_context 后必须显式重写存档键，否则存档里
                        # current_plan 还是非 None，下一轮 /plan/current
                        # 兜底会读出僵尸计划（2026-12-18 retire 拍板的
                        # 语义在 native 轨断链）。
                        if hasattr(plan_notebook, "clear_current"):
                            try:
                                from coapis.plan.lifecycle import (
                                    notebook_state_payload as _np_payload,
                                )

                                _post_retire = _np_payload(plan_notebook)
                                if _post_retire is not None:
                                    await self.session.update_session_state(
                                        session_id=chat.id,
                                        user_id=user_id,
                                        key="agent.plan_notebook",
                                        value=_post_retire,
                                        create_if_not_exist=True,
                                    )
                            except Exception:
                                logger.debug(
                                    "post-retire plan persist skipped",
                                    exc_info=True,
                                )
                    if _interrupted:
                        # 标记是一次性的：写过就清，别让它漂到下一轮
                        clear_turn_interrupted(chat.id)
                    if _annotated:
                        logger.info(
                            "_persist_chat_messages: annotated assistant msg "
                            "with resources=%d citations=%d (chat=%s)",
                            len(_turn_res), len(_kb_cites), chat.id,
                        )
                except Exception:  # noqa: BLE001 — 回放增强失败不影响落库
                    # WARNING 而非 DEBUG：DEBUG 在 INFO 级别的生产/开发日志里
                    # 不可见，曾让 NameError 静默数月、资源条恒空无人察觉。
                    logger.warning(
                        "_persist_chat_messages: turn resource annotation failed",
                        exc_info=True,
                    )

                for msg in _msgs_to_add:
                    await isolated_mem.add(msg)
                logger.info(
                    "_persist_chat_messages: added %d agent messages (tool_call, "
                    "tool_output, reasoning, assistant, etc.)",
                    len(_msgs_to_add),
                )
            else:
                # Fallback: old logic for paths that don't pass agent_messages
                # (e.g. early-exit paths like /mission, /skill info)
                _last_user_text = ""
                if isolated_mem.content:
                    _last_msg, _ = isolated_mem.content[-1]
                    if getattr(_last_msg, "role", "") == "user":
                        _last_user_text = getattr(_last_msg, "get_text_content", lambda: "")()

                if user_text and user_text.strip() != _last_user_text.strip():
                    user_msg = Msg(name="user", content=[TextBlock(text=user_text)], role="user")
                    await isolated_mem.add(user_msg)
                    logger.info("_persist_chat_messages: added user message (%d chars)", len(user_text))
                elif user_text:
                    logger.info("_persist_chat_messages: skipped duplicate user message (%d chars)", len(user_text))

                # Save reasoning/thinking as a separate message with metadata marker
                reasoning_text = "".join(full_reasoning) if full_reasoning else ""
                if reasoning_text:
                    reasoning_msg = Msg(
                        name="assistant",
                        content=[TextBlock(text=reasoning_text)],
                        role="assistant",
                    )
                    reasoning_msg.metadata = {"type": "reasoning"}
                    await isolated_mem.add(reasoning_msg)
                if assistant_text:
                    assistant_msg = Msg(name="assistant", content=[TextBlock(text=assistant_text)], role="assistant")
                    # 刷新回放：兜底路径同样带上本轮资源/来源（方案 §12.2）
                    try:
                        asyncio.create_task(
                            _session_backfill_resources_task(
                                chat.id, effective_user_id
                            )
                        )
                        _fb_res = _finalize_turn_resources(
                            chat.id,
                            effective_user_id,
                            getattr(chat, "user_id", ""),
                        )
                        _fb_cites = _enrich_citations_ctx.get() or []
                        _fb_md = {}
                        if _fb_res:
                            _fb_md["resources"] = _fb_res
                        if _fb_cites:
                            _fb_md["kb_citations"] = _fb_cites
                        if _fb_md:
                            assistant_msg.metadata = _fb_md
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "fallback resource annotation failed",
                            exc_info=True,
                        )
                    await isolated_mem.add(assistant_msg)
                elif reasoning_text:
                    summary = self._extract_summary_from_reasoning(reasoning_text)
                    if summary:
                        assistant_msg = Msg(name="assistant", content=[TextBlock(text=summary)], role="assistant")
                        await isolated_mem.add(assistant_msg)

            logger.info(
                "_persist_chat_messages: isolated_mem now has %d messages before save",
                len(isolated_mem.content),
            )
            for idx, (m, marks) in enumerate(isolated_mem.content):
                blocks = getattr(m, "content", [])
                block_types = [getattr(b, "type", "?") for b in blocks] if isinstance(blocks, list) else []
                logger.info(
                    "  [%d] role=%s, blocks=%s, marks=%s",
                    idx, getattr(m, "role", "?"), block_types, marks,
                )

            # Ephemeral messages (knowledge-base context, per-turn hints) are
            # used for this turn only and must not be persisted.
            _eph = _drop_ephemeral_messages(isolated_mem)
            if _eph:
                logger.info(
                    "_persist_chat_messages: excluded %d ephemeral message(s) "
                    "from persisted memory",
                    _eph,
                )

            # Save updated memory state back to session using chat_id as key
            await session.update_session_state(
                session_id=user_chat.id,
                key="agent.memory",
                value=isolated_mem.state_dict(),
                user_id=effective_user_id,
            )
            # Every write invalidates any background compaction that captured
            # an earlier state of this chat (see _CHAT_STATE_EPOCH).
            _CHAT_STATE_EPOCH[user_chat.id] = (
                _CHAT_STATE_EPOCH.get(user_chat.id, 0) + 1
            )

            logger.info(
                f"_persist_chat_messages: saved to session chat={user_chat.id} "
                f"user={effective_user_id}, session_file={user_chat.id}.json"
            )
        except Exception:
            logger.warning(
                "Failed to persist messages to session state",
                exc_info=True,
            )

    async def _generate_llm_title(
        self,
        chat_manager,
        chat_id: str,
        user_text: str,
        assistant_text: str = "",
    ) -> None:
        """Generate a concise session title using LLM in background.

        Runs asynchronously after the quick-rename so the UI gets
        instant feedback, then upgrades to a polished title.
        """
        try:
            # Build a compact prompt
            snippet = user_text[:500]
            context = ""
            if assistant_text:
                context = f"\nAssistant replied: {assistant_text[:200]}"

            prompt = (
                f"Generate a concise title (max 20 chars) for this conversation.\n"
                f"User said: {snippet}{context}\n\n"
                f"Reply with ONLY the title, no quotes, no explanation."
            )

            # Use the agent's LLM client (lightweight call)
            ws = getattr(self, "_workspace", None)
            client = None
            if ws:
                core = getattr(ws, "core", None)
                if core and hasattr(core, "client"):
                    client = core.client
            if client is None:
                logger.debug("_generate_llm_title: no LLM client available, skip")
                return

            # Determine model name from core or fallback
            model_name = "qwen-turbo"
            if ws:
                core = getattr(ws, "core", None)
                if core and hasattr(core, "model"):
                    model_name = core.model

            response = await client.chat.completions.create(
                model=model_name,
                messages=[
                    {"role": "system", "content": "You are a title generator. Reply with only the title."},
                    {"role": "user", "content": prompt},
                ],
                max_tokens=30,
                temperature=0.3,
            )
            title = (response.choices[0].message.content or "").strip().strip('"').strip("'")
            if not title or len(title) > 50:
                return

            # Update chat name
            from ..runner.models import ChatUpdate
            await chat_manager.patch_chat(chat_id, ChatUpdate(name=title))
            logger.info(f"LLM title generated for chat {chat_id}: {title}")
        except Exception:
            logger.debug("LLM title generation failed", exc_info=True)

    @staticmethod
    def _parse_skill_query(
        query: str,
    ) -> tuple[str, str] | None:
        """Parse ``/name [input]`` or ``/[name with spaces] [input]``.

        Bracket form ``/[...]`` handles spaces in skill names and
        bypasses built-in command priority.

        Returns ``(skill_name, user_input)`` or ``None``.
        """
        stripped = query.strip()
        if not stripped.startswith("/"):
            return None

        rest = stripped[1:]  # drop leading /

        # /[skill name] input — bracket form
        if rest.startswith("["):
            close = rest.find("]")
            if close < 0:
                return None
            name = rest[1:close].strip().lower()
            user_input = rest[close + 1 :].strip()
            return (name, user_input) if name else None

        # /name input — plain form
        parts = rest.split(None, 1)
        if not parts:
            return None
        name = parts[0].lower()
        user_input = parts[1] if len(parts) > 1 else ""
        return (name, user_input) if name else None

    @staticmethod
    def _maybe_inject_skill(
        query: str | None,
        msgs: list,
        skills: dict,
    ) -> Msg | None:
        """Handle ``/<skill_name> [input]`` or ``/[skill name] [input]``.

        *skills* is ``agent.toolkit.skills`` — already resolved for
        the current channel during agent init.  Hot-reload safe because
        the agent is recreated on every query.

        Returns a ``Msg`` to short-circuit (skill info), or ``None``
        to continue to the LLM with rewritten ``msgs``.
        """
        if not query or not query.startswith("/") or not msgs:
            return None

        parsed = AgentRunner._parse_skill_query(query)
        if not parsed:
            return None
        name, user_input = parsed

        # Lookup by folder name
        skill = next(
            (
                s
                for s in skills.values()
                if Path(s["dir"]).name.lower() == name
            ),
            None,
        )
        if not skill:
            return None

        skill_dir = Path(skill["dir"])
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.exists():
            return None

        raw = read_text_file_with_encoding_fallback(skill_md)
        post = fm.loads(raw)
        display_name = post.get("name") or name

        # /<name> without input → return skill info.
        if not user_input:
            desc = post.get("description") or "No description."
            logger.info("Skill info: %s", name)
            return Msg(
                name="Friday",
                role="assistant",
                content=[
                    TextBlock(
                        type="text",
                        text=(
                            f"**{name}**\n\n"
                            f"- **command**: `/{name} <input>` to invoke\n"
                            f"- **name**: {display_name}\n"
                            f"- **description**: {desc}\n"
                            f"- **path**: `{skill_dir}`"
                        ),
                    ),
                ],
            )

        # /<name> <input> → rewrite user message with skill body.
        merged = (
            f"Use the [{display_name}] skill in "
            f"`{skill_dir}` to fulfill "
            f"user's task: {user_input}\n\n"
            f"{post.content}"
        )
        AgentRunner._rewrite_last_message_text(msgs, merged)
        logger.info("Skill invocation: %s", name)
        return None

    @staticmethod
    def _rewrite_last_message_text(
        msgs: list,
        new_text: str,
    ) -> None:
        """Rewrite the text content of the last message in-place."""
        if not msgs:
            return
        last = msgs[-1]
        content = getattr(last, "content", None)
        if isinstance(content, list):
            for i, block in enumerate(content):
                if isinstance(block, dict) and block.get("type") == "text":
                    content[i] = TextBlock(
                        type="text",
                        text=new_text,
                    )
                    return
            content.insert(
                0,
                TextBlock(type="text", text=new_text),
            )
        elif isinstance(content, str):
            last.content = new_text

    async def stream_query(self, request, **kwargs):
        """Override base Runner.stream_query to set created_at on response events.

        The base class handles:
        1. Calling self.query_handler() to get (msg, last) tuples
        2. Passing through adapt_agentscope_message_stream adapter
           to convert (msg, last) → proper Event objects (Message, TextContent, DataContent)
        3. Yielding Events with correct lifecycle (InProgress/Completed)

        Workspace calls stream_query() instead of
        query_handler() directly, letting the framework adapter handle all Event
        construction — fixing tool_call rendering, delta duplication, and message
        structure issues.
        """
        from datetime import datetime, timezone

        created_at = int(datetime.now(timezone.utc).timestamp())
        completed_response_yielded = False
        from .kb_hint_guard import (
            KB_HINT_TOKEN as _KB_HINT_TOKEN,
            StreamLeakFilter as _KBLeakFilter,
            strip_kb_hint_leak as _strip_kb_hint_leak,
            begin_kb_turn as _begin_kb_turn,
        )
        _kb_filter = _KBLeakFilter()
        # 本轮开关载体：query_handler 拿到引用材料后就地置位自述剔除
        _kb_turn = _begin_kb_turn()
        _kb_leak_seen = False
        _reasoning_guard = ReasoningCompletionGuard()
        async for event in super().stream_query(request, **kwargs):
            # reasoning 收尾守卫：给库适配器漏发 completed 的悬空 reasoning
            # 补收尾事件（见 reasoning_guard 模块注释），否则思考卡永不折叠。
            for _rc_id in _reasoning_guard.feed(event):
                yield _reasoning_completed_event(_rc_id)
            if not _kb_leak_seen and _kb_turn.get("self_talk"):
                # 本轮注入了知识库材料：从第一个数据块起就过滤，不必
                # 等模型先把提示词复述出来才反应
                _kb_leak_seen = True
            # 知识库引用材料「复述泄漏」兜底：模型把注入材料原样吐进可见
            # 输出时，流式逐行抑制 + 完成态整段清理，用户看不到内部提示语。
            try:
                _txt = getattr(event, "text", None)
                if isinstance(_txt, str) and _txt:
                    if (not _kb_leak_seen) and (
                        _KB_HINT_TOKEN in _txt or "来源知识库" in _txt
                    ):
                        _kb_leak_seen = True
                    if _kb_leak_seen:
                        event.text = _kb_filter.feed(_txt)
                        if not event.text and getattr(event, "delta", False):
                            continue
                elif getattr(event, "object", None) == "message":
                    _blocks = getattr(event, "content", None) or []
                    for _blk in _blocks:
                        if isinstance(_blk, dict) and _blk.get("type") == "text":
                            _raw = _blk.get("text") or ""
                            if _KB_HINT_TOKEN in _raw or "来源知识库" in _raw:
                                _kb_leak_seen = True
                                _blk["text"] = _strip_kb_hint_leak(_raw)
            except Exception:
                pass
            if getattr(event, "object", None) == "response":
                event.created_at = created_at
                if getattr(event, "status", None) in ("completed", "failed", "canceled"):
                    completed_response_yielded = True
                    # 知识库引用透出：企业版 enrich_chat_context 收集并挂到
                    # completed 响应事件，前端渲染来源卡片（Event 允许 extra）
                    try:
                        _kb_cites = _enrich_citations_ctx.get()
                        if _kb_cites:
                            event.citations = _kb_cites
                    except LookupError:
                        pass
                    # 会话资源透出（B1/B2）：本轮读到的网页 / 写到工作区的
                    # 文件，挂到 completed 响应事件，前端渲染「产出卡 + 资源条」。
                    try:
                        _cid, _uname = _resolve_turn_identity(request)
                        asyncio.create_task(
                            _session_backfill_resources_task(_cid, _uname)
                        )
                        _turn_res = _finalize_turn_resources(_cid, _uname)
                        if _turn_res:
                            event.resources = _turn_res
                    except Exception:
                        pass
            yield event

        # 流结束兜底：把仍悬空的 reasoning 收尾（S4：last 从没置 True）
        for _rc_id in _reasoning_guard.flush():
            yield _reasoning_completed_event(_rc_id)

        # 流式过滤器收尾：吐出缓冲区里最后一行（无换行结尾的残留）
        try:
            _tail = _kb_filter.flush()
            if _tail:
                from coapis.compat.runtime_schemas import (
                    TextContent as _TextContent,
                )
                yield _TextContent(
                    object="content",
                    type="text",
                    delta=False,
                    text=_tail,
                )
        except Exception:
            pass

        # 兼容：若底层未显式产出 completed/failed/canceled 的 response，
        # 这里补发一个完成事件，避免前端 loading 不结束。
        if not completed_response_yielded:
            try:
                from coapis.compat.runtime_schemas import Event
                _fallback = Event(
                    object="response",
                    id=f"resp_{created_at}",
                    status="completed",
                    created_at=created_at,
                )
                # 知识库引用透出：底层流未产出 completed response 时，
                # 兼容补发的事件同样要挂 citations，否则前端拿不到来源卡片。
                try:
                    _kb_cites = _enrich_citations_ctx.get()
                    if _kb_cites:
                        _fallback.citations = _kb_cites
                except LookupError:
                    pass
                try:
                    _cid, _uname = _resolve_turn_identity(request)
                    asyncio.create_task(
                        _session_backfill_resources_task(_cid, _uname)
                    )
                    _turn_res = _finalize_turn_resources(_cid, _uname)
                    if _turn_res:
                        _fallback.resources = _turn_res
                except Exception:
                    pass
                yield _fallback
            except Exception:
                pass

    async def query_handler(
        self,
        msgs,
        request: AgentRequest = None,
        **kwargs,
    ):
        """
        Handle agent query.
        """
        logger.debug(
            f"AgentRunner.query_handler called: agent_id={self.agent_id}, "
            f"msgs={msgs}, request={request}",
        )
        query = _get_last_user_text(msgs)
        session_id = getattr(request, "session_id", "") or ""

        # --- Evolution Engine Hooks (Phase 1: Session + Turn Start) ---
        engine = self._get_evolution_engine()
        if engine and query and not _is_command(query):
            # Only start session once per new session
            if not engine._current_session_id:
                user_id = getattr(request, "user_id", "") or ""
                engine.on_session_start(
                    session_id=session_id,
                    agent_id=self.agent_id,
                    user_id=user_id,
                )
            # Record user message for every turn
            engine.on_turn_start(user_message=query)
        # ----------------------------------------------------------------

        # Check if query is a command (including /approval)
        logger.debug(f"Query: {query!r}, is_command: {_is_command(query)}")
        if query and _is_command(query):
            logger.info("Command path: %s", query.strip()[:50])
            async for msg, last in run_command_path(request, msgs, self):
                yield to_runtime_blocks(msg), last
            return

        logger.debug(
            f"AgentRunner.stream_query: request={request}, "
            f"agent_id={self.agent_id}",
        )

        # Set session context for concurrent safety (CoApis pattern)
        from ...config.session_context import (
            set_current_agent_id,
            set_current_session_id,
            set_current_root_session_id,
        )

        set_current_agent_id(self.agent_id)
        set_current_session_id(session_id)

        agent = None
        chat = None
        session_state_loaded = False
        _qp_persist_tasks: list = []  # plan writes pending at turn close
        # Initialize variables before try block so they're available in finally
        # id -> latest text snapshot (dedupe: streaming yields cumulative
        # snapshots of the same msg repeatedly; 2026-12-12 measured 90% dup)
        _evolution_full_response: dict[str, str] = {}
        _evolution_full_reasoning: list[str] = []
        _memory_snapshot_len = 0
        plan_notebook = None  # 建 agent 时才赋值；finally 里要读，先占位
        name = "New Chat"
        channel = DEFAULT_CHANNEL
        try:
            # Get session identity from request, with session_context fallback
            from ...config.session_context import (
                get_current_session_id,
                get_current_user_id,
                get_current_channel,
            )
            session_id = request.session_id or get_current_session_id() or ""
            user_id = request.user_id or get_current_user_id() or ""
            channel = getattr(request, "channel", None) or get_current_channel() or DEFAULT_CHANNEL

            # Outbound identity assertion (see app/external_identity.py):
            # every external MCP call made inside this task tree carries
            # this user's signed identity. Covers web / wecom / cron / console.
            if user_id:
                from ..external_identity import set_identity_username
                set_identity_username(user_id)

            # 会话资源采集（B1）：本轮 chat_id + 用户身份注入采集器；
            # post_acting 钩子逐步登记台账，completed 响应事件透出给前端。
            from ...config.session_context import get_current_chat_id as _get_ctx_chat_id

            _begin_turn_resources(
                str(
                    getattr(request, "chat_id", None)
                    or _get_ctx_chat_id()
                    or ""
                ),
                user_id,
            )

            # v14 §批次2 chat_id 贯通（主链兜底）：请求没带 chat_id 时按
            # session 反查 chat_meta 补齐，并写回 ContextVar 让下游 agent
            # 树继承。企业微信等渠道的 meta 不带 chat_id、ContextVar 也
            # 为空，判断中枢五岗的身份因此全空——台账归不了因、验收回填
            # (chat_id, turn) 恒不命中，闭环 0%（v14 P2 真凶）。
            _hub_chat_id = str(getattr(request, "chat_id", None) or _get_ctx_chat_id() or "")
            cm_hub = self._resolve_chat_manager()
            if not _hub_chat_id and session_id and cm_hub is not None:
                try:
                    _hub_chat_id = str(
                        await cm_hub.get_chat_id_by_session(
                            session_id,
                            channel,
                        )
                        or "",
                    )
                except Exception:  # noqa: BLE001 - 反查坏了不拦主链
                    logger.debug("runner: chat_id session 反查失败", exc_info=True)
                    _hub_chat_id = ""
            if _hub_chat_id:
                try:
                    from ...config.session_context import set_current_chat_id

                    set_current_chat_id(_hub_chat_id)
                except Exception:  # noqa: BLE001
                    pass

            # M2 文件台账：把 username + 用户工作区目录写入会话上下文，
            # 让工具钩子（文件台账、媒体 URL 解析、workspace 守卫）能正确
            # 归因到用户；相对路径写入也会落到 workspaces/{user}/files/。
            if user_id:
                try:
                    from ...config.session_context import (
                        set_current_username,
                        set_current_workspace_dir,
                    )
                    from ...constant import WORKSPACES_DIR

                    set_current_username(user_id)
                    set_current_workspace_dir(WORKSPACES_DIR / user_id)
                    # 每次请求先清空目录引用：本次没选目录时不能沿用上一轮
                    # 的目录，否则相对路径会解析到上次选中的目录里。
                    from ...config.context import set_current_folder_ref

                    set_current_folder_ref(None)
                except Exception:
                    logger.debug(
                        "Failed to set session context for user %s",
                        user_id, exc_info=True,
                    )

            logger.info(
                "Handle agent query:\n%s",
                json.dumps(
                    {
                        "session_id": session_id,
                        "user_id": user_id,
                        "channel": channel,
                        "msgs_len": len(msgs) if msgs else 0,
                        "msgs_str": str(msgs)[:300] + "...",
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            )

            # U2 身份提示：让智能体知道"在跟谁说话"（查不到就退回只有 User ID）
            _speaker_name = None
            _speaker_role = None
            if user_id:
                try:
                    from ..user_store import get_user as _get_user

                    _u = _get_user(user_id) or {}
                    _dn = str(_u.get("display_name") or "").strip()
                    if _dn and _dn != user_id:
                        _speaker_name = _dn
                    _speaker_role = str(_u.get("role") or "").strip() or None
                except Exception:
                    pass

            env_context = build_env_context(
                session_id=session_id,
                user_id=user_id,
                channel=channel,
                working_dir=(
                    str(self.workspace_dir)
                    if self.workspace_dir
                    else str(WORKING_DIR)
                ),
                user_name=_speaker_name,
                user_role=_speaker_role,
                agent_id=self.agent_id,
            )

            # Get MCP clients from manager (hot-reloadable)
            mcp_clients = []
            if self._mcp_manager is not None:
                mcp_clients = await self._mcp_manager.get_clients()
                logger.warning(f"[MCP_DEBUG] Got {len(mcp_clients)} clients from mcp_manager")
            else:
                logger.warning(f"[MCP_DEBUG] _mcp_manager is None!")

            # Load agent-specific configuration
            agent_config = load_agent_config(self.agent_id)

            # ── W3 P0-1: 每请求运行参数 ContextVar 接线（native 轨）──
            # v1 曾在 react_agent 每请求设置这三个 ContextVar；native 轨从未
            # 设置 → shell_command_timeout / light_context 修剪在工具端恒回退
            # 默认值（假旋钮）。getattr 全程容错：旧配置缺字段不炸请求。
            from ...config.context import (
                set_current_recent_max_bytes,
                set_current_shell_command_timeout,
            )
            try:
                _running_cfg = getattr(agent_config, "running", None)
                if _running_cfg is not None:
                    _pruning = getattr(
                        getattr(_running_cfg, "light_context_config", None),
                        "tool_result_pruning_config",
                        None,
                    )
                    if _pruning is not None:
                        set_current_recent_max_bytes(
                            getattr(_pruning, "pruning_recent_msg_max_bytes", None),
                        )
                    set_current_shell_command_timeout(
                        getattr(_running_cfg, "shell_command_timeout", None),
                    )
            except Exception as _e:
                logger.warning(f"[Runner] per-request exec params not applied: {_e}")

            # ── Scene Agent Injection: 场景身份融合（核心！）──
            # 场景智能体作为"最重要的智能体要求"，融合到用户智能体中
            scene_id = None
            scene_name = None
            scene_prompt = None
            scene_skills = []
            scene_kb_names = []
            scene_tool_names = []
            scene_mcp_names = []
            scene_model_binding = {}
            
            # ⭐ 优先从 ChatSpec.scene_config 读取场景配置快照
            # 如果 ChatSpec 没有 scene_config，才从 request.input[0].metadata.scene_id 读取（向后兼容）
            try:
                # 尝试从 request.chat_id 获取 ChatSpec
                from ...config.session_context import get_current_chat_id
                ctx_chat_id = getattr(request, 'chat_id', None) or get_current_chat_id()
                cm_run = self._resolve_chat_manager()
                if ctx_chat_id and cm_run:
                    temp_chat = await cm_run.get_chat(ctx_chat_id)
                    if temp_chat and hasattr(temp_chat, 'scene_config') and temp_chat.scene_config:
                        scene_config_snapshot = temp_chat.scene_config
                        scene_id = temp_chat.scene_id
                        scene_name = scene_config_snapshot.get("name", "")
                        scene_prompt = scene_config_snapshot.get("system_prompt", "")
                        scene_skills = scene_config_snapshot.get("skills", [])
                        _bindings = scene_config_snapshot or {}
                        if isinstance(_bindings, dict):
                            scene_kb_names = [str(x) for x in (_bindings.get("knowledge_bases") or []) if x]
                            scene_tool_names = [str(x) for x in (_bindings.get("tools") or []) if x]
                            scene_mcp_names = [str(x) for x in (_bindings.get("mcp_servers") or []) if x]
                            _bound_model = _bindings.get("model") or {}
                            if isinstance(_bound_model, dict):
                                scene_model_binding = {
                                    str(mk): str(mv)
                                    for mk, mv in _bound_model.items() if mv
                                }
                        logger.info(f"[Scene] Loaded scene config from ChatSpec: scene_id={scene_id}, name={scene_name}, skills={scene_skills}")
            except Exception as e:
                logger.warning(f"[Scene] Failed to get scene_config from ChatSpec: {e}")
            
            # ⭐ 向后兼容：如果没有从 ChatSpec 获取到，尝试从 request.input[0].metadata 读取
            # 注意：msgs 是从 request.input 转换来的，转换过程可能丢失 metadata
            # 所以直接从 request.input[0].metadata 读取更可靠
            if not scene_id and hasattr(request, "input") and request.input:
                try:
                    first_msg = request.input[0]
                    if hasattr(first_msg, "metadata") and isinstance(first_msg.metadata, dict):
                        scene_id = first_msg.metadata.get("scene_id")

                        # ⭐ 兜底：真实场景链路里 metadata 常在转换中丢失（进场景只拿到 chat_id），
                        # 所以再从会话号/agent 号反推场景号，并用场景表校验后才采用。
                        # 没有 scene_id，下面的知识库/工具/MCP/模型绑定装配就整段不执行。
                        if not scene_id:
                            _cands: list[str] = []
                            for _raw in (
                                getattr(request, "session_id", None),
                                globals().get("session_id"),
                                getattr(request, "chat_id", None),
                                getattr(request, "agent_id", None),
                            ):
                                _s = str(_raw or "").strip()
                                if not _s:
                                    continue
                                _t = _s.split("?", 1)[0]
                                if _t.startswith("scene:"):
                                    _p = _t.split(":")
                                    _cands.append(_p[1] if len(_p) > 1 else "")
                                elif _t.startswith("scene-"):
                                    _p = _t.split("-")
                                    # scene-<scene_id>-<user>：场景号可能含 '-'，从最短到最长试
                                    _cands.extend(
                                        "-".join(_p[1:k]) for k in range(2, len(_p) + 1))
                                if _t and _t not in _cands:
                                    _cands.append(_t)
                            for _cand in [c for c in _cands if c]:
                                try:
                                    from ...services.scene_agent_service import (
                                        SceneAgentService as _SvcChk,
                                    )

                                    _chk = _SvcChk(data_dir=Path(WORKING_DIR)).get_scene(_cand)
                                except Exception:
                                    _chk = None
                                if _chk is not None:
                                    scene_id = _cand
                                    logger.info(
                                        "[Scene] scene_id=%s 由会话号/agent号反推并经场景表校验",
                                        scene_id,
                                    )
                                    break


                except Exception as e:
                    logger.warning(f"[Scene] Failed to get scene_id from request: {e}", exc_info=True)
            # ⭐ D1/B3.1: 场景表为唯一权威源 —— 每轮请求都读表（多轮粘性）。
            # ChatSpec 快照在场景编辑后不会刷新（scene_agent_service 无刷新逻辑），
            # 所以表优先于快照；表读失败才回退快照/文件，绝不阻断聊天。
            # §48 A1-3（2026-12-26）：_scene_authoritative_miss = 权威源明确
            # 「查无此场景」，此时禁止文件回退从孤儿目录捞人设复活（幽灵实证）。
            _scene_authoritative_miss = False
            if scene_id:
                try:
                    from ...services.scene_agent_service import SceneAgentService
                    _svc = SceneAgentService(data_dir=Path(WORKING_DIR))
                    _db_scene = _svc.get_scene(scene_id)
                    if _db_scene:
                        scene_name = _db_scene.name or scene_name
                        _table_prompt = (_db_scene.system_prompt or "").strip()
                        if _table_prompt:
                            scene_prompt = _table_prompt
                        _table_skills = [s for s in (_db_scene.skills or []) if s]
                        if _table_skills:
                            scene_skills = _table_skills
                        _bindings = _db_scene.model_dump()
                        if isinstance(_bindings, dict):
                            scene_kb_names = [str(x) for x in (_bindings.get("knowledge_bases") or []) if x]
                            scene_tool_names = [str(x) for x in (_bindings.get("tools") or []) if x]
                            scene_mcp_names = [str(x) for x in (_bindings.get("mcp_servers") or []) if x]
                            _bound_model = _bindings.get("model") or {}
                            if isinstance(_bound_model, dict):
                                scene_model_binding = {
                                    str(mk): str(mv)
                                    for mk, mv in _bound_model.items() if mv
                                }
                        logger.info(
                            f"[Scene] Authoritative scene config from table: scene_id={scene_id}, "
                            f"name={scene_name}, skills={scene_skills}, "
                            f"prompt_len={len(scene_prompt or '')}"
                        )
                    else:
                        _scene_authoritative_miss = True
                        logger.info(f"[Scene] Scene {scene_id} not found in "
                                    f"table; file fallback disabled (ghost guard)")
                except Exception as e:
                    logger.warning(
                        f"[Scene] Table read failed for scene_id={scene_id}, "
                        f"fallback to snapshot: {e}"
                    )

            # ⭐ 如果有 scene_id，但没有场景配置快照，才加载场景智能体配置文件
            # （§48 A1-3：权威源明确查无 → 不从磁盘捞，防幽灵复活）
            if scene_id and not scene_prompt and not _scene_authoritative_miss:
                try:
                    # NOTE: no function-local imports here. `Path` (line 25) and
                    # `WORKING_DIR` (line 57) are module-level; re-importing them
                    # inside this function makes them local names for the whole
                    # function, so the earlier Path(WORKING_DIR) use at ~line 1082
                    # raises UnboundLocalError and the scene table read 100% fails.
                    scene_agent_dir = Path(WORKING_DIR) / "agents" / f"scene-{scene_id}"
                    
                    # 优先从 AGENTS.md 读取场景系统提示词
                    agents_md_path = scene_agent_dir / "AGENTS.md"
                    if agents_md_path.exists():
                        scene_prompt = agents_md_path.read_text(encoding="utf-8")
                        logger.info(f"[Scene] Loaded scene prompt from AGENTS.md: {len(scene_prompt)} chars")
                    
                    # 如果 AGENTS.md 不存在或为空，从 agent.json 读取（向后兼容）
                    if not scene_prompt:
                        scene_agent_path = scene_agent_dir / "agent.json"
                        if scene_agent_path.exists():
                            with open(scene_agent_path, "r", encoding="utf-8") as f:
                                scene_data = json.load(f)
                            
                            # 场景基本信息
                            scene_name = scene_data.get("name", "")
                            
                            # 场景智能体的 system_prompt 在 capabilities 下
                            capabilities = scene_data.get("capabilities", {})
                            scene_prompt = capabilities.get("system_prompt", "") or scene_data.get("system_prompt", "") or ""
                            
                            # 场景技能（优选，不是替换）
                            scene_skills = capabilities.get("skills", []) or scene_data.get("skills", []) or []
                            logger.info(f"[Scene] Loaded scene config from agent.json: name={scene_name}, skills={scene_skills}")
                    else:
                        # 从 agent.json 读取场景名称和技能
                        scene_agent_path = scene_agent_dir / "agent.json"
                        if scene_agent_path.exists():
                            with open(scene_agent_path, "r", encoding="utf-8") as f:
                                scene_data = json.load(f)
                            scene_name = scene_data.get("name", "")
                            scene_skills = scene_data.get("skills", []) or scene_data.get("capabilities", {}).get("skills", []) or []
                            _bindings = scene_data or {}
                            if isinstance(_bindings, dict):
                                scene_kb_names = [str(x) for x in (_bindings.get("knowledge_bases") or []) if x]
                                scene_tool_names = [str(x) for x in (_bindings.get("tools") or []) if x]
                                scene_mcp_names = [str(x) for x in (_bindings.get("mcp_servers") or []) if x]
                                _bound_model = _bindings.get("model") or {}
                                if isinstance(_bound_model, dict):
                                    scene_model_binding = {
                                        str(mk): str(mv)
                                        for mk, mv in _bound_model.items() if mv
                                    }
                    
                    if not scene_prompt:
                        logger.warning(f"[Scene] Scene agent has no system prompt: {scene_id}")
                except Exception as e:
                    logger.warning(f"[Scene] Failed to load scene config from file: {e}")
            
            # ── B: Scene shared memory (cross-user knowledge base) ──
            # DualLayerEvolution writes scene-level knowledge into
            # agents/scene-{scene_id}/MEMORY.md. That file is the scene's
            # shared brain: every member of the scene must see it, so it is
            # appended to the scene prompt. Capacity is already bounded by the
            # engine's trim, so this stays within the memory ceiling.
            if scene_id:
                try:
                    scene_memory_path = (
                        Path(WORKING_DIR) / "agents" / f"scene-{scene_id}" / "MEMORY.md"
                    )
                    if scene_memory_path.exists():
                        shared_memory = scene_memory_path.read_text(encoding="utf-8").strip()
                        if shared_memory:
                            scene_prompt = (
                                f"{scene_prompt}\n\n{shared_memory}"
                                if scene_prompt else shared_memory
                            )
                            logger.info(
                                f"[Scene] Injected shared memory for scene "
                                f"{scene_id}: {len(shared_memory)} chars"
                            )
                except Exception as e:
                    logger.warning(
                        f"[Scene] Shared memory read failed for {scene_id}: {e}"
                    )

            # ⭐ 将场景身份注入到 agent_config
            if scene_id and scene_prompt:
                # 1. 场景系统提示词作为"最重要的要求"前置
                if hasattr(agent_config, "scene_system_prompt"):
                    agent_config.scene_system_prompt = scene_prompt
                    logger.info(f"[Scene] Injected scene system prompt into agent_config")
                
                # 2. 场景名称（用于前端显示）
                if scene_name and hasattr(agent_config, "display_name"):
                    agent_config.display_name = scene_name
                    logger.info(f"[Scene] Set display name to '{scene_name}'")
                
                # (B1.2) 原"场景技能合并到 preferred_skills"分支已删除：
                # AgentProfileConfig 无 preferred_skills 字段，hasattr 恒 False，属死代码。
                # 场景技能现由 react_agent._register_skills 的 S1 必载注册处理。
                logger.info(f"[Scene] Scene identity merged: name={scene_name}, skills={scene_skills}, prompt_len={len(scene_prompt)}")

                # ⭐ 场景资源绑定（2026-11-30）：绑定 = 优先，不是排他。
                # 知识库带自动检索注入，工具/MCP 带优先声明；未绑定则整段跳过，
                # 行为与改造前逐字一致。任何异常静默降级，不阻断会话。
                _res_stats = {}
                try:
                    from ...services.scene_resources import (
                        assemble_scene_resources,
                        order_by_binding,
                    )

                    _res_block, _res_stats = assemble_scene_resources(
                        query=query,
                        scene_name=scene_name,
                        kb_names=scene_kb_names,
                        tool_names=scene_tool_names,
                        mcp_names=scene_mcp_names,
                        model_binding=scene_model_binding,
                        workspace_id=str(getattr(self, "agent_id", "") or ""),
                    )
                    if _res_block:
                        scene_prompt = (
                            (scene_prompt + "\n\n" + _res_block).strip()
                            if scene_prompt
                            else _res_block
                        )
                    if scene_mcp_names and mcp_clients:
                        mcp_clients = order_by_binding(
                            list(mcp_clients), scene_mcp_names,
                        )
                except Exception as _res_exc:  # pragma: no cover
                    logger.warning(
                        "[Scene-Resources] assembly failed (degraded): %s",
                        _res_exc,
                    )

            # Override agent language with user's language preference
            # This ensures LLM outputs in the user's preferred language
            try:
                from ..routers.user.user_preferences import _load_preferences
                prefs = _load_preferences(user_id)
                user_lang = prefs.language or "zh"
                if hasattr(agent_config, "language"):
                    agent_config.language = user_lang
                logger.debug(
                    f"Runner: using user language '{user_lang}' for "
                    f"user_id={user_id}"
                )
            except Exception as e:
                logger.debug(
                    f"Runner: failed to get user language, "
                    f"using agent default: {e}"
                )

            logger.debug(f"Enabled MCP: {mcp_clients}")

            # Build base request context
            base_request_context = {
                "session_id": session_id,
                "user_id": user_id,
                "channel": channel,
                "agent_id": self.agent_id,
                # v14 §批次2 chat_id 贯通（主链）：请求上下文必须带对话
                # 身份。判断中枢五岗的 scope 从这里取 chat_id，验收回填按
                # (chat_id, turn) 对账——此前这里没有 chat_id，一半以上
                # 台账行归不了因，闭环恒 0。取值三保险：请求显式值 →
                # 主链入口反查后写入的 ContextVar → 空（不编造）。
                "chat_id": str(
                    getattr(request, "chat_id", None)
                    or _get_ctx_chat_id()
                    or ""
                ),
            }
            
            # ── Scene Context: 将场景信息传入 request_context ──
            if scene_id and scene_prompt:
                base_request_context["scene_id"] = scene_id
                base_request_context["scene_name"] = scene_name
                base_request_context["scene_system_prompt"] = scene_prompt
                base_request_context["scene_skills"] = scene_skills
                if _res_stats:
                    base_request_context["scene_resource_stats"] = _res_stats
                base_request_context["scene_knowledge_bases"] = scene_kb_names
                base_request_context["scene_tools"] = scene_tool_names
                base_request_context["scene_mcp_servers"] = scene_mcp_names
                if scene_model_binding:
                    # 键名归一（2026-12-27）：管理台前端写 {provider,
                    # model_name}，但 API schema 文档标的是 {provider_id,
                    # model}——按文档走 API 的绑定会因键名对不上被消费端
                    # （native_agent/react_agent 只读 provider|model_provider、
                    # model_name|name）静默忽略、无声回落默认模型。此处统一
                    # 翻译，两种写法都认。
                    _smb = dict(scene_model_binding)
                    if not _smb.get("provider") and _smb.get("provider_id"):
                        _smb["provider"] = _smb["provider_id"]
                    if not _smb.get("model_name") and _smb.get("model"):
                        _smb["model_name"] = _smb["model"]
                    scene_model_binding = _smb
                    base_request_context["scene_model"] = scene_model_binding
                logger.info(f"[Scene] Scene context added to request_context: {scene_name}")

            # ── 节点级模型覆盖（企业版工作流 步骤/智能体节点 data.model）──
            # metadata.model_override = "provider/model"（企业版 step.py 下传）。
            # 命中即覆盖场景绑定写入 scene_model（节点级更具体、优先），复用
            # react_agent 现成消费通道（react_agent.py 的 _rc.get("scene_model")
            # → create_model_and_formatter_from_ref）；未配置时零行为变化。
            # 独立于 if scene_id 块：无场景绑定的节点也能单独指定模型。
            try:
                if hasattr(request, "input") and request.input:
                    _ov_msg = request.input[0]
                    _ov_md = getattr(_ov_msg, "metadata", None)
                    if isinstance(_ov_md, dict):
                        _ov = str(_ov_md.get("model_override") or "").strip()
                        if _ov and "/" in _ov:
                            _ov_p, _ov_m = _ov.split("/", 1)
                            _ov_p, _ov_m = _ov_p.strip(), _ov_m.strip()
                            if _ov_p and _ov_m:
                                base_request_context["scene_model"] = {
                                    "provider": _ov_p,
                                    "model_name": _ov_m,
                                }
                                logger.info(
                                    "[SceneModel] 节点级模型覆盖生效: %s", _ov)
                        # §50.1（2026-12-27）节点级系统提示词覆盖：企业版
                        # 工作流步骤节点 data.system_prompt 经 metadata 下传，
                        # 命中即覆盖场景人设（节点级 > 场景级），消费端是
                        # agent_business._build_sys_prompt 读的同一键。
                        _ov_sys = str(_ov_md.get("system_prompt_override") or "").strip()
                        if _ov_sys:
                            base_request_context["scene_system_prompt"] = _ov_sys
                            logger.info(
                                "[SceneModel] 节点级系统提示词覆盖生效（%d 字）",
                                len(_ov_sys))
            except Exception as _ov_exc:  # noqa: BLE001
                logger.warning("[SceneModel] 节点级模型覆盖解析失败: %s", _ov_exc)

            # ── 从 auth middleware 注入 role（用于记忆配额等多用户场景）──
            _role = getattr(getattr(request, "state", None), "role", None)

            # ── Fallback: 非HTTP渠道(WeCom等)通过 workspace owner 获取角色 ──
            # 链路: request.state.role → workspace.resolved_role → workspace.owner 的 user role → 默认 'user'
            if not _role and getattr(self, "_workspace", None):
                _ws = self._workspace
                _role = getattr(_ws, "resolved_role", None) or "user"
                logger.info(
                    "Runner: resolved role from workspace '%s': %s",
                    getattr(_ws, "agent_id", "?"),
                    _role,
                )

            if _role:
                base_request_context["role"] = _role
                # 同步写入 context 供下游 tool_guard / workspace_guard 使用
                try:
                    from ...config.session_context import set_current_user_role
                    set_current_user_role(_role)
                except Exception:
                    pass
                try:
                    from ...config.context import set_current_user_role as _set_ctx_role
                    _set_ctx_role(_role)
                except Exception:
                    pass

            # Extract root_session_id from request payload (agent chat)
            payload_root_session = getattr(request, "root_session_id", "")
            if payload_root_session and isinstance(payload_root_session, str):
                base_request_context["root_session_id"] = payload_root_session
                set_current_root_session_id(payload_root_session)
                root_preview = (
                    payload_root_session[:12]
                    if len(payload_root_session) >= 12
                    else payload_root_session
                )
                logger.debug(
                    "Runner: using root_session_id from payload: %s",
                    root_preview,
                )
            else:
                # Current session is the root
                base_request_context["root_session_id"] = session_id
                set_current_root_session_id(session_id)
                session_preview = (
                    session_id[:12] if len(session_id) >= 12 else session_id
                )
                logger.debug(
                    "Runner: current session is root: %s",
                    session_preview,
                )

            # Mission Mode: /mission
            _ws = self.workspace_dir or WORKING_DIR
            mission_info: dict | None = None

            mission_result = await maybe_handle_mission_command(
                query=query,
                msgs=msgs,
                workspace_dir=_ws,
                agent_id=self.agent_id,
                rewrite_fn=self._rewrite_last_message_text,
                session_id=session_id,
            )
            if is_msg(mission_result):
                yield to_runtime_blocks(mission_result), True
                return
            if isinstance(mission_result, dict):
                mission_info = mission_result

            # Active mission: auto-detect follow-up messages
            # (e.g., user confirms PRD without typing /mission again)
            if mission_info is None:
                mission_info = detect_active_mission_phase(
                    _ws,
                    session_id=session_id,
                )

            # Mission Mode: inject context reminder for active mission
            if mission_info is not None:
                # Inject context reminder for active mission
                loop_dir = mission_info.get("loop_dir", "")
                phase = mission_info.get("mission_phase", 1)
                if phase == 1:
                    refresher = (
                        f"[Mission active — dir: `{loop_dir}`]\n"
                        f"You are in Mission Phase 1 (PRD review). "
                        f"The user's message follows.\n"
                        f"If the user is confirming the PRD, update "
                        f"`{loop_dir}/loop_config.json` setting "
                        f"`current_phase` to `execution_confirmed`.\n"
                        f"If the user requests changes, modify "
                        f"prd.json.\n---\n"
                    )
                elif phase == 2:
                    refresher = (
                        f"[Mission active — dir: `{loop_dir}`]\n"
                        f"You are in Mission Phase 2 (execution). "
                        f"The user's follow-up message follows.\n"
                        f"Continue the worker → verifier pipeline. "
                        f"Check prd.json progress and dispatch workers "
                        f"for remaining stories.\n---\n"
                    )
                else:
                    refresher = f"[Mission active — dir: `{loop_dir}`]\n---\n"
                original = query or ""
                self._rewrite_last_message_text(
                    msgs,
                    refresher + original,
                )

            # --- Plan Mode ------------------------------------------
            plan_notebook = None
            # 计划模式默认开（2026-11-12 D4 拍板）。此前这里按 False 兜底，而管理台/
            # 计划接口按 True 兜底：没配过 plan 段的老智能体在界面上显示「已开」，
            # 运行时却不挂 PlanNotebook，计划永远不产生、计划卡片也就永远不出现。
            # 两把尺子必须合成一把：没配过 = 开；显式写了 enabled 才以其为准。
            plan_cfg = getattr(agent_config, "plan", None)
            plan_enabled = True if plan_cfg is None else bool(getattr(plan_cfg, "enabled", True))
            if plan_enabled:
                try:
                    # B7 Stage2 阶段2（2026-12-25）：native 轨不注册 v1 计划工具，
                    # 真 PlanNotebook 无人驱动、随后又被 TasksPlanAdapter 顶掉，属死
                    # 代码——已删。计划唯一真值是 agent 原生 tasks_context（builder
                    # basic 组 TaskCreate/TaskUpdate 写入），由 TasksPlanAdapter 桥接
                    # 计划卡广播与持久化链。下方闭包（_safe_plan_change 等）保留，
                    # 适配器在 B5甲 段复用。hint_gen 绑定一并删除（native 走
                    # adapter.current_plan，不读 SimplePlanToHint）。

                    # Detect /plan <description> and set gate
                    if query and query.strip().lower().startswith("/plan "):
                        plan_desc = query.strip()[6:].strip()
                        if plan_desc:
                            # B7 Stage2 阶段2：v1 计划工具闸在 native 恒不生效
                            # （中间件读 adapter，无 _plan_tool_gate；native 也不
                            # 注册 v1 计划工具），删除死 set_plan_gate；/plan 真正
                            # 活着的副作用是改写末条消息，保留。
                            self._rewrite_last_message_text(
                                msgs,
                                plan_desc,
                            )
                            logger.info(
                                "Plan mode: /plan desc rewritten, desc=%s",
                                plan_desc[:60],
                            )

                    # Register SSE broadcast hook + state tracking
                    from ...plan.broadcast import broadcast_plan_update
                    from ...plan.schemas import plan_to_response

                    def _plan_session_keys() -> list[str]:
                        """Session keys this plan must be reachable by.

                        The runtime addresses a session by ``session_id``
                        (e.g. ``console:admin``) while the UI addresses a chat
                        by the ChatSpec UUID. Registering both keeps
                        ``GET /plan/current`` from missing the live cache
                        every time the caller queries by chat id.
                        """
                        keys: list[str] = []
                        if session_id:
                            keys.append(session_id)
                        try:
                            chat_id = getattr(chat, "id", None)
                        except Exception:
                            chat_id = None
                        if chat_id:
                            cid = str(chat_id)
                            if cid not in keys:
                                keys.append(cid)
                        return keys

                    def _finished_plan_snapshot(nb):
                        """Final plan snapshot once ``finish_plan`` cleared it."""
                        from coapis.plan.lifecycle import (
                            finished_plan_snapshot,
                        )

                        return finished_plan_snapshot(nb)

                    def _finished_plan_snapshots(nb):
                        """All finished plans this notebook can still see."""
                        try:
                            from coapis.plan.lifecycle import (
                                finished_plan_snapshots,
                            )

                            return finished_plan_snapshots(nb)
                        except Exception:
                            logger.warning(
                                "Finished-plan snapshot failed",
                                exc_info=True,
                            )
                            return []

                    def _log_task_exception(task):
                        """记录被丢弃的后台任务异常。

                        这类任务没人 await，异常默认只会在事件循环里留下
                        "Task exception was never retrieved"。挂上回调，
                        至少能在日志里看到案发现场。
                        """
                        if task.cancelled():
                            return
                        exc = task.exception()
                        if exc is not None:
                            logger.warning(
                                "Plan persistence task failed",
                                exc_info=exc,
                            )

                    def _persist_notebook(nb):
                        """把计划本整体写回 session store。

                        这是跨轮恢复的唯一通路：agentscope 不把
                        ``plan_notebook`` 当注册状态，``agent.state_dict()``
                        里没有它，不显式落盘的话下一轮（典型就是用户回复
                        "确认"那一轮）永远恢复不出进行中的计划。
                        """
                        if chat is None or nb is None:
                            return
                        try:
                            from coapis.plan.lifecycle import (
                                notebook_state_payload,
                            )

                            payload = notebook_state_payload(nb)
                        except Exception:
                            logger.warning(
                                "plan notebook snapshot failed",
                                exc_info=True,
                            )
                            return
                        # 任务意图锚点随计划本落盘（2026-12-12 批次1）：
                        # 锚点与计划本生死绑定，恢复侧在计划恢复时一起装回。
                        try:
                            from coapis.plan.anchor import attach_to_payload

                            payload = attach_to_payload(
                                payload,
                                getattr(agent, "_intent_anchor", None),
                            )
                        except Exception:
                            logger.debug(
                                "intent anchor attach skipped",
                                exc_info=True,
                            )
                        if not payload:
                            return

                        async def _write_nb() -> None:
                            await self.session.update_session_state(
                                session_id=chat.id,
                                user_id=user_id,
                                key="agent.plan_notebook",
                                value=payload,
                                create_if_not_exist=True,
                            )

                        try:
                            task = asyncio.create_task(_write_nb())
                            task.add_done_callback(_log_task_exception)
                            _qp_persist_tasks.append(task)
                        except RuntimeError:
                            logger.warning(
                                "No running loop; plan notebook not saved",
                            )

                    def _persist_finished_plans(snapshots):
                        """Durable copy of every finished plan of this chat.

                        A session plans repeatedly; keeping only the last
                        snapshot made earlier plans vanish from the UI, which
                        is exactly the complaint "刷新后看不到做过的计划".
                        The merged list lives in ``agent.coapis_finished_plans``
                        while ``agent.coapis_finished_plan`` keeps the newest
                        entry for older clients. ``load_session_state`` runs
                        with ``strict=False`` and ignores both unknown keys.
                        """
                        if not snapshots or chat is None:
                            return
                        try:
                            loop = asyncio.get_running_loop()
                        except RuntimeError:
                            return

                        async def _write():
                            try:
                                from coapis.plan.lifecycle import (
                                    FINISHED_PLAN_KEY,
                                    FINISHED_PLANS_KEY,
                                    merge_finished_plan_snapshots,
                                )

                                states = await self.session.get_session_state_dict(
                                    session_id=chat.id,
                                    user_id=user_id,
                                )
                                agent_state = states.get("agent") or {}
                                existing = agent_state.get(FINISHED_PLANS_KEY)
                                if not existing:
                                    legacy = agent_state.get(FINISHED_PLAN_KEY)
                                    if isinstance(legacy, dict) and legacy:
                                        existing = [legacy]
                                merged = merge_finished_plan_snapshots(
                                    existing,
                                    [s for s in snapshots if s.get("finished")],
                                )
                                if not merged:
                                    return
                                await self.session.update_session_state(
                                    session_id=chat.id,
                                    key=f"agent.{FINISHED_PLANS_KEY}",
                                    value=merged,
                                    user_id=user_id,
                                    create_if_not_exist=True,
                                )
                                await self.session.update_session_state(
                                    session_id=chat.id,
                                    key=f"agent.{FINISHED_PLAN_KEY}",
                                    value=merged[-1],
                                    user_id=user_id,
                                    create_if_not_exist=True,
                                )
                            except Exception:
                                logger.warning(
                                    "Failed to persist finished plans",
                                    exc_info=True,
                                )

                        try:
                            task = loop.create_task(_write())
                            _qp_persist_tasks.append(task)
                        except Exception:
                            logger.warning(
                                "Finished-plan persist task skipped",
                                exc_info=True,
                            )
                    def _on_plan_change(  # pylint: disable=protected-access
                        nb,
                        plan,
                    ):
                        had_plan = getattr(nb, "_qp_had_plan", False)
                        prev_id = getattr(nb, "_qp_prev_plan_id", None)
                        plan_data = None

                        if plan is not None:
                            cur_id = plan.id
                            if not had_plan or cur_id != prev_id:
                                nb._plan_just_mutated = True
                            nb._qp_prev_plan_id = cur_id
                            plan_data = plan_to_response(plan).model_dump()
                            nb._qp_last_plan_data = plan_data
                        else:
                            if had_plan:
                                nb._plan_recently_finished = True
                            nb._qp_prev_plan_id = None
                            plan_data = _finished_plan_snapshot(nb)
                        # 每次计划变化都落盘。模型若没调用 finish_plan，
                        # 这是刷新后仍能看见这份计划的唯一机会；落盘按
                        # ChatSpec id 走，保证会话之间互不串。
                        _persist_finished_plans(_finished_plan_snapshots(nb))
                        _persist_notebook(nb)
                        nb._qp_had_plan = plan is not None

                        payload = {
                            "type": "plan_update",
                            "plan": plan_data,
                        }
                        broadcast_plan_update(
                            self.agent_id,
                            payload,
                            session_id=session_id,
                            session_ids=_plan_session_keys(),
                        )
                        # 授权域按运行时会话键发牌，而前端确认用的是聊天
                        # UUID：把两个键并到同一条授权域上，否则确认请求
                        # 永远找不到那条待确认记录（确认链路断在这）。
                        try:
                            from ...plan.scope import add_scope_aliases

                            add_scope_aliases(
                                session_id,
                                _plan_session_keys(),
                            )
                        except Exception:  # pragma: no cover
                            logger.debug(
                                "plan scope alias failed",
                                exc_info=True,
                            )

                    def _safe_plan_change(nb, plan):
                        """计划钩子的最后一道闸：异常绝不允许外溢。

                        agentscope 的 ``_trigger_plan_change_hooks`` 不做
                        任何兜底，钩子里抛出的异常会直接变成工具调用的失
                        败往上抛，把整轮对话打断在前端最初那一帧。计划相
                        关的故障只该丢计划功能，不该丢整轮对话。
                        """
                        try:
                            return _on_plan_change(nb, plan)
                        except Exception:
                            logger.warning(
                                "plan change hook failed (swallowed)",
                                exc_info=True,
                            )
                            return None

                    # B7 Stage2 阶段2：不在死 notebook 上注册 hook；适配器在
                    # B5甲 段对 TasksPlanAdapter 注册同一 _safe_plan_change（活）。
                except Exception:
                    logger.warning(
                        "Failed to set up plan change hooks",
                        exc_info=True,
                    )
                    plan_notebook = None

            # 场景身份已在 request_context 中传递，由 CoApisAgent._build_sys_prompt() 注入
            agent = CoApisAgent(
                agent_config=agent_config,
                env_context=env_context,
                mcp_clients=mcp_clients,
                memory_manager=self.memory_manager,
                context_manager=self.context_manager,
                request_context=base_request_context,
                workspace_dir=self.workspace_dir,
                task_tracker=self._task_tracker,
                plan_notebook=plan_notebook,
            )
            await agent.register_mcp_clients()
            # MCP 工具计数要认两种形态：compat toolkit 的 tools 字典带
            # mcp_ 前缀；原生 toolkit（W2.0 起）MCP 客户端挂在
            # ToolGroup.mcps（工具动态展开，无静态字典）。旧探针只数前者，
            # 原生轨注册成功也误报 [MCP_BROKEN]（2026-12-27 实测）。
            mcp_tool_count = 0
            if hasattr(agent, "toolkit") and agent.toolkit:
                _tk = agent.toolkit
                mcp_tool_count = len(
                    [t for t in (getattr(_tk, "tools", None) or {}) if t.startswith("mcp_")],
                )
                if mcp_tool_count == 0:
                    mcp_tool_count = sum(
                        len(getattr(g, "mcps", None) or [])
                        for g in (getattr(_tk, "tool_groups", None) or [])
                    )
            _all_names = sorted((agent.toolkit.tools or {}).keys()) if hasattr(agent, "toolkit") and agent.toolkit else []
            logger.warning(
                f"[MCP_DEBUG] register_mcp_clients done: mcp_clients={len(mcp_clients)}, toolkit_mcp_tools={mcp_tool_count}, total_tools={len(_all_names)}"
            )
            logger.warning(f"[MCP_DEBUG] ALL_TOOL_NAMES: {_all_names}")
            # 基础保障（2026-12-24）：配了 MCP 客户端却 0 工具入册 = 注册链路断裂，
            # 必须显式报警（旧 no-op 缺口曾让 OA 17 工具静默丢失数月无人察觉）。
            if mcp_clients and mcp_tool_count == 0:
                logger.error(
                    "[MCP_BROKEN] %d MCP client(s) configured but 0 tools in "
                    "toolkit — registration chain is broken; model cannot see "
                    "MCP tools", len(mcp_clients),
                )
                # 2026-12-27: MCP 健康状态入 dep_hub 状态表，
                # 控制台「依赖与安装」面板可见（原来只在日志里）
                try:
                    from coapis.utils.dep_hub import record_event as _dep_record

                    _names = ",".join(
                        sorted(
                            str(getattr(c, "name", "") or "") for c in mcp_clients
                        )
                    ) or "unknown"
                    _dep_record(
                        "mcp",
                        _names,
                        "broken",
                        f"{len(mcp_clients)} client(s) registered but 0 tools exposed",
                        actor="runner",
                    )
                except Exception:
                    pass
            agent.set_console_output_enabled(enabled=False)

            # ── B5 甲：native 轨计划适配（tasks_context = 计划唯一真值）──
            # 上面 v1 notebook 照常构造（共享闭包段的持久化/归档/广播函数
            # 由适配器 hook 复用），但 native 轨不注册 v1 计划工具，notebook
            # 无人驱动；真计划活在 agent 的原生 AgentState.tasks_context
            # （builder basic 组的 TaskCreate/TaskUpdate 写入）。这里把
            # notebook 换成 TasksPlanAdapter：runner 的持久化链
            # （notebook_state_payload / finally 兜底落盘 / turn_plan_snapshot /
            # 恢复链 / 轮末退役）按 notebook 契约消费适配器，全部零改动；
            # 钩子在轮次边界统一触发（见 finally 的 refresh 收口）。
            try:
                if plan_enabled:
                    from coapis.plan.tasks_adapter import TasksPlanAdapter

                    _plan_adapter = TasksPlanAdapter(agent)
                    try:
                        _safe_plan_change  # noqa: B018 - 存在性检查
                        _plan_adapter.register_plan_change_hook(
                            "broadcast",
                            _safe_plan_change,
                        )
                    except NameError:
                        logger.warning(
                            "plan broadcast closures unavailable; "
                            "tasks adapter runs persist-only",
                        )
                    agent.plan_notebook = _plan_adapter
                    plan_notebook = _plan_adapter
                    logger.info(
                        "B5甲: native plan adapter active "
                        "(tasks_context = plan source of truth)",
                    )
            except Exception:
                logger.warning(
                    "TasksPlanAdapter setup failed (plan cards degraded)",
                    exc_info=True,
                )

            # ── v19 P1-5：本轮用户点名技能（biz_params.skills → meta → msg.metadata） ──
            # 与 selected_files 同一条透传链。取到后交给 agent 在"命中即装"入口
            # 直装（跳过关键词/判官），台账记 origin=user_picked 单列。
            # 只作用本轮：agent 实例每轮新建（此处即新建），无需额外清理。
            try:
                _picked: list[str] = []
                _src_msgs = msgs if isinstance(msgs, list) else []
                if not _src_msgs and isinstance(request.input, list) and request.input:
                    # meta 由通道写进原始 request.input，转换后可能丢失
                    _src_msgs = request.input
                for _m in _src_msgs:
                    _md = getattr(_m, "metadata", None)
                    if isinstance(_md, dict) and _md.get("picked_skills"):
                        _picked = [
                            str(s).strip()
                            for s in (_md.get("picked_skills") or [])
                            if isinstance(s, str) and str(s).strip()
                        ][:3]
                        if _picked:
                            break
                if _picked:
                    agent._picked_skills = _picked
                    logger.warning(
                        "[Skill] 本轮用户点名技能=%s（跳过关键词/决策模型，台账 origin=user_picked）",
                        _picked,
                    )
            except Exception as e:  # pragma: no cover - 防御性
                logger.debug("Picked-skills extraction skipped: %s", e)

            # ToolManager: pre-equip the tool groups whose keywords match the
            # incoming query, so step 1 already carries the tools the task
            # needs. Step-1 only — the model's own reset_equipped_tools call
            # re-derives the active set from scratch (absolute semantics).
            try:
                pre_equipped = agent.apply_query_preactivation(query or "")
                if pre_equipped:
                    logger.debug(
                        "Pre-equipped tool groups: %s",
                        ", ".join(pre_equipped),
                    )
            except Exception as e:  # pragma: no cover - defensive
                logger.debug("Tool group pre-activation skipped: %s", e)
            
            # (B1.2) 原"Scene Skills Injection"块已删除：场景技能在 agent 构建期已由
            # _register_skills 全量进 toolkit.skills（§1.5 实证），运行期注入循环恒为空操作。
            # 场景技能现经 base_request_context["scene_skills"] 传给 react_agent 处理。

            logger.debug(
                f"Agent Query msgs {msgs}",
            )

            name = "New Chat"
            if len(msgs) > 0:
                content = msgs[0].get_text_content()
                if content:
                    name = msgs[0].get_text_content()[:10]
                else:
                    name = "Media Message"

            logger.debug(
                f"DEBUG chat_manager status: "
                f"_chat_manager={self._chat_manager}, "
                f"is_none={self._chat_manager is None}, "
                f"agent_id={self.agent_id}",
            )

            # Use the workspace's own ChatManager (physical isolation).
            # Each agent's ChatManager reads from its own workspace directory.
            effective_cm = self._resolve_chat_manager()
            # Prefer chat_id from request (passed via channel_meta)
            # to match the exact chat. Contextvars don't propagate
            # to background tasks, so request.chat_id is more reliable.
            from ...config.session_context import get_current_chat_id
            ctx_chat_id = getattr(request, 'chat_id', None) or get_current_chat_id()
            if effective_cm is not None:
                if ctx_chat_id:
                    chat = await effective_cm.get_chat(ctx_chat_id)
                if chat is None:
                    chat = await effective_cm.get_or_create_chat(
                        session_id,
                        user_id,
                        channel,
                        name=name,
                        agent_id=self.agent_id,
                    )
                logger.debug(f"Runner: Got chat: {chat.id}")
            elif ctx_chat_id:
                logger.error(
                    "ChatManager is None! chat_id=%s session_id=%s "
                    "agent_id=%s — refusing to run this turn because "
                    "the assistant reply could not be persisted to "
                    "chat history (it would vanish on refresh).",
                    ctx_chat_id,
                    session_id,
                    self.agent_id,
                )
                raise RuntimeError(
                    f"ChatManager unavailable for agent '{self.agent_id}' "
                    f"(chat_id={ctx_chat_id}); the assistant reply "
                    "cannot be saved to chat history.",
                )
            else:
                # D6（2027-01-01 体检批）：调用方可声明本轮不登记聊天会话
                # （如工作流步骤轮跑在无聊天管理器的运行空间）。声明了就
                # 降级为 info——这是预期行为，不是初始化 bug，不该每轮刷 ERROR。
                _no_chat = (request.get("no_chat_register")
                            if isinstance(request, dict)
                            else getattr(request, "no_chat_register", False))
                if _no_chat:
                    logger.info(
                        "Chat persistence not required for this turn "
                        "(caller declared); skipping chat registration "
                        "(agent_id=%s session_id=%s)",
                        self.agent_id, session_id,
                    )
                else:
                    logger.error(
                        "ChatManager is None! Cannot auto-register chat for "
                        f"session_id={session_id} (agent_id={self.agent_id}); "
                        "history loading and message persistence are "
                        "disabled for this turn.",
                    )

            # Skill info (/<name> without input) is display-only
            if mission_info is None:
                skill_response = self._maybe_inject_skill(
                    query,
                    msgs,
                    agent.toolkit.skills,
                )
                if skill_response is not None:
                    yield to_runtime_blocks(skill_response), True
                    return

            # Ensure session file has a valid plan_notebook dict
            # to prevent TypeError/KeyError during load_state_dict
            # Use chat.id (UUID) as session key for per-chat isolation
            if chat is not None and plan_notebook is not None:
                try:
                    _states = await self.session.get_session_state_dict(
                        session_id=chat.id,
                        user_id=user_id,
                        allow_not_exist=True,
                    )
                    _agent_st = _states.get("agent", {})
                    _nb_val = _agent_st.get("plan_notebook")
                    if _agent_st and (
                        "plan_notebook" not in _agent_st
                        or not isinstance(_nb_val, dict)
                    ):
                        await self.session.update_session_state(
                            session_id=chat.id,
                            key="agent.plan_notebook",
                            value=plan_notebook.state_dict(),
                            user_id=user_id,
                            create_if_not_exist=False,
                        )
                except Exception:
                    logger.debug(
                        "Pre-populate plan_notebook skipped",
                        exc_info=True,
                    )

            if chat is not None:
                try:
                    await self.session.load_session_state(
                        session_id=chat.id,
                        user_id=user_id,
                        agent=agent,
                    )
                except KeyError as e:
                    # ``SafeJSONSession`` loads with ``strict=False``, so a
                    # KeyError here means the file carries a *value* the module
                    # cannot restore -- not a module the file omits.  Logging it
                    # as "state schema mismatch" made a routine old-file load
                    # look like data loss and hid the real cause.
                    logger.warning(
                        "load_session_state skipped (unrestorable state "
                        "value): %s; the session starts from a fresh context "
                        "and saves on completion",
                        e,
                    )
                # 2026-11-20 治本：摘掉 console 通道预写的占位用户消息，
                # 否则后台压缩落库会把同一句话写成两条（见 _drop_pre_persisted_placeholder）。
                _drop_pre_persisted_placeholder(agent, _get_last_user_text(msgs))
                # 2026-12-15 更正：plan_notebook 是 StateModule，self.plan_notebook=
                # 赋值即被 __setattr__ 登记进 agent._module_dict，所以上面
                # load_session_state(agent=agent) 已把上一轮 current_plan 无条件装了
                # 回来——旧注释"load_session_state 既不保存也不恢复它"是错的。
                # 下面这道门禁必须在判"不续"时显式清掉 current_plan，僵尸计划
                # 才不会绕过 plan_resume_allowed 混进本轮；门禁放行（确认/继续）
                # 时才走下面的 restore 显式恢复。
                if plan_notebook is not None:
                    try:
                        from coapis.plan.lifecycle import (
                            plan_resume_allowed,
                            restore_notebook_state,
                        )

                        _st = await self.session.get_session_state_dict(
                            session_id=chat.id,
                            user_id=user_id,
                        )
                        # get_session_state_dict 返的是整个文件
                        # （{"agent": {...}}），计划本存在 agent.plan_notebook 下。
                        # 早先在这里直接 .get("plan_notebook") 永远拿到 None，
                        # 恢复静默失效——这一步必须有日志，不能再哑掉。
                        _saved_nb = (_st.get("agent") or {}).get("plan_notebook")
                        # 上一轮的计划不再无条件继承。实测它会把上一件事的授权域带进
                        # 本轮替新任务放行工具，收口还会把不相干的步骤勾成"已完成"。
                        # 只有"确认 / 继续"这类回应才把计划续下来；另起一件事就留在上一轮。
                        _resume_ok, _resume_why = plan_resume_allowed(
                            _saved_nb,
                            _get_last_user_text(msgs) or "",
                        )
                        if not _resume_ok and _saved_nb:
                            logger.info(
                                "plan_notebook 不跨轮继承: 原因=%s 旧计划=%s 状态=%s",
                                _resume_why,
                                ((_saved_nb.get("current_plan") or {}).get("name") or "")[:40],
                                (_saved_nb.get("current_plan") or {}).get("state"),
                            )
                        # 门禁判"不续"：把 load_session_state 越门装回来的旧计划
                        # 清掉——plan_notebook 是 StateModule，agent.load_state_dict
                        # 已无条件恢复了它；不清掉就会被 adopt_resumed_plan 认领
                        # 并发出 at_the_end 提示污染模型（2026-12-15 僵尸事故）。
                        if (
                            not _resume_ok
                            and getattr(plan_notebook, "current_plan", None)
                            is not None
                        ):
                            logger.info(
                                "plan_notebook 清除越门恢复的旧计划: name=%s",
                                (getattr(plan_notebook.current_plan, "name", "")
                                 or "")[:40],
                            )
                            plan_notebook.current_plan = None
                        if _resume_ok and restore_notebook_state(
                            plan_notebook,
                            _saved_nb,
                        ):
                            # 任务意图锚点随计划本一起恢复（2026-12-12 批次1）。
                            # 新话题时 plan_resume_allowed 已判不续，锚点也不装回
                            # ——新任务从头建锚点，避免旧目标污染本轮。
                            try:
                                from coapis.plan.anchor import anchor_from_payload

                                _saved_anchor = anchor_from_payload(_saved_nb)
                                if _saved_anchor is not None:
                                    agent._intent_anchor = _saved_anchor
                                    agent._hub_goal = _saved_anchor.as_goal_text()
                                    logger.info(
                                        "intent anchor restored across turns: "
                                        "turns=%s corrections=%d",
                                        _saved_anchor.turn_count,
                                        len(_saved_anchor.corrections),
                                    )
                            except Exception:
                                logger.debug(
                                    "intent anchor restore skipped",
                                    exc_info=True,
                                )
                            _restored = plan_notebook.current_plan
                            logger.info(
                                "plan_notebook restored across turns: "
                                "name=%s state=%s steps=%s",
                                getattr(_restored, "name", ""),
                                getattr(_restored, "state", ""),
                                len(getattr(_restored, "subtasks", None) or []),
                            )
                            # 工具注册发生在计划恢复之前（agent 在 load_session_state
                            # 之前就建好了），所以 react_agent 里"有恢复的计划就配
                            # 簿记工具"那条判断当时看不到计划。必须在这里补配，否则
                            # 这一轮模型调 update_subtask_state 直接
                            # FunctionNotFoundError，卡片步骤永远 0/3。
                            _equip = getattr(
                                agent,
                                "_equip_lazy_plan_tools",
                                None,
                            )
                            if callable(_equip):
                                try:
                                    _equip("restored plan")
                                except Exception:
                                    logger.warning(
                                        "lazy plan tools equip failed",
                                        exc_info=True,
                                    )
                        else:
                            # 没恢复成功也要说清楚：否则"跨轮恢复"又一次变成
                            # 静默失效，排查时没有任何线索。
                            _cur = (
                                _saved_nb.get("current_plan")
                                if isinstance(_saved_nb, dict)
                                else None
                            )
                            logger.info(
                                "plan_notebook not restored: has_saved=%s "
                                "current_plan=%s state=%s",
                                isinstance(_saved_nb, dict),
                                bool(_cur),
                                (_cur or {}).get("state"),
                            )
                    except Exception:
                        logger.warning(
                            "plan_notebook restore failed",
                            exc_info=True,
                        )
            session_state_loaded = True

            # Rebuild system prompt so it always reflects the latest
            # AGENTS.md / SOUL.md / PROFILE.md, not the stale one saved
            # in the session state.
            agent.rebuild_sys_prompt()

            # Snapshot memory length BEFORE processing so we can extract
            # only the NEW messages afterwards (includes tool_call, tool_output,
            # reasoning, assistant — not just user + assistant text).
            _memory_snapshot_len = len(agent.memory.content) if agent.memory else 0

            # ── Inject file reference hint to agent.memory ──
            # This is dynamic (not persisted to chat history)
            # selected_files is passed through request.input[0].metadata
            # Note: msgs is converted from request.input by message_to_agentscope_msg
            # The conversion may lose metadata, so we check the original request.input
            selected_files = None
            
            # Try to get from request.input[0].metadata (original Message object)
            if request and hasattr(request, "input") and request.input:
                first_msg = request.input[0]
                if hasattr(first_msg, "metadata") and isinstance(first_msg.metadata, dict):
                    selected_files = first_msg.metadata.get("selected_files")
                    if selected_files:
                        logger.info(f"Found selected_files in request.input[0].metadata: {selected_files}")
            
            # Fallback: try to get from converted msgs[0] (Msg object)
            if not selected_files and msgs and len(msgs) > 0:
                first_msg = msgs[0]
                if hasattr(first_msg, "metadata") and isinstance(first_msg.metadata, dict):
                    selected_files = first_msg.metadata.get("selected_files")
                    if selected_files:
                        logger.info(f"Found selected_files in msgs[0].metadata: {selected_files}")
            
            # 归一化：外部 API 可能传字符串形态，先转成前端同形态再消费
            selected_files = _normalize_selected_files(selected_files)

            if selected_files and isinstance(selected_files, list) and len(selected_files) > 0:
                # 目录引用与文件引用分开（前端 type: "folder" | "file"）
                dir_refs = [f for f in selected_files if f.get("type") == "folder"]
                file_refs = [f for f in selected_files if f.get("type") != "folder"]

                hint_parts: list[str] = []

                if dir_refs:
                    # 目录引用必须给出"真实存在的绝对路径 + 真实存在的工具名"。
                    # 历史版本写的是 list_files（本项目没有这个工具），且只给
                    # `/公司制度` 这种虚拟相对路径，智能体只能靠猜（ls / glob /
                    # 相对路径反复试错），路径解析连续失败。
                    files_root = Path(self.workspace_dir or WORKING_DIR) / "files"
                    dir_list = ", ".join(
                        [
                            f"{f.get('name', 'unknown')} (绝对路径: "
                            f"{files_root / str(f.get('path', '')).strip('/')} )"
                            for f in dir_refs
                        ]
                    )
                    hint_parts.append(
                        f"[用户选择了以下目录：{dir_list}。这些是目录引用，不是单个文件，"
                        "不要直接读取目录本身。要查看目录内容，用 glob_search"
                        "（pattern=\"*\"，path 传上面的绝对路径）；要读其中某个文件，"
                        "用 read_file 并传该文件的绝对路径。"
                        "本次产出请写进该目录：写文件时相对路径即落在其中，"
                        "不要再自行设计目录层级。]"
                    )

                    # A1：目录引用 = 设置对话工作目录。
                    # shell / file_io / glob_search 的默认工作目录就是
                    # get_current_workspace_dir()，把它设成目录的真实绝对路径后，
                    # 相对路径直接在该目录内解析，智能体不再靠猜路径。
                    # 多目录时取第一个为主工作目录，其余仍由提示词列出绝对路径。
                    primary = files_root / str(dir_refs[0].get("path", "")).strip("/")
                    if primary.is_dir():
                        from ...config.session_context import (
                            set_current_workspace_dir as _set_wd,
                        )
                        from ...config.context import (
                            set_current_workspace_dir as _set_wd_legacy,
                            set_current_folder_ref,
                        )
                        # 目录引用记进专用上下文：react_agent 每次 reply 会把
                        # 工作目录重设回 agent 的 workspace，只有这个变量能
                        # 让目录引用活到工具调用；file_io 的相对路径也靠它
                        # 落在被引用的目录内。
                        set_current_folder_ref(primary)
                        _set_wd(primary)
                        _set_wd_legacy(primary)
                        logger.info(
                            f"[A1] 工作目录已设为目录引用: {primary}"
                        )
                    else:
                        logger.warning(
                            f"[A1] 目录引用路径不存在，未设置工作目录: {primary}"
                        )

                if file_refs:
                    # 文件引用必须给"真实存在的绝对路径"。旧写法只给
                    # `(path: /x.docx)` 这种磁盘上不存在的路径，智能体只能猜
                    # → read_file 读到 ZIP 二进制、doc_reader 报"文件不存在"。
                    # 目录引用分支早已按绝对路径给，文件分支补齐同一标准。
                    from ...agents.utils.message_processing import (
                        _lookup_uploaded_file,
                    )

                    files_root = Path(self.workspace_dir or WORKING_DIR) / "files"
                    _ref_desc: list[str] = []
                    _lost_names: list[str] = []
                    # v29 · P1-1：本轮解析成功的 (展示名, 绝对路径)，
                    # 循环后按轮号盖进资源台账（见下方 stamp 块）。
                    _stamp_entries: list = []
                    for _f in file_refs:
                        _name = str(_f.get("name") or "unknown")
                        _raw = str(_f.get("path") or "").strip("/")
                        _abs = files_root / _raw if _raw else None
                        if _abs is not None and _abs.is_file():
                            _ref_desc.append(f"{_name} (绝对路径: {_abs})")
                            _stamp_entries.append((_name, str(_abs)))
                            continue
                        _found = _lookup_uploaded_file(_name)
                        if _found:
                            _ref_desc.append(f"{_name} (绝对路径: {_found})")
                            _stamp_entries.append((_name, str(_found)))
                        else:
                            _ref_desc.append(f"{_name} (未找到文件: {_raw})")
                            _lost_names.append(_name)
                    # v29 · P1-1：本轮附带文件盖轮号进台账。上传钩子
                    # （routers/files.py）在轮次开始之前触发，永远拿不到轮号
                    # （实测 dev 127 条 chat 引用 40 条 turn_id 为空），
                    # 「本轮资源」从此看不见用户上传的文件。本循环是
                    # chat_id、轮号、真实路径三者齐备的唯一位点。
                    # 资源条是增强项：任何异常静默跳过，绝不阻断本轮回复
                    # （决策模型依赖铁律同款保底）。
                    if _stamp_entries:
                        try:
                            from ...agents.context.reference_collector import (
                                stamp_selected_files,
                            )

                            _scid, _suname = _resolve_turn_identity(request)
                            stamp_selected_files(
                                str(_scid or ""),
                                str(_suname or ""),
                                _current_turn_id(str(_scid or "")),
                                _stamp_entries,
                            )
                        except Exception:  # noqa: BLE001
                            logger.debug(
                                "selected-files stamp skipped", exc_info=True
                            )
                    file_list = ", ".join(_ref_desc)
                    _lost_hint = ""
                    if _lost_names:
                        _lost_hint = (
                            "其中 "
                            + "、".join(_lost_names)
                            + " 未找到，请用 glob_search(pattern=\"**\", path=\""
                            + str(files_root)
                            + "\") 列出候选后重试，禁止凭空猜路径。"
                        )

                    # Detect file types for doc_reader hint
                    file_types = set()
                    for f in file_refs:
                        name = f.get("name", "")
                        if "." in name:
                            ext = name.split(".")[-1].lower()
                            if ext in ["pdf", "docx", "doc", "pptx", "ppt", "xlsx", "xls"]:
                                file_types.add(ext.upper())

                    if file_types:
                        hint_parts.append(
                            f"[用户选择了以下文件：{file_list}。请使用 doc_reader 工具读取这些 {', '.join(sorted(file_types))} 文件。文件路径已提供，无需搜索。{_lost_hint}]"
                        )
                    else:
                        hint_parts.append(
                            f"[用户选择了以下文件：{file_list}。文件路径已提供，无需搜索。{_lost_hint}]"
                        )

                hint_text = " ".join(hint_parts)
                
                # Inject hint to agent.memory (AI will see it, but not persisted)
                # Msg already imported at top of file
                if agent.memory:
                    await agent.memory.add(Msg(name="system", content=hint_text, role="system"))
                    # Adjust snapshot length to include the hint
                    _memory_snapshot_len = len(agent.memory.content)
                    logger.info(f"Injected file reference hint to agent.memory: {len(selected_files)} files")

            # ── 插件扩展点：enrich_chat_context（查询前增强钩子）────────────
            # 企业版在此挂知识库检索；社区版未装插件时零开销跳过。
            # 硬性语义：8秒超时；异常/超时仅告警降级为空，绝不阻断聊天。
            _enrich_citations: list = []
            try:
                from ...enterprise_plugin import is_enterprise_installed, get_enterprise_plugin
                if is_enterprise_installed():
                    _ep = get_enterprise_plugin()
                    if _ep is not None and hasattr(_ep, "enrich_chat_context"):
                        _kb_refs = []
                        _scene_id = None
                        if request and hasattr(request, "input") and request.input:
                            _fm = request.input[0]
                            if hasattr(_fm, "metadata") and isinstance(_fm.metadata, dict):
                                _kb_refs = _fm.metadata.get("knowledge_bases") or []
                                _scene_id = _fm.metadata.get("scene_id")
                        _enrich_ctx = {
                            "user_id": user_id,
                            "scene_id": _scene_id,
                            "agent_id": self.agent_id,
                            "session_id": session_id,
                            "text": query,
                            "knowledge_bases": _kb_refs,
                        }
                        _enrich_res = await asyncio.wait_for(
                            _ep.enrich_chat_context(_enrich_ctx), timeout=8,
                        )
                        if isinstance(_enrich_res, dict):
                            _hint = _enrich_res.get("hint")
                            if _hint and agent.memory:
                                await agent.memory.add(
                                    Msg(
                                        name="system",
                                        content=str(_hint),
                                        role="system",
                                        # Per-turn knowledge-base context: this
                                        # turn only, never persisted.
                                        metadata={"ephemeral": True},
                                    )
                                )
                                # Adjust snapshot length to include the hint
                                _memory_snapshot_len = len(agent.memory.content)
                                logger.info("enrich_chat_context hint injected to agent.memory")
                            _cites = _enrich_res.get("citations")
                            if isinstance(_cites, list) and _cites:
                                _enrich_citations = _cites[:20]
            except Exception as _ee:
                logger.warning(f"enrich_chat_context failed (non-fatal): {_ee}")

            # ── A7：社区版知识库引用注入 ─────────────────────────────
            # 社区版没有知识库检索工具（knowledge_base_service 源码已随
            # t1-kb-cleanup 移除，检索由企业版插件 enrich_chat_context 提供）。
            # 此前前端勾选的知识库一路传进 metadata，却没有任何消费者——用户勾了，
            # 智能体完全不知道，界面给了入口但选择被静默吞掉。
            # 这里把选择如实送达智能体，并说明社区版无检索能力：智能体应当告知
            # 用户需要企业版，而不是假装已经读取知识库。
            try:
                from ...enterprise_plugin import is_enterprise_installed as _is_ep
                if not _is_ep():
                    _kb_refs_ui = []
                    if request and hasattr(request, "input") and request.input:
                        _fm2 = request.input[0]
                        if hasattr(_fm2, "metadata") and isinstance(_fm2.metadata, dict):
                            _kb_refs_ui = _fm2.metadata.get("knowledge_bases") or []
                    _kb_names = ", ".join(
                        [
                            str(k.get("name") or k.get("id"))
                            for k in _kb_refs_ui
                            if isinstance(k, dict)
                        ]
                    )
                    if _kb_names and agent.memory:
                        await agent.memory.add(
                            Msg(
                                name="system",
                                content=(
                                    f"[用户勾选了以下知识库：{_kb_names}。当前是社区版，"
                                    "没有知识库检索工具，无法读取知识库内容。请如实告知用户"
                                    "知识库检索需要企业版，不要假装已经读取知识库。]"
                                ),
                                role="system",
                            )
                        )
                        logger.info(f"[A7] 社区版知识库引用已注入: {_kb_names}")
            except Exception as _a7e:
                logger.warning(f"[A7] 知识库引用注入失败(非致命): {_a7e}")

            # 把本次请求的知识库引用交给外层 stream_query 透出到响应事件
            _enrich_citations_ctx.set(_enrich_citations)
            if _enrich_citations:
                # 本轮注入了知识库材料 → 开启自述行剔除。模型拿到材料块后
                # 常把"用户问的是……""我应该简洁地回答""让我基于知识库
                # 内容回答"这类思考过程写进正文，用户读到的是两段重复
                # 答案夹一句自言自语。没有材料块时不开，避免误杀正常表述。
                from .kb_hint_guard import enable_self_talk as _enable_self_talk

                _enable_self_talk()

            # --- Execution: Mission Mode (phased) or standard -----
            # Collect full assistant response for evolution engine & chat persistence

            if mission_info is not None:
                from ...agents.mission.mission_runner import (
                    run_mission_phase1,
                    run_mission_phase2,
                )

                phase = mission_info["mission_phase"]
                loop_dir = Path(mission_info["loop_dir"])
                max_iters = mission_info.get(
                    "max_iterations",
                    20,
                )

                if phase == 1:
                    async for msg, last in run_mission_phase1(
                        agent=agent,
                        msgs=msgs,
                        loop_dir=loop_dir,
                        max_iterations=max_iters,
                        agent_id=self.agent_id,
                    ):
                        _evolution_collect_text(msg, _evolution_full_response)
                        yield to_runtime_blocks(msg), last
                else:
                    async for msg, last in run_mission_phase2(
                        agent=agent,
                        msgs=msgs,
                        loop_dir=loop_dir,
                        max_iterations=max_iters,
                        agent_id=self.agent_id,
                    ):
                        _evolution_collect_text(msg, _evolution_full_response)
                        yield to_runtime_blocks(msg), last
            else:
                # DEBUG: log messages passed to agent
                _dbg_schema_names = []
                try:
                    _dbg_schemas = agent.toolkit.get_json_schemas() if hasattr(agent, "toolkit") and agent.toolkit else []
                    for _s in _dbg_schemas:
                        _fn = (_s or {}).get("function", {}) if isinstance(_s, dict) else {}
                        _dbg_schema_names.append(str(_fn.get("name", "?")))
                except Exception as e:  # noqa: BLE001
                    _dbg_schema_names = [f"ERR:{e}"]
                logger.warning(
                    f"[MCP_DEBUG] schemas_at_call_time: n={len(_dbg_schema_names)}, "
                    f"mock={'fetch_mock_approvals' in _dbg_schema_names}, oa_pending={'fetch_pending_approvals' in _dbg_schema_names}"
                )
                if not ("fetch_mock_approvals" in _dbg_schema_names):
                    logger.warning(f"[MCP_DEBUG] schemas_at_call_time NAMES: {_dbg_schema_names}")
                else:
                    for _s2 in (_dbg_schemas or []):
                        try:
                            if isinstance(_s2, dict) and (_s2.get("function", {}) or {}).get("name") == "fetch_mock_approvals":
                                logger.warning(f"[MCP_DEBUG] MOCK_SCHEMA_ENTRY: {json.dumps(_s2, ensure_ascii=False)[:600]}")
                        except Exception as _e3:  # noqa: BLE001
                            pass
                logger.info(
                    "[DEBUG] runner.query_handler calling agent(msgs): "
                    "msgs_count=%s, last_msg_role=%s, last_msg_content=%s",
                    len(msgs) if msgs else 0,
                    getattr(msgs[-1], "role", None) if msgs else None,
                    str(getattr(msgs[-1], "content", None))[:200] if msgs else None,
                )
                async for msg, last in _stream_printing_messages_interruptible(
                    agents=[agent],
                    coroutine_task=agent(msgs),
                ):
                    _evolution_collect_text(msg, _evolution_full_response)
                    yield to_runtime_blocks(msg), last

            # --- Bootstrap: Append guidance after streaming ends ---
            # If bootstrap is pending, read current attempt count from state
            # file, append the corresponding prompt, and increment counter.
            from ...agents.utils import has_pending_bootstrap
            from ...agents.hooks.bootstrap import get_bootstrap_prompt
            
            # Check if this is a default agent (global_default or user:xxx)
            # Sub-agents should NOT trigger bootstrap
            _should_bootstrap = False
            logger.debug(
                "Bootstrap check: workspace_dir=%s, has_pending=%s",
                self.workspace_dir,
                has_pending_bootstrap(self.workspace_dir) if self.workspace_dir else None,
            )
            if self.workspace_dir and has_pending_bootstrap(self.workspace_dir):
                try:
                    # Use agent._agent_config directly (already loaded with user preference)
                    agent_cfg = getattr(agent, "_agent_config", None)
                    if agent_cfg:
                        agent_id_value = agent_cfg.id
                        logger.debug("Bootstrap: agent_id=%s", agent_id_value)
                        # Only bootstrap default agents
                        if agent_id_value == "global_default" or agent_id_value.startswith("user:"):
                            _should_bootstrap = True
                            logger.info("Bootstrap enabled for agent: %s", agent_id_value)
                        else:
                            logger.debug(
                                "Skipping bootstrap for non-default agent: %s",
                                agent_id_value,
                            )
                except Exception as e:
                    logger.warning("Failed to check agent ID for bootstrap: %s", e)
                    # Fallback: if check fails, proceed with bootstrap
                    _should_bootstrap = True
            else:
                logger.debug("Bootstrap skipped: no workspace or not pending")
            
            if _should_bootstrap:
                state_file = self.workspace_dir / ".bootstrap_state"
                state = {"attempts": 0}
                if state_file.exists():
                    try:
                        state = json.loads(state_file.read_text(encoding="utf-8"))
                    except Exception:
                        pass
                prompts_sent = state.get("attempts", 0)
                max_att = state.get("max_attempts", 3)
                if prompts_sent < max_att:
                    next_attempt = prompts_sent + 1
                    # Get language from agent config (already overridden by user preference)
                    # Do NOT reload agent_config as it would lose user language preference
                    try:
                        language = getattr(agent, "_agent_config", None)
                        language = getattr(language, "language", "zh") if language else "zh"
                    except Exception:
                        language = "zh"
                    bootstrap_text = get_bootstrap_prompt(
                        attempt=next_attempt,
                        language=language,
                    )
                    _evolution_full_response[f"__bootstrap_{next_attempt}"] = bootstrap_text
                    # Send bootstrap message to user
                    bootstrap_msg = Msg(
                        name="assistant",
                        content=[TextBlock(type="text", text=bootstrap_text)],
                        role="assistant",
                    )
                    yield to_runtime_blocks(bootstrap_msg), True
                    # Increment counter for next time
                    state["attempts"] = next_attempt
                    state_file.write_text(
                        json.dumps(state, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    logger.info(
                        "Bootstrap prompt %d sent", next_attempt,
                    )
            # -------------------------------------------------------

            # --- Evolution Engine Hooks (Phase 2: Turn End) ---
            if engine:
                _evolution_trigger_turn_end(
                    engine,
                    assistant_message="".join(_evolution_full_response.values()),
                )
            # -------------------------------------------------------

        except asyncio.CancelledError as exc:
            logger.info(f"query_handler: {session_id} cancelled!")

            # Why this turn ended.  The stop command, a wall-clock timeout and
            # a budget cut all arrive as CancelledError, and the transcript
            # must say which one it was — the closure text and the frontend
            # chip both come from this single value.
            cancellation_reason = "user_cancel"
            for _name in ("budget", "timeout"):
                if _name in str(exc):
                    cancellation_reason = _name
                    break

            # Cancel all pending approvals for this root session
            root_session_id = base_request_context.get(
                "root_session_id",
                session_id,
            )
            from ..approvals.service import get_approval_service

            approval_svc = get_approval_service()
            cancelled_count = (
                await approval_svc.cancel_all_pending_by_root_session(
                    root_session_id,
                )
            )
            if cancelled_count > 0:
                logger.info(
                    "Auto-denied %d pending approval(s) for root session %s",
                    cancelled_count,
                    root_session_id[:8]
                    if len(root_session_id) >= 8
                    else root_session_id,
                )

            # ── Persist partial assistant response before cancelling ──
            # When the task is cancelled (e.g. /stop), the stream may have
            # produced partial output in _evolution_full_response.  We must
            # write that into agent.memory so that save_session_state in
            # the finally block captures the full conversation context.
            if agent is not None and agent.memory:
                # Ensure user message is in memory even on ultra-early cancel
                # (before agent yields anything). This guarantees the user's
                # input survives regardless of cancellation timing.
                _has_user_msg = any(
                    getattr(m, "role", "") == "user"
                    for m, _ in agent.memory.content
                )
                if not _has_user_msg and query and query.strip():
                    try:
                        await agent.memory.add(
                            Msg(
                                name="user",
                                content=[TextBlock(text=query)],
                                role="user",
                            ),
                        )
                        logger.info(
                            "CancelledError: added missing user message "
                            "to memory (%d chars)",
                            len(query),
                        )
                    except Exception as mem_exc:
                        logger.warning(
                            "Failed to add user message on cancel: %s",
                            mem_exc,
                        )

                if _evolution_full_response:
                    partial_text = "".join(_evolution_full_response.values()).strip()
                    if partial_text:
                        try:
                            await agent.memory.add(
                                Msg(
                                    name="assistant",
                                    content=[TextBlock(text=partial_text)],
                                    role="assistant",
                                    # B2: the turn is over, not generating.
                                    # The frontend renders "本轮已中断" from
                                    # this marker instead of a live spinner.
                                    metadata={"interrupted": True},
                                ),
                            )
                            logger.info(
                                "CancelledError: persisted %d chars of "
                                "partial assistant response to memory",
                                len(partial_text),
                            )
                        except Exception as mem_exc:
                            logger.warning(
                                "Failed to persist partial assistant "
                                "response on cancel: %s",
                                mem_exc,
                            )

            # Close every tool call that the cancel left unanswered, before
            # handing the session back to the user.  An assistant message
            # ending on tool_use blocks with no tool_result fails vendor-side
            # pairing validation on the *next* request (the session stays
            # broken until it is compacted) and leaves the tool card
            # spinning in the UI forever.
            if agent is not None:
                try:
                    from ...agents.utils.tool_message_utils import (
                        close_dangling_tool_calls,
                    )

                    _memory_msgs = getattr(
                        getattr(agent, "memory", None),
                        "content",
                        [],
                    )
                    closures = close_dangling_tool_calls(
                        list(_memory_msgs),
                        reason=cancellation_reason,
                    )
                    if closures:
                        await agent.memory.add(closures)
                        logger.info(
                            "CancelledError: closed %d dangling tool call(s) "
                            "in session %s (reason=%s)",
                            len(closures),
                            session_id,
                            cancellation_reason,
                        )
                except Exception as closure_exc:
                    # Never let the closure break the cancel path: a failed
                    # bookkeeping pass must not turn a stop into an error.
                    logger.warning(
                        "Dangling tool-call closure failed: %s",
                        closure_exc,
                    )

            if agent is not None:
                await agent.interrupt()
            raise AgentException("Task has been cancelled!") from exc
        except AppBaseException:
            raise
        except Exception as e:
            model_name = None
            if agent and hasattr(agent, "model"):
                model_name = getattr(agent.model, "model_name", None)

            converted = convert_model_exception(e, model_name)


            # Preserve all original error dump logic
            debug_dump_path = write_query_error_dump(
                request=request,
                exc=converted,
                locals_=locals(),
            )
            path_hint = (
                f"\n(Details:  {debug_dump_path})" if debug_dump_path else ""
            )
            logger.exception(f"Error in query handler: {converted}{path_hint}")
            if debug_dump_path:
                # The dump is a server-side artefact: its path names the
                # workspace, the user id and the session id.  It travels as a
                # structured attribute (``debug_dump_path``) so a "view
                # details" affordance can show it deliberately -- never pasted
                # into the message the user reads, which used to render
                # ``/app/workspaces/user_xxx/sessions/…`` in the chat bubble.
                setattr(converted, "debug_dump_path", debug_dump_path)
            raise converted from e
        finally:
            # --- Flush memory manager on interrupt/cancel ---
            # Ensure any pending summary tasks are properly handled
            # when the session is interrupted (e.g., /stop, timeout, disconnect).
            # 计划落盘是 fire-and-forget 的：回合结束（含取消）前统一收
            # 口，否则这一轮的计划可能永远写不进会话状态，表现就是刷新
            # 后计划消失。shield 保证正在写入的任务不被本轮的取消带走。
            # ── B5 甲：native 轨轮末计划同步 ──
            # tasks_context 是唯一真值：轮末重算快照，有变则触发适配器的
            # 广播+持久化闭包（v1 由 notebook 工具实时触发，native 轨在
            # 轮次边界统一收口）。必须在 _qp_persist_tasks 收口与兜底
            # 落盘之前，钩子触发的存档任务才能被本轮 drain 收走。
            if plan_notebook is not None and hasattr(plan_notebook, "refresh"):
                try:
                    # 甲案配套：轮末 retire 已给任务打了 retired 标记，若
                    # 快照随之变化（retired 态进 digest），必须在 retire
                    # **之前**触发钩子——归档钩子走 _finished_plan_snapshot，
                    # retire 后 current_plan 为 None 会把它误判成"计划已
                    # 结束"路径。refresh 在 retire 之前跑一遍，retire 自身
                    # 只清缓存不再产生 digest 变化。
                    plan_notebook.refresh()
                except Exception:
                    logger.debug(
                        "tasks adapter refresh skipped",
                        exc_info=True,
                    )
            if plan_notebook is not None and hasattr(plan_notebook, "retire_current"):
                # retire_plan_at_turn_end 只在 _persist_chat_messages 的
                # 回放增强块里被调；若那条链没跑（异常/无消息落库），这里
                # 兜底撤 current 归属（幂等：已撤时 current_plan 为 None，
                # retire_current 对空任务列表是 no-op）。
                try:
                    from coapis.plan.lifecycle import retire_plan_at_turn_end

                    _fallback_snap = getattr(
                        plan_notebook, "_qp_last_plan_data", None
                    )
                    if (
                        getattr(plan_notebook, "current_plan", None) is not None
                        and isinstance(_fallback_snap, dict)
                        and _fallback_snap
                    ):
                        retire_plan_at_turn_end(plan_notebook, _fallback_snap)
                except Exception:
                    logger.debug(
                        "tasks adapter fallback retire skipped",
                        exc_info=True,
                    )
            if _qp_persist_tasks:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(
                            *(asyncio.shield(t) for t in _qp_persist_tasks),
                            return_exceptions=True,
                        ),
                        timeout=10.0,
                    )
                except asyncio.CancelledError:
                    logger.warning(
                        "plan persist drain interrupted",
                    )
                except Exception:
                    logger.warning(
                        "plan persist drain failed",
                        exc_info=True,
                    )
            # 2026-12-08 进度卡收尾兜底：收尾收口（_closeout_plan_progress）
            # 可能绕过 _on_plan_change 钩子直接改 notebook（测试桩/回落路径），
            # 那种改动不会触发落盘。会话关闭前主动补一次，把当前 notebook
            # 状态（含收尾补勾）写进 session store 并刷新 _qp_saved_at，
            # 避免前端进度条停在上一次落盘的旧状态。
            if plan_notebook is not None and chat is not None:
                try:
                    from coapis.plan.lifecycle import notebook_state_payload
                    from coapis.plan.anchor import attach_to_payload

                    _final_payload = notebook_state_payload(plan_notebook)
                    _final_payload = attach_to_payload(
                        _final_payload,
                        getattr(agent, "_intent_anchor", None),
                    )
                    if _final_payload:
                        await self.session.update_session_state(
                            session_id=chat.id,
                            key="agent.plan_notebook",
                            value=_final_payload,
                            user_id=user_id,
                            create_if_not_exist=True,
                        )
                        plan_notebook._qp_saved_at = _final_payload.get(
                            "_qp_saved_at",
                        )
                except Exception:
                    logger.debug(
                        "final plan notebook persist skipped",
                        exc_info=True,
                    )
            if self.memory_manager is not None:
                try:
                    await self.memory_manager.close()
                    logger.debug("memory_manager.close() called in finally block")
                except Exception:
                    logger.warning("Failed to close memory_manager", exc_info=True)

            # --- Persist messages to user's ChatManager ---
            # MUST run BEFORE save_session_state to avoid duplication:
            # _persist_chat_messages loads session state and appends new messages,
            # then save_session_state overwrites agent.memory with the agent's
            # internal state. If save_session_state ran first, _persist_chat_messages
            # would load the agent's internal memory (which already has user+assistant)
            # and append them again.
            if chat is not None:
                try:
                    # Extract ALL new messages from agent.memory (includes
                    # tool_call, tool_output, reasoning, assistant — not just
                    # user + assistant text).  This is the key difference from
                    # the old approach that only saved 3 messages.
                    _new_msgs = []
                    if agent is not None and agent.memory:
                        _all_content = agent.memory.content
                        _new_msgs = [
                            msg for msg, _marks in _all_content[_memory_snapshot_len:]
                        ]
                        logger.info(
                            "Extracted %d new messages from agent.memory "
                            "(snapshot_len=%d, total=%d)",
                            len(_new_msgs), _memory_snapshot_len, len(_all_content),
                        )

                    # Shield from CancelledError so partial results are
                    # persisted even when the user clicks "Stop".
                    # Without shield(), CancelledError re-fires at the
                    # await inside _persist_chat_messages, interrupting
                    # the save and losing all chat content.
                    await asyncio.shield(self._persist_chat_messages(
                        chat=chat,
                        session_id=session_id,
                        user_id=user_id,
                        channel=channel,
                        msgs=msgs,
                        assistant_text="".join(_evolution_full_response.values()),
                        name=name,
                        full_reasoning=getattr(self._workspace, 'last_full_reasoning', None),
                        user_text_override=query,
                        agent_messages=_new_msgs,
                        plan_notebook=plan_notebook,
                    ))
                    # 附件问答实时写台账（2026-12-15）：信号原先只在夜间 cron
                    # 扫描会话文件时才进 memory_timelines，当天的附件分析"搜不到"
                    # （"刚分析完的 PDF 搜不到"）。这里加实时旁路：本轮用户消息
                    # 带附件标记就立即写一条 timeline；append 自带哈希去重，
                    # 重复触发不重复写。失败只记日志，不影响回合收尾。
                    if user_id and session_id:
                        try:
                            _q_text = query or ""
                            _ai = _q_text.find("[附件")
                            if _ai >= 0:
                                _rest = _q_text[_ai + 3:]
                                _fname = _rest.split("]", 1)[0].split("：", 1)[-1].strip()
                                if not _fname:
                                    _fname = _rest.split("\n", 1)[0].strip()
                                if _fname:
                                    _ans = "".join(
                                        _evolution_full_response.values(),
                                    ).strip().replace("\n", " ")
                                    _qs = _q_text.replace("\n", " ").strip()
                                    if len(_qs) > 120:
                                        _qs = _qs[:120].rstrip() + "…"
                                    if len(_ans) > 150:
                                        _ans = _ans[:150].rstrip() + "…"
                                    _content = f"用户询问附件《{_fname}》：{_qs}"
                                    if _ans:
                                        _content += f"；回答要点：{_ans}"
                                    from ...foundation.memory_timeline import TimelineEntry
                                    from ...foundation.repository_factory import (
                                        RepositoryFactory,
                                    )
                                    RepositoryFactory.get_memory_timeline_repository().append(
                                        TimelineEntry(
                                            user_id=user_id,
                                            session_id=session_id,
                                            signal_type="goal",
                                            content=_content[:400],
                                            source="turn_realtime",
                                            importance=0.8,
                                        ),
                                    )
                                    logger.info(
                                        "attachment turn signal recorded: session=%s file=%s",
                                        session_id, _fname,
                                    )
                        except Exception:
                            logger.debug(
                                "record attachment turn signal failed (non-fatal)",
                                exc_info=True,
                            )
                    # 企业版扩展点：回合结束归档消息到 PG（文件为主，PG 旁路归档）。
                    # 文件写盘成功后的路径上触发；用 shield 隔离，归档慢或失败都
                    # 不影响回合收尾。社区版未装企业版时 is_enterprise_installed()
                    # 为 False，直接跳过，行为完全不变。
                    if _new_msgs:
                        try:
                            from ...enterprise_plugin import is_enterprise_installed, get_enterprise_plugin
                            if is_enterprise_installed():
                                _plugin = get_enterprise_plugin()
                                if _plugin is not None and hasattr(_plugin, "archive_turn"):
                                    await asyncio.shield(_plugin.archive_turn(chat, _new_msgs))
                        except Exception as _ae:
                            logger.warning(f"archive_turn failed (non-fatal): {_ae}")
                    # 企业版扩展点：记忆文件归档到 PG（P1，变更检测，幂等）。
                    # 独立于 _new_msgs：每轮结束都尝试，内容未变则跳过（sha256 比对）。
                    if user_id:
                        try:
                            from ...enterprise_plugin import is_enterprise_installed, get_enterprise_plugin
                            if is_enterprise_installed():
                                _mp = get_enterprise_plugin()
                                if _mp is not None and hasattr(_mp, "archive_memory"):
                                    _ws_dir = str(self.workspace_dir) if self.workspace_dir else None
                                    _user_ws = None
                                    try:
                                        from ...constant import WORKSPACES_DIR
                                        _uname = getattr(self._workspace, "username", None)
                                        if _uname and _ws_dir:
                                            _cand = str(WORKSPACES_DIR / _uname)
                                            if _cand != _ws_dir:
                                                _user_ws = _cand
                                    except Exception:
                                        _user_ws = None
                                    await asyncio.shield(_mp.archive_memory(
                                        working_dir=_ws_dir,
                                        user_workspace=_user_ws,
                                        agent_id=getattr(self, "agent_id", None),
                                        user_id=user_id,
                                    ))
                        except Exception as _me:
                            logger.warning(f"archive_memory failed (non-fatal): {_me}")
                except asyncio.CancelledError:
                    logger.warning(
                        "Chat persistence was cancelled (user stopped), "
                        "data may be incomplete",
                    )
                except Exception:
                    logger.warning(
                        "Failed to persist chat messages",
                        exc_info=True,
                    )
                
                # Update chat status to "idle" when task ends
                try:
                    cm = self._resolve_chat_manager()
                    if cm is not None:
                        from .models import ChatUpdate
                        await cm.patch_chat(chat.id, ChatUpdate(status="idle"))
                        logger.info(f"Chat {chat.id} status updated to idle")
                except Exception as e:
                    logger.warning(f"Failed to update chat status to idle: {e}")

            # NOTE: save_session_state removed.
            # _persist_chat_messages already saves the complete session state
            # (user message + assistant response + reasoning). Running
            # save_session_state after it would overwrite with agent's
            # internal memory, losing the curated message list.
            # ------------------------------------------------

            # --- Evolution: session end → experience extraction ---
            # Scheduled on the engine, not awaited here: the answer is
            # already delivered and persisted, and extraction is 5 strategies
            # x N segments of LLM work.  Awaiting it on this path is what kept
            # the stream open 199 s after the last token (dev, 2026-10-18).
            if engine is not None:
                engine.schedule_session_end()
            # -------------------------------------------------------

    async def init_handler(self, *args, **kwargs):
        """
        Init handler.
        """
        # Load environment variables from .env file
        # env_path = Path(__file__).resolve().parents[4] / ".env"
        env_path = Path("./") / ".env"
        if env_path.exists():
            load_dotenv(env_path)
            logger.debug(f"Loaded environment variables from {env_path}")
        else:
            logger.debug(
                f".env file not found at {env_path}, "
                "using existing environment variables",
            )

        # Session dir will be overridden by Workspace.runner property.
        # Default: workspace_dir/sessions/ (for standalone runner usage).
        session_dir = str(
            (self.workspace_dir if self.workspace_dir else WORKING_DIR)
            / "sessions",
        )
        self.session = SafeJSONSession(save_dir=session_dir)

    async def shutdown_handler(self, *args, **kwargs):
        """
        Shutdown handler.
        """
