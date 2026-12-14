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

"""CoApis Agent - Main agent implementation.

This module provides the main CoApisAgent class built on ReActAgent,
with integrated tools, skills, and memory management.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import inspect
import re as _re
import json
import logging
import os
import time
import weakref
from pathlib import Path
from typing import (
    Any,
    Awaitable,
    Callable,
    List,
    Literal,
    Optional,
    Type,
    TYPE_CHECKING,
)

from coapis.compat.agent import ReActAgent  # B2: v1 取上游真品, v2 取内迁回环
from coapis.compat import MemoryMark as _MemoryMark
from coapis.compat import InMemoryMemory
from coapis.compat import Msg
from coapis.compat import is_msg
from agentscope.tool import Toolkit
from anyio import ClosedResourceError
from pydantic import BaseModel

from ..app.mcp import HttpStatefulClient, StdIOStatefulClient
from ..app.mcp.description_sanitizer import wrap_client_list_tools
from .command_handler import CommandHandler
from .context.context_budget import build_budget_guard
from .context.window_source import resolve_for_model
from .hooks import BootstrapHook
from .runtime.hooks import HookManager, HookPhase, HookState
from .model_factory import (
    create_model_and_formatter,
    create_model_and_formatter_from_ref,
)
from .prompt import (
    build_multimodal_hint,
    build_system_prompt_from_working_dir,
    get_active_model_supports_multimodal,
)
from .skills_manager import (
    apply_skill_config_env_overrides,
    ensure_skills_initialized,
    get_workspace_skills_dir,
    resolve_effective_skills,
)
from ..skills.manager import SKILL_INDEX_HINT_CHARS
from .tool_guard_mixin import ToolGuardMixin
from ..security.skill_scanner import scan_skill_directory, SkillScanError
from .utils.usage_tracker import record_tool_call, record_skill_trigger
from .utils.trigger_tracker import get_trigger_tracker, TriggerTracker
from .utils.tool_result_cache import get_cache, is_idempotent
from .utils.skill_selector import keyword_matches
# Tool functions are now accessed via the registry system (get_registered_tools())
# Direct imports are no longer needed — the framework auto-discovers tools.
from .utils import process_file_and_media_blocks_in_message
from .runtime_dependency import RuntimeDependencyManager, _install_dependency_from_error
from ..constant import (
    AGENTS_DIR,
    MEDIA_UNSUPPORTED_PLACEHOLDER,
    WORKING_DIR,
)
from ..providers.model_capability_cache import get_capability_cache
# 工具入参读取的唯一尺子：v1 的 input 是 dict，2.x 的 input 是 JSON 字符串。
# 业务侧禁止再自己 tool_call.get("input")，一律走 tool_use_input()。
from ..compat import tool_use_input

if TYPE_CHECKING:  # annotation-only names (no runtime import)
    from coapis.compat.agent import CompressionConfig

if TYPE_CHECKING:
    from ..agents.memory import BaseMemoryManager
    from ..agents.context import BaseContextManager
    from ..config.config import AgentProfileConfig
    from .context import AgentContext

logger = logging.getLogger(__name__)

# ── background compaction (拍板 D) ─────────────────────────────────────────
# Upstream runs ``ReActAgent._compress_memory_if_needed`` at the top of every
# reasoning iteration, i.e. between the user's message and the answer.  The
# measured cost of that placement (dev 2026-10-18, chat 12f1111f): 285 history
# rows -> 19 chunks of 14,233 chars, 18 min 40 s of ``running``, zero log
# lines.  Compaction has no ordering requirement with the answer, so Coapis
# defers it: the loop marks it due, the runner starts it once the reply is
# out, and the next turn budgets against the summary.
#
# One slot globally was 拍板 D2: compaction is background work competing for
# the same endpoint the chat is waiting on; letting every busy session compact
# at once is how a fleet turns into a queue.  Measured on prod 2026-10-19,
# though, a fixed 1 is a **throughput ceiling**: 11 background compactions
# were deferred with "the single compaction slot is busy", i.e. history kept
# growing while the queue drained one session at a time.
#
# B5 makes the ceiling follow the load: slots = clamp(1, 4, sessions_due // 4).
# A single busy session keeps the old guarantee (1 slot, no fleet racing the
# chat endpoint); a loaded server gets up to 4.  The count is live agents with
# a compaction due, tracked in a WeakSet, so an idle deployment is 1 slot and
# nobody has to configure the number.
_COMPACTION_SLOTS_MIN = 1
_COMPACTION_SLOTS_MAX = 4
_COMPACTION_SESSION_DIVISOR = 4
_COMPACTION_IN_FLIGHT = 0
_COMPACTION_TASKS: set[asyncio.Task] = set()
#: Live agents, so the slot count can see how many sessions are queued.
_LIVE_AGENTS: "weakref.WeakSet" = weakref.WeakSet()

#: v19 P1-1：判官预判任务的强引用（事件循环只存弱引用，没人持有会被 GC，
#: 预判就变成碰运气——与后台补判同一个坑，见 gateway._BG_TASKS）。
_PREFETCH_TASKS: set[asyncio.Task] = set()


def compaction_slots() -> int:
    """How many compactions may run at once, from the current queue."""
    due = 0
    for agent in list(_LIVE_AGENTS):
        if getattr(agent, "_compaction_due", False):
            due += 1
    return min(
        _COMPACTION_SLOTS_MAX,
        max(
            _COMPACTION_SLOTS_MIN,
            due // _COMPACTION_SESSION_DIVISOR,
        ),
    )


def schedule_background_compaction(
    agent: Any,
    persist: Callable[[], Awaitable[None]] | None = None,
) -> asyncio.Task | None:
    """Run the compaction the reasoning loop deferred, off the user's turn.

    Returns the started task, or None when there is nothing to do (no compaction
    due, one already running for this agent, or the slot budget is spent).
    ``persist`` is the caller's way to save the compacted memory: the runner
    writes the session file after the reply, so a compaction that finishes
    afterwards is invisible to storage unless it writes itself.
    """
    global _COMPACTION_IN_FLIGHT
    if agent is None or not getattr(agent, "_compaction_due", False):
        return None
    current = getattr(agent, "_compaction_task", None)
    if current is not None and not current.done():
        return None
    slots = compaction_slots()
    if _COMPACTION_IN_FLIGHT >= slots:
        # Keep the flag set: the next turn gets the compaction.
        logger.info(
            "Background compaction for %s deferred: %d/%d compaction slots "
            "busy.",
            getattr(agent, "name", "?"),
            _COMPACTION_IN_FLIGHT,
            slots,
        )
        return None

    _COMPACTION_IN_FLIGHT += 1
    task = asyncio.create_task(_run_background_compaction(agent, persist))
    agent._compaction_task = task
    _COMPACTION_TASKS.add(task)
    task.add_done_callback(_COMPACTION_TASKS.discard)
    return task


def _search_query_for(query: str) -> str:
    """检索用 query 改写（2026-12-14 执行计划步骤2）。

    实测 55% 检索空手，主因是用户原话直喂（寒暄/多轮碎片污染语义匹配）。
    用 derive_goal_phrase（纯规则、不走 LLM）提取意图短语；提取不出
    （空串/纯噪声）或任何异常 → 保底返回原话。决策模型 0% 可用时链路照常。
    """
    try:
        from ..plan.naming import derive_goal_phrase

        phrase = (derive_goal_phrase(query) or "").strip()
        if phrase and phrase != query.strip():
            return phrase
    except Exception:  # noqa: BLE001 - 改写失败绝不阻断检索
        pass
    return query


def _read_compressed_summary(agent: Any) -> str:
    """The memory's running summary, or "" when there is none."""
    memory = getattr(agent, "memory", None)
    if memory is None:
        return ""
    try:
        return memory.get_compressed_summary() or ""
    except Exception:
        return ""


async def fold_pruned_history(agent: Any) -> int:
    """Give hard-pruned rows the summary pruning never gave them.

    The gate archives pruned rows and drops them from working memory; the
    upstream compactor skips rows marked compressed, so that history is on
    disk and absent from the agent's knowledge, with nothing summarising it
    (dev 2026-10-18: prunes followed by a compaction that "finished in 0.0s").
    Returns the number of rows folded, 0 when the gate has nothing queued.
    """
    guard = getattr(agent, "context_guard", None)
    fold = getattr(guard, "summarize_pruned_history", None)
    if fold is None:
        return 0
    try:
        return int(await fold())
    except Exception:
        logger.warning(
            "Pruned-history fold failed for %s",
            getattr(agent, "name", "?"),
            exc_info=True,
        )
        return 0


async def _run_background_compaction(
    agent: Any,
    persist: Callable[[], Awaitable[None]] | None,
) -> None:
    """The deferred compaction itself; never raises into the caller."""
    global _COMPACTION_IN_FLIGHT
    name = getattr(agent, "name", "?")
    started = time.monotonic()
    budget = compaction_budget_seconds(agent)
    agent._compaction_due = False
    try:
        before = _read_compressed_summary(agent)
        _mem0 = getattr(agent, "memory", None)
        ctx_before = len(_mem0.content) if _mem0 is not None else -1
        await asyncio.wait_for(
            ReActAgent._compress_memory_if_needed(agent),
            timeout=budget,
        )
        after = _read_compressed_summary(agent)
        if before and after != before and before not in after:
            # Upstream replaces the running summary with a summary of the rows
            # it just compressed, so everything earlier rounds already
            # summarized disappears (the "compression = amnesia" failure, seen
            # as 280 rows dropped per compaction on dev).  Re-prepending keeps
            # the session's accumulated memory instead of a rolling snapshot.
            try:
                await agent.memory.update_compressed_summary(
                    f"{before}\n\n{after}",
                )
            except Exception:
                logger.warning(
                    "Background compaction for %s could not preserve the "
                    "earlier summary.",
                    name,
                    exc_info=True,
                )
        folded = await fold_pruned_history(agent)
        # 2026-12-14（执行计划步骤1）：压缩观测——"压没压、压了多少"必须可见。
        _mem1 = getattr(agent, "memory", None)
        logger.info(
            "[Compaction] %s hit=%s summary_chars %d->%d ctx_rows %d->%d folded=%d",
            name,
            bool(folded) or bool(before and after and after != before),
            len(before or ""),
            len(after or ""),
            ctx_before,
            len(_mem1.content) if _mem1 is not None else -1,
            folded,
        )
        elapsed = time.monotonic() - started
        logger.info(
            "Background compaction for %s finished in %.1fs (budget %.0fs), "
            "%d hard-pruned row(s) folded into the summary.",
            name,
            elapsed,
            budget,
            folded,
        )
        if persist is not None:
            await persist()
    except asyncio.TimeoutError:
        agent._compaction_due = True
        logger.warning(
            "Background compaction for %s hit its %.0fs ceiling after %.1fs; "
            "the history stays as it is and compaction is retried after the "
            "next turn.",
            name,
            budget,
            time.monotonic() - started,
        )
    except Exception:
        agent._compaction_due = True
        logger.warning(
            "Background compaction for %s failed after %.1fs.",
            name,
            time.monotonic() - started,
            exc_info=True,
        )
    finally:
        # Never below zero: the counter is a concurrency guard, and a round
        # that ran without the scheduler's increment (tests, direct calls)
        # would otherwise leave permanent credit for extra rounds.
        _COMPACTION_IN_FLIGHT = max(0, _COMPACTION_IN_FLIGHT - 1)


def compaction_budget_seconds(agent: Any) -> float:
    """Wall-clock ceiling for one deferred compaction, from agent config."""
    try:
        running = agent._agent_config.running
        cfg = running.light_context_config.context_compact_config
        value = float(
            getattr(cfg, "compaction_global_timeout_seconds", 180.0),
        )
    except Exception:  # pragma: no cover - config shape we do not own
        value = 180.0
    # The gate enforces its own deadline inside the compaction and merges
    # from the chunks that answered; this outer ceiling is the last resort for
    # a call that ignores it, so it sits above the gate's, not below.
    return max(30.0, value + 30.0)

# Valid namesake strategies for tool registration
NamesakeStrategy = Literal["override", "skip", "raise", "rename"]

# Scene priority: how many scene-declared skills get registered as core
# (full SKILL.md injected into the prompt) per request. Beyond this cap the
# remaining scene skills stay on-demand and trigger by keyword only.
MAX_SCENE_CORE_SKILLS = 5


# ── Compact skill index (S1, 2026-10-17) ──
# Upstream's ``get_agent_skill_prompt`` emits one instruction block plus
# ``name / description / absolute dir`` per skill: measured 335 + 72 chars of
# scaffolding and ~202 chars per skill, so a 36-skill workspace pays ~7.6K
# chars of system prompt on **every** turn of the session.  The skill body is
# never read from the index — the model opens ``SKILL.md`` when it decides to
# use a skill — so the index only has to say *what exists*.  Visibility stays
# resident (the model cannot ask for a capability it has never heard of);
# usage moves behind the SkillManager tool.
_SKILL_INDEX_COMPACT_ZH = (
    "# 可用技能（{n} 个）\n\n"
    "{names}\n\n"
    "技能正文不在系统提示词里。要用某个技能时，先调用 "
    "`skill_manager(action=\"info\", skill_name=\"技能名\")` 读取它的用法"
    "（`action=\"list\"` 可列出全部），不要凭名字猜测用法。"
    "当你的请求命中某技能时，系统也会自动加载其说明。"
)

_SKILL_INDEX_COMPACT_EN = (
    "# Available skills ({n})\n\n"
    "{names}\n\n"
    "Skill bodies are not in the system prompt. To use a skill, first call "
    "`skill_manager(action=\"info\", skill_name=\"<name>\")` to read how it "
    "works (`action=\"list\"` lists everything); do not guess a skill's usage "
    "from its name. When your request matches a skill, the system loads its "
    "instructions automatically."
)



def _wrap_tool_for_fault_tolerance(func, tool_name: str):
    """Wrap a tool function for fault tolerance.

    1. Convert dict returns → ToolResponse (agentscope requirement)
    2. Catch exceptions → return error ToolResponse instead of crashing
    """
    import inspect as _inspect
    import json as _json
    from agentscope.tool import ToolResponse as _TR
    from coapis.compat import TextBlock as _TB

    def _dict_to_tool_response(d: dict) -> _TR:
        """Convert a dict to a ToolResponse.

        Non-trivial dicts are serialised with json.dumps (double-quoted,
        Unicode-safe) so downstream consumers (the LLM and the frontend's
        JSON.parse) can read the result. str(d) would emit a Python repr
        (single quotes + None) that JSON.parse cannot parse, which silently
        breaks JSON-returning tools such as c2a_render_card.
        """
        if "error" in d:
            text = f"[Tool Error] {d['error']}"
        elif "content" in d and isinstance(d["content"], str):
            text = d["content"]
        else:
            try:
                text = _json.dumps(d, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                text = str(d)
        return _TR(content=[_TB(type="text", text=text)])

    def _error_tool_response(tool_name: str, exc: Exception) -> _TR:
        """Create an error ToolResponse from an exception."""
        text = f"[Tool Error] {tool_name} failed: {type(exc).__name__}: {str(exc)[:500]}"
        return _TR(content=[_TB(type="text", text=text)])

    if _inspect.iscoroutinefunction(func):
        async def _async_wrapper(*args, **kwargs):
            try:
                result = await func(*args, **kwargs)
                if isinstance(result, dict):
                    return _dict_to_tool_response(result)
                return result
            except Exception as e:
                logger.warning("Tool %s failed: %s", tool_name, e, exc_info=True)
                return _error_tool_response(tool_name, e)
        _async_wrapper.__name__ = getattr(func, '__name__', tool_name)
        _async_wrapper.__doc__ = getattr(func, '__doc__', '')
        # Copy original signature so agentscope can derive the tool's
        # parameter schema (wrapper takes *args/**kwargs otherwise).
        try:
            _async_wrapper.__signature__ = _inspect.signature(func)
        except (TypeError, ValueError):
            pass
        # Preserve original_func for agentscope introspection
        _async_wrapper.original_func = getattr(func, 'original_func', func)
        return _async_wrapper
    else:
        def _sync_wrapper(*args, **kwargs):
            try:
                result = func(*args, **kwargs)
                if isinstance(result, dict):
                    return _dict_to_tool_response(result)
                return result
            except Exception as e:
                logger.warning("Tool %s failed: %s", tool_name, e, exc_info=True)
                return _error_tool_response(tool_name, e)
        _sync_wrapper.__name__ = getattr(func, '__name__', tool_name)
        _sync_wrapper.__doc__ = getattr(func, '__doc__', '')
        try:
            _sync_wrapper.__signature__ = _inspect.signature(func)
        except (TypeError, ValueError):
            pass
        _sync_wrapper.original_func = getattr(func, 'original_func', func)
        return _sync_wrapper


# 工具"软失败"签名：工具正常返回、但内容是错误文本。
# _wrap_tool_for_fault_tolerance 会把异常吞成 "[Tool Error] ..." 后正常返回，
# 因此 _acting 的 except 分支永远抓不到，台账 success 恒真（实测真实失败
# 12.1%，台账只记 1.7%）。
#
# 分两档以免误判正常输出：
#   前缀档 —— 错误文本必然在开头（读日志/读代码时正文里出现同名字样不算失败）
#   包含档 —— agentscope/工具特有的错误句式，正常输出里几乎不会出现
_SOFT_FAILURE_PREFIXES: tuple[tuple[str, str], ...] = (
    ("[Tool Error]", "tool_exception"),
    ("Traceback (most recent call last)", "traceback"),
    ("Error:", "error_text"),
)

_SOFT_FAILURE_NEEDLES: tuple[tuple[str, str], ...] = (
    ("The current plan is None", "no_active_plan"),
    ("Invalid subtask_idx", "bad_subtask_idx"),
    ("not found in the plan", "bad_subtask_idx"),
    ("got an unexpected keyword argument", "bad_tool_arguments"),
    ("missing 1 required positional argument", "bad_tool_arguments"),
    ("所有搜索后端均无结果", "no_search_backend"),
    ("Tool execution failed", "tool_execution_failed"),
)


def _extract_result_text(result: Any) -> str:
    """把工具返回值拍平成纯文本，供失败判定与长度统计共用。"""
    if result is None:
        return ""
    blocks = getattr(result, "content", None)
    if blocks is None:
        blocks = result
    if isinstance(blocks, str):
        return blocks
    if isinstance(blocks, dict):
        inner = blocks.get("text") or blocks.get("output") or blocks.get("content")
        if isinstance(inner, str):
            return inner
        if inner is not None:
            return _extract_result_text(inner)
        # 2026-11-26：不少工具（web_search 等）直接返回 dict，且没有
        # text/output/content 键。旧实现在这里返回 ""，于是台账把一次
        # 成功调用记成 output_len=0，软失败探针也永远读不到
        # "所有搜索后端均无结果" 这类话——观测层替工具撒了谎。
        try:
            return json.dumps(blocks, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            return str(blocks)
    if isinstance(blocks, (list, tuple)):
        parts: list[str] = []
        for blk in blocks:
            if isinstance(blk, str):
                parts.append(blk)
                continue
            text = blk.get("text") if isinstance(blk, dict) else getattr(blk, "text", None)
            if isinstance(text, str):
                parts.append(text)
        return " ".join(parts)
    return str(blocks)


def _detect_soft_failure(text: str) -> str | None:
    """命中返回失败原因码，未命中返回 None。"""
    if not text:
        return None
    head = text.lstrip()
    for needle, code in _SOFT_FAILURE_PREFIXES:
        if head.startswith(needle):
            return code
    window = text[:400]
    for needle, code in _SOFT_FAILURE_NEEDLES:
        if needle in window:
            return code
    return None


# 模型对计划簿记工具的参数名幻觉 → 真实参数名。
# 实测 760 次工具调用中 10 次因 unexpected keyword argument 失败，集中在
# finish_subtask 被传成 outcome / subject_idx（真名为 subtask_outcome /
# subtask_idx）。工具定义在第三方包里不可改，故在注册前包一层。
_PLAN_ARG_ALIASES: dict[str, tuple[str, ...]] = {
    "subtask_idx": (
        "subject_idx", "subtask_index", "task_idx", "step_idx", "idx", "index",
    ),
    "subtask_outcome": ("outcome", "subtask_result", "result"),
    "subtask_state": ("state", "status"),
}


async def _tool_result_text_from_memory(memory: Any, tool_call_id: str) -> str:
    """从 memory 里按 tool_call_id 取本次工具结果的文本。

    agentscope 的 ``_acting`` 对普通工具返回 None，工具结果只落在 memory 的
    ToolResultBlock 上。台账若不看这里，output_len 与软失败判定永远是 0。
    只回看最近若干条消息，避免长会话下每次工具调用都全量扫描。
    """
    try:
        msgs = await memory.get_memory()
    except Exception:
        return ""
    try:
        for msg in reversed(list(msgs or [])[-12:]):
            content = getattr(msg, "content", None)
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") != "tool_result":
                    continue
                if tool_call_id and block.get("id") != tool_call_id:
                    continue
                return _extract_result_text(block.get("output"))
    except Exception:
        return ""
    return ""


def _tolerate_plan_arg_aliases(fn: Any) -> Any:
    """把簿记工具上的参数名幻觉映射回真名，schema 仍保持真名。

    只在"真名缺失且别名存在"时改名，模型显式给对的正确参数永不被覆盖。
    ``functools.wraps`` + 显式 ``__signature__`` 保证 agentscope 生成给模型
    的 schema 仍是原始真名，不会因包装而把幻觉固化进工具定义。
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn

    applicable = {
        alias: real
        for real, aliases in _PLAN_ARG_ALIASES.items()
        if real in sig.parameters
        for alias in aliases
        if alias not in sig.parameters
    }
    if not applicable:
        return fn

    def _fix(kwargs: dict[str, Any]) -> dict[str, Any]:
        for alias, real in applicable.items():
            if alias not in kwargs:
                continue
            if real not in kwargs:
                kwargs[real] = kwargs.pop(alias)
                logger.info(
                    "plan tool %s: mapped hallucinated arg %r -> %r",
                    getattr(fn, "__name__", "?"),
                    alias,
                    real,
                )
            else:
                # 真名已给出：别名是冗余幻觉，必须丢弃，否则原函数会因
                # unexpected keyword argument 直接报错。
                kwargs.pop(alias)
                logger.info(
                    "plan tool %s: dropped redundant arg %r (real arg %r present)",
                    getattr(fn, "__name__", "?"),
                    alias,
                    real,
                )
        return kwargs

    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def _aw(*args: Any, **kwargs: Any) -> Any:
            return await fn(*args, **_fix(kwargs))

        _aw.__signature__ = sig
        return _aw

    @functools.wraps(fn)
    def _sw(*args: Any, **kwargs: Any) -> Any:
        return fn(*args, **_fix(kwargs))

    _sw.__signature__ = sig
    return _sw


def _tolerate_missing_subtask_fields(fn: Any) -> Any:
    """模型写 subtask 时漏字段是常态，别把整份计划一起拒掉。

    ``create_plan`` 的 subtasks、``revise_current_plan`` 的 subtask 最后都喂给
    pydantic ``SubTask``，三个字段（name / description / expected_outcome）全
    必填。实测（2026-11-26/27，台账 ``event=tool_call`` ``tool=create_plan``）
    模型给的子任务常常只有 ``description``，于是同一次调用连撞 4 条
    ``Input validation error: 'name' is required``——每次都是一整轮推理白烧，
    用户那边就是"计划建不起来/卡住"。

    这里只**补缺失**、不改写模型已给出的值，且每次补都记一行 info，方便统计
    模型输出的缺字段率；子任务本身缺名时用描述首句当名字（计划卡一行一条，
    太长会被前端截断）。与 :func:`_tolerate_plan_arg_aliases` 同属参数容错，
    故也只在装饰阶段做一次。
    """
    from coapis.compat.plan import SubTask  # as2: 2.x 无 agentscope.plan

    name_attr = getattr(fn, "__name__", "") or ""
    if name_attr not in ("create_plan", "revise_current_plan"):
        return fn

    _CUT = _re.compile(r"[，。；;,.!?！？\n\r]")

    def _text(value: Any) -> str:
        if isinstance(value, str):
            return value.strip()
        return "" if value is None else str(value).strip()

    def _clip(value: str, limit: int) -> str:
        return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"

    def _fix(kwargs: dict[str, Any]) -> dict[str, Any]:
        def _norm(raw: Any) -> Any:
            if not isinstance(raw, dict):
                return raw  # 已是 SubTask 实例：原样交给 pydantic
            item = dict(raw)
            desc = _text(item.get("description"))
            named = _text(item.get("name"))
            outcome = _text(item.get("expected_outcome"))
            filled: list[str] = []
            if not desc and named:
                item["description"] = named
                desc = named
                filled.append("description")
            if not named:
                head = _text(_CUT.split(desc)[0]) if desc else ""
                item["name"] = _clip(head, 40) if head else "未命名子任务"
                named = item["name"]
                filled.append("name")
            if not desc:
                item["description"] = named
                filled.append("description")
            if not outcome:
                item["expected_outcome"] = (
                    f"完成：{_clip(desc or named, 60)}" if (desc or named)
                    else "本子任务的产出可被核对"
                )
                filled.append("expected_outcome")
            if filled:
                logger.info(
                    "plan tool %s: 子任务缺字段 %s，已按描述补齐（模型输出不完整）",
                    name_attr,
                    "+".join(filled),
                )
            if not filled:
                return item  # 模型给全了：原样透传，一个字节都不动
            try:
                # exclude_unset：只回模型真给过的字段，不把 created_at/outcome
                # 这类合成默认值塞回参数里（revise 时会覆盖掉子任务真实状态）
                return SubTask.model_validate(item).model_dump(
                    exclude_unset=True,
                )
            except Exception:  # noqa: BLE001 - 补不上的怪值原样透传，交由原函数报错
                return item

        for key in ("subtasks", "subtask"):
            if key not in kwargs:
                continue
            value = kwargs[key]
            if isinstance(value, list):
                kwargs[key] = [_norm(v) for v in value]
            elif isinstance(value, dict):
                kwargs[key] = _norm(value)
        return kwargs

    # 必须分协程/同步两支。真链路里 ``PlanNotebook.create_plan`` 是
    # ``async def``：只留同步支时包裹层会把**协程对象**原样返回，toolkit
    # 判定 ``must return a ToolResponse ... but got coroutine`` 直接打回，
    # 计划一次都建不起来（2026-11-27 dev 真流量实锤）。本函数只补缺失
    # 字段、不改 schema，故无需像别名层那样重写 __signature__。
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def _aw(*args: Any, **kwargs: Any) -> Any:
            return await fn(*args, **_fix(kwargs))

        return _aw

    @functools.wraps(fn)
    def _sw(*args: Any, **kwargs: Any) -> Any:
        return fn(*args, **_fix(kwargs))

    return _sw



# 计划收口后模型常再重复调一次簿记工具，agentscope 便回
# ``Error: The current plan is None``。实测 8 次全部是这个模式（finish_plan
# 成功后又调 finish_subtask），并非跨轮持久化断链。这类调用重试也只会再
# 失败一次，故在调用前就拦下，返回明确的"无需重复登记"提示：既停止重试，
# 也停止把幂等噪音记成真失败。
_PLAN_SETTLED_HINT = (
    "当前没有活动计划（可能已收口）。该子任务无需重复登记，"
    "也不要重试簿记工具——直接给出最终回答即可。"
)

_IDEMPOTENT_BOOKKEEPING_TOOLS = frozenset({"finish_subtask", "update_subtask_state"})

# v21-C（决策 D2）：判断「这一轮到底有没有在做计划」只认这几个工具名。
# 计划生命周期层的轮次归属用它打点，取代旧的「消息里有 tool_use 就算」。
_PLAN_TOUCH_TOOLS: frozenset[str] = frozenset(
    {
        "create_plan",
        "revise_current_plan",
        "finish_plan",
        "finish_subtask",
        "update_subtask_state",
    },
)


def _make_bookkeeping_idempotent(fn: Any, notebook: Any) -> Any:
    """无活动计划时不执行簿记工具，直接回幂等提示。"""
    if getattr(fn, "__name__", "") not in _IDEMPOTENT_BOOKKEEPING_TOOLS:
        return fn
    if not inspect.iscoroutinefunction(fn):
        return fn
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn

    from coapis.compat import TextBlock as _TB
    from agentscope.tool import ToolResponse as _TR

    @functools.wraps(fn)
    async def _aw(*args: Any, **kwargs: Any) -> Any:
        if getattr(notebook, "current_plan", None) is None:
            logger.info(
                "plan tool %s skipped: no active plan (idempotent no-op)",
                getattr(fn, "__name__", "?"),
            )
            return _TR(
                content=[_TB(type="text", text=_PLAN_SETTLED_HINT)],
            )
        return await fn(*args, **kwargs)

    _aw.__signature__ = sig
    return _aw


async def _run_scene_evolution(
    agent: "CoApisAgent",
    scene_id: str,
    scene_name: str,
    message: str,
    response: str,
    user_id: str,
) -> None:
    """Evolve a scene's shared knowledge base from one conversation.

    Runs as a detached task after POST_EXECUTE so the user's reply is never
    delayed. Shared entries land in the scene's global agent directory
    (``agents/scene-{scene_id}/MEMORY.md``), which every member of that scene
    reads from.
    """
    from ..constant import AGENTS_DIR
    from ..evolution.dual_layer_evolution import DualLayerEvolutionEngine

    try:
        # The engine resolves agents_dir as data_dir / "agents"; passing
        # AGENTS_DIR.parent makes it resolve to the authoritative AGENTS_DIR.
        engine = DualLayerEvolutionEngine(
            data_dir=AGENTS_DIR.parent,
            model=agent.model,
        )
        shared, personal = await engine.evolve(
            scene_id=scene_id,
            user_id=user_id,
            conversation=[
                {"role": "user", "content": message},
                {"role": "assistant", "content": response},
            ],
            metadata={"scene_name": scene_name},
        )
        logger.info(
            "Scene evolution %s: shared=%s personal=%s",
            scene_id,
            (shared[:60] if shared else None),
            (personal[:60] if personal else None),
        )
    except Exception as exc:
        logger.warning("Scene evolution failed for %s: %s", scene_id, exc)


def _memory_retrieval_timeout_seconds() -> float:
    """记忆检索的硬预算（秒）。

    检索挂在提示词组装路径上：不卡预算，它就是首字延迟的一部分——
    实测有一次检索吃掉 164 秒才吐出第一个字。宁可这一轮不带记忆，
    也不能让用户干等。
    """
    try:
        raw = float(
            os.environ.get(
                "COAPIS_MEMORY_RETRIEVAL_TIMEOUT_SECONDS", "8",
            ),
        )
    except (TypeError, ValueError):
        return 8.0
    return raw if 0.0 < raw <= 60.0 else 8.0


class CoApisAgent(ToolGuardMixin, ReActAgent):
    """CoApis Agent with integrated tools, skills, and memory management.

    This agent extends ReActAgent with:
    - Built-in tools (shell, file operations, browser, etc.)
    - Dynamic skill loading from working directory
    - Memory management with auto-compaction
    - Bootstrap guidance for first-time setup
    - System command handling (/compact, /new, etc.)
    - Tool-guard security interception (via ToolGuardMixin)

    MRO note
    ~~~~~~~~
    ``ToolGuardMixin`` overrides ``_acting`` and ``_reasoning`` via
    Python's MRO: CoApisAgent → ToolGuardMixin → ReActAgent.  If you
    add a ``_acting`` or ``_reasoning`` override in this class, you
    **must** call ``super()._acting(...)`` / ``super()._reasoning(...)``
    so the guard interception remains active.
    """

    def __init__(
        self,
        agent_config: "AgentProfileConfig",
        env_context: Optional[str] = None,
        mcp_clients: Optional[List[Any]] = None,
        memory_manager: BaseMemoryManager | None = None,
        context_manager: BaseContextManager | None = None,
        request_context: Optional[dict[str, str]] = None,
        namesake_strategy: NamesakeStrategy = "skip",
        workspace_dir: Path | None = None,
        task_tracker: Any | None = None,
        plan_notebook: Any | None = None,
    ):
        """Initialize CoApisAgent.

        Args:
            agent_config: Agent profile configuration containing all settings
                including running config (max_iters, max_input_length,
                memory_compact_threshold, etc.) and language setting.
            env_context: Optional environment context to prepend to
                system prompt
            mcp_clients: Optional list of MCP clients for tool
                integration
            memory_manager: Optional memory manager instance. Pass ``None``
                to disable the memory manager entirely.
            context_manager: Optional context manager instance
            request_context: Optional request context with session_id,
                user_id, channel, agent_id
            namesake_strategy: Strategy to handle namesake tool functions.
                Options: "override", "skip", "raise", "rename"
                (default: "skip")
            workspace_dir: Workspace directory for reading prompt files
                (if None, uses global WORKING_DIR)
        """
        # Framework requires super().__init__() before any self.xxx assignment.
        # Call it first with a minimal placeholder, then overwrite everything.
        from agentscope.model import OpenAIChatModel
        super().__init__(
            name="Friday",
            model=None,
            sys_prompt="",
            toolkit=None,
            memory=InMemoryMemory(),
            formatter=None,
            max_iters=15,
        )

        # Now safe to set all attributes
        self._agent_config = agent_config
        self._env_context = env_context
        self._request_context = dict(request_context or {})
        self._mcp_clients = mcp_clients or []
        # MCP servers get one tool group each (ToolManager); keywords come
        # from the server name so a query naming a server pre-equips it.
        self._mcp_group_keywords: dict[str, set[str]] = {}
        self._namesake_strategy = namesake_strategy
        self._workspace_dir = workspace_dir or WORKING_DIR
        self._task_tracker = task_tracker
        # v19 P1-5：本轮用户点名技能（biz_params.skills → meta → msg.metadata
        # → runner 写入）。只作用本轮：agent 实例每轮新建，天然无需清理。
        # 点名走"直装"路径，不进关键词/判官，台账 origin=user_picked 单列
        # ——人工点名不许混进判断命中率，否则判官战绩被掺水。
        self._picked_skills: list[str] = []
        self.plan_notebook = plan_notebook  # Connect PlanNotebook to agent

        # 计划审查岗（判断中枢二期）：计划一落地就看一眼「这计划做得下去吗」。
        # 发射即忘——主链不等它；判出问题由 _inject_plan_review_hint 写进记忆，
        # 下一轮推理时生效。岗位关掉时这里什么都不发生。
        try:
            self.plan_notebook.register_plan_change_hook(
                "coapis_plan_review",
                self._on_plan_change_review,
            )
        except Exception:
            logger.debug("plan-review hook unavailable", exc_info=True)

        # Governance policy engine
        try:
            from .tools.policy_engine import ToolPolicyEngine
            self._policy_engine = ToolPolicyEngine()
            self._register_policy_rules()
        except Exception:
            self._policy_engine = None
        running_config = agent_config.running
        self._language = agent_config.language

        # Initialize toolkit with built-in tools
        toolkit = self._create_toolkit(namesake_strategy=namesake_strategy)

        # ── 技能触发闭环：开一轮（2026-11-26 治「闭环账本造假」）──
        # CoApisAgent 实例每轮新建，而 trigger tracker 是进程级单例。
        # 在这里开轮 = 结算上一轮攒下的结局 + 清空本轮 trigger 作用域；
        # 不做这件事的话，``get_active_trigger_ids()`` 会把进程历史上
        # 所有 trigger 都带回来，导致每次工具调用都给它们重复落账
        # （dev 实测放大 9.4 倍、单条最多 140 次）。
        try:
            get_trigger_tracker().begin_turn()
        except Exception:
            logger.debug("react_agent: begin_turn failed", exc_info=True)

        # Load and register skills
        self._register_skills(toolkit)

        # Initialize memory_manager and context_manager for use
        # in _build_sys_prompt
        self.memory_manager = memory_manager
        self.context_manager = context_manager

        # Build system prompt
        sys_prompt = self._build_sys_prompt()

        # Create model and formatter using factory method
        _rc = request_context or getattr(self, "_request_context", None) or {}
        # 场景绑定模型：场景指定了 provider+model 就用它，复用现成的
        # "provider:model" 工厂尺子（from_ref），不另起第二套；绑定不可用时
        # 静默回落默认模型 —— 场景指定的东西只能增益，不能把对话卡死。
        _sm = _rc.get("scene_model") if isinstance(_rc, dict) else None
        _sm_provider = str((_sm or {}).get("provider") or (_sm or {}).get("model_provider") or "").strip()
        _sm_name = str((_sm or {}).get("model_name") or (_sm or {}).get("name") or "").strip()
        model = formatter = None
        if _sm_provider and _sm_name:
            try:
                model, formatter = create_model_and_formatter_from_ref(
                    "%s:%s" % (_sm_provider, _sm_name),
                )
                logger.info(
                    "[SceneModel] 场景绑定模型生效: %s:%s (agent=%s)",
                    _sm_provider, _sm_name, agent_config.id,
                )
            except Exception as _sm_exc:
                logger.warning("[SceneModel] 场景绑定模型不可用，回落默认模型: %s", _sm_exc)
                model = formatter = None
        if model is None or formatter is None:
            model, formatter = create_model_and_formatter(agent_id=agent_config.id)
        # 打印**真正解析出来的**模型，而不是 agent_config.active_model：
        # 用户全局偏好会在 model_factory 内覆盖智能体默认，用 active_model
        # 打日志会显示成与实际调用不一致（排查模型选择问题时误导最大）。
        real_slot = getattr(model, "model_key", None)
        if not real_slot:
            inner = getattr(model, "_inner", None)
            pid = getattr(inner, "_provider_id", None)
            mname = getattr(inner, "model_name", None)
            real_slot = f"{pid}/{mname}" if pid and mname else None
        model_info = real_slot or (
            f"{agent_config.active_model.provider_id}/"
            f"{agent_config.active_model.model}"
            if agent_config.active_model
            else "global-fallback"
        )
        logger.info(
            f"Agent '{agent_config.id}' initialized with model: "
            f"{model_info} (class: {model.__class__.__name__})",
        )

        # Now set the real values on the parent (overwriting placeholders)
        self.model = model
        self._sys_prompt = sys_prompt  # property getter reads from _sys_prompt
        self.toolkit = toolkit

        # ── 注册 plan 工具（补齐父类 __init__ 跳过的注册逻辑）──
        # 父类 ReActAgent.__init__ 会在传入 plan_notebook 时自动注册 plan 工具，
        # 但 CoApisAgent 用最小化参数调 super().__init__()（不传 plan_notebook），
        # 所以必须在这里补注册，否则 create_plan 等工具不会出现在 toolkit 中。
        if self.plan_notebook is not None:
            self._register_plan_tools(self.plan_notebook.list_tools())

        self.formatter = formatter
        self.max_iters = running_config.max_iters
        self._loop_protection_threshold = running_config.loop_protection_threshold

        logger.info(
            "CoApisAgent '%s' initialized: max_iters=%s, loop_protection_threshold=%s",
            agent_config.id, self.max_iters, self._loop_protection_threshold
        )

        # ToolSchemaRouter 已摘除（D3 拍板：删除）。历史：接线后恒为恒等变换，
        # QRR 动态裁剪曾把 web_search / browser_use 从 LLM 上下文里静默丢掉，
        # 智能体直接不会用它们。tool_schema_router.py 已移入 .trash/deadcode_20261012/
        # （2026-10-12 治理层放行）；若将来要恢复动态裁剪，从回收站取回，
        # 必须先重验「工具不被静默丢弃」再接线。
        # 设计债记录见 tech_docs/设计方案-实现偏离审计报告-2026-10-11.md（P1）。

        # Configure agentscope built-in memory compression
        #
        # The window is resolved once, here: the budget gate needs it even
        # when compaction is switched off ("no compaction" must not mean "no
        # limit"), and _build_compression_config consumes the same number, so
        # the gate and the compactor cannot disagree about what fits.
        self.compression_window = resolve_for_model(
            model,
            running_config,
            chars_per_token=(
                running_config.light_context_config.context_compact_config
                .formatted_chars_per_token
            ),
        )
        self.compression_config = self._build_compression_config(
            running_config,
            model,
            window=self.compression_window,
        )

        # Register memory tools provided by the memory manager
        if self.memory_manager is not None:
            memory_tools = self.memory_manager.list_memory_tools()
            for tool_fn in memory_tools:
                self.toolkit.register_tool_function(
                    tool_fn,
                    namesake_strategy=self._namesake_strategy,
                )
            logger.debug(
                "Registered memory tools: %s",
                [fn.__name__ for fn in memory_tools],
            )

        # Configure context manager memory if available
        if self.context_manager is not None:
            self.memory: "AgentContext" = (
                self.context_manager.get_agent_context()
            )
            logger.debug("Context manager configured")

        # ── Context budget gate (D3: cover every call site) ──
        # Compaction measures sys_prompt + history and never sees the tool
        # schemas, which are the biggest fixed cost we pay on every step.
        # Wrapping the model is the only place that sees the real prompt,
        # and every consumer (AgentCore, evolution, evaluation) calls the
        # same model object, so they are gated by construction.
        _ccc = running_config.light_context_config.context_compact_config
        self.context_guard = build_budget_guard(
            self.model,
            self.compression_window,
            compact_threshold_ratio=_ccc.compact_threshold_ratio,
            compaction_input_ratio=_ccc.compaction_input_ratio,
            keep_chars_floor=int(
                self.compression_window.to_chars(
                    self.compression_window.effective_tokens
                    * _ccc.compact_threshold_ratio
                    * 0.5,
                ),
            ),
            memory_provider=lambda: getattr(self, "memory", None),
            agent_name=agent_config.id,
            map_reduce=getattr(_ccc, "compaction_map_reduce", True),
            compaction_timeout=getattr(
                _ccc,
                "compaction_timeout_seconds",
                None,
            ),
            compaction_global_timeout=getattr(
                _ccc,
                "compaction_global_timeout_seconds",
                None,
            ),
        )
        self.model = self.context_guard

        # Compaction is deferred off the user's turn (拍板 D): the upstream
        # call site is the top of the reasoning loop, so these two fields
        # carry "the history is over budget" from that loop to the runner,
        # which runs it after the reply is delivered.
        self._compaction_due = False
        self._compaction_task: asyncio.Task | None = None
        # B5: the compaction slot budget is derived from how many live
        # sessions have a compaction queued, so the agents have to be
        # countable.  WeakSet: an agent that is garbage collected stops
        # consuming slots.
        _LIVE_AGENTS.add(self)

        # Setup command handler
        self.command_handler = CommandHandler(
            agent_name=self.name,
            memory=self.memory,
            memory_manager=self.memory_manager,
            context_manager=self.context_manager,
        )

        # ── Runtime Hook Manager (QwenPaw 8-Phase system) ──
        self._hook_manager = HookManager()
        self._register_runtime_hooks()

        # Register hooks
        self._register_hooks()

    def _register_runtime_hooks(self) -> None:
        """Register builtin runtime hooks into the 8-Phase HookManager.

        Builtin hooks run before any user-registered hooks of the same phase.
        """
        from .runtime.hooks import (
            HookPhase,
            BaseHook,
            default_manager,
        )
        manager = self._hook_manager

        class _AuditLogHook(BaseHook):
            builtin = True
            phase = HookPhase.POST_POST_PROCESS

            async def run(self, ctx):
                try:
                    data = ctx.data or {}
                    from ..tools.audit_log import audit_log
                    await audit_log(
                        action="log",
                        actor=str(data.get("user_id") or data.get("agent_id") or "system"),
                        operation=f"agent.{ctx.phase.value.lower()}",
                        resource=str(data.get("agent_id") or ""),
                        result="success",
                        detail=f"latency_ms={data.get('latency_ms')} response_len={len(data.get('response', '') or '')}",
                    )
                except Exception:
                    pass
                return HookState.CONTINUE

        manager.register(_AuditLogHook())

        # Scene shared-memory evolution (POST_EXECUTE). A chat that runs inside
        # a scene evolves that scene's shared knowledge base. Scene identity is
        # passed explicitly by POST_EXECUTE. Non-scene chats are skipped, and
        # the work is detached so the reply is never delayed.
        agent = self

        class _SceneEvolutionHook(BaseHook):
            builtin = True
            phase = HookPhase.POST_EXECUTE

            async def run(self, ctx):
                data = ctx.data or {}
                scene_id = data.get("scene_id", "")
                message = data.get("message", "")
                response = data.get("response", "")
                if not scene_id or not message or not response:
                    return HookState.CONTINUE
                # Personal memory is keyed by username (WORKSPACES_DIR /
                # username); request_context carries user_id, which the runner
                # resolves to the workspace owner.
                asyncio.create_task(_run_scene_evolution(
                    agent,
                    scene_id,
                    data.get("scene_name", ""),
                    message,
                    response,
                    data.get("username") or data.get("user_id") or "",
                ))
                return HookState.CONTINUE

        manager.register(_SceneEvolutionHook())

    async def _run_hook(self, phase, data: dict | None = None) -> None:
        """Run runtime hooks for a given phase; ignore short-circuit/skip."""
        ctx = await self._hook_manager.run(phase, data or {})
        if ctx.state == HookState.SKIP_AGENT:
            raise RuntimeError("Hook requested SKIP_AGENT; not yet implemented")
        if ctx.errors:
            logger.debug("Hook errors in %s: %s", phase, ctx.errors)

    def _build_compression_config(
        self, running_config, model, window=None
    ) -> "CompressionConfig | None":
        """Build agentscope's CompressionConfig — the only compactor in Coapis.

        Two things used to be wrong here.

        1. ``trigger_threshold``.  Upstream measures the **formatted prompt**
           with ``CharTokenCounter``, i.e. it counts characters.  The old
           conversion used ``token_count_estimate_divisor`` (4), a *raw-bytes*
           heuristic for a different counter, while a formatted prompt
           measures ~4.7 chars/token on the dev model.  That put the trigger
           at ~156% of the model window: compaction could only have fired
           after the request had already overflowed.  It is now calibrated by
           ``formatted_chars_per_token``.
        2. ``keep_recent=3`` was a hardcoded guess.  The default comes from
           config, and ``LightContextManager.pre_reasoning`` re-derives it
           per step from the live token budget.

        Args:
            running_config: The agent's running configuration.
            model: The session model.  Upstream compresses with
                ``compression_config.compression_model or self.model``, so
                leaving ``compression_model`` as None reuses this model;
                ``compaction_model_id`` overrides it.

        Returns:
            CompressionConfig if compaction is enabled, None otherwise.
        """
        try:
            from coapis.compat.agent import CompressionConfig
            from coapis.compat import CharTokenCounter

            lcc = running_config.light_context_config
            ccc = lcc.context_compact_config

            if window is None:
                # Window comes from the model itself (D1), scaled by the
                # safety factor; max_input_length is only the fallback.
                # See agents/context/window_source.py — the single source.
                window = resolve_for_model(
                    model,
                    running_config,
                    chars_per_token=ccc.formatted_chars_per_token,
                )

            if not ccc.enabled:
                logger.debug("Context compaction disabled in config")
                return None

            trigger_tokens = int(
                window.effective_tokens * ccc.compact_threshold_ratio,
            )
            char_threshold = window.to_chars(trigger_tokens)

            compression_model = None
            compression_formatter = None
            if ccc.compaction_model_id:
                try:
                    (
                        compression_model,
                        compression_formatter,
                    ) = create_model_and_formatter_from_ref(
                        ccc.compaction_model_id,
                    )
                except Exception as exc:
                    compression_model = None
                    compression_formatter = None
                    logger.warning(
                        "compaction_model_id %r is unusable (%s); "
                        "compressing with the session model instead.",
                        ccc.compaction_model_id,
                        exc,
                    )

            config = CompressionConfig(
                enable=True,
                agent_token_counter=CharTokenCounter(),
                trigger_threshold=char_threshold,
                keep_recent=ccc.keep_recent_default,
                compression_model=compression_model,
                compression_formatter=compression_formatter,
            )
            logger.info(
                "Memory compaction enabled: trigger=%d formatted chars "
                "(= %d tokens at %.2f chars/token), window=%d (%s), "
                "keep_recent=%d, model=%s",
                char_threshold,
                trigger_tokens,
                window.chars_per_token,
                window.effective_tokens,
                window.source,
                ccc.keep_recent_default,
                ccc.compaction_model_id or "session model",
            )
            return config
        except Exception as e:
            logger.warning(
                "Failed to build compression config: %s. "
                "Memory compaction disabled.",
                e,
            )
            return None

    def _create_toolkit(
        self,
        namesake_strategy: NamesakeStrategy = "skip",
    ) -> Toolkit:
        """Create and populate toolkit with built-in tools.

        Args:
            namesake_strategy: Strategy to handle namesake tool functions.
                Options: "override", "skip", "raise", "rename"
                (default: "skip")

        Returns:
            Configured toolkit instance
        """
        toolkit = Toolkit()

        # Tools enabled/disabled are managed ONLY at global config.tools level.
        enabled_tools = {}
        async_execution_tools = {}
        try:
            from coapis.config import load_config as _load_global_config
            _gcfg = _load_global_config()
            if _gcfg and _gcfg.tools and _gcfg.tools.builtin_tools:
                for name, tc in _gcfg.tools.builtin_tools.items():
                    enabled_tools[name] = tc.enabled
                    if name == "execute_shell_command":
                        async_execution_tools[name] = tc.async_execution
        except Exception as e:
            logger.warning("Failed to load global tools config: %s", e)

        # ── Discover tools from plugin registry ──
        from .tools.registry import get_registered_tools
        from .tools.groups import (
            TOOL_GROUPS,
            GROUP_META_DESCRIPTION,
            group_of,
            validate_against_registry,
        )

        registered = get_registered_tools()
        tool_functions = {name: reg.func for name, reg in registered.items()}

        # ── Tool groups (ToolManager) ──
        # Only the always-active groups stay in the model's tool schema from
        # step 1; the rest are equipped on demand through the meta tool
        # ``reset_equipped_tools`` (upstream semantics: absolute, so every
        # call re-derives the active set). Measured on dev: builtin schema
        # 32080 -> 8266 chars at step 1 (-74%).
        groups_enabled = getattr(
            self._agent_config.running,
            "tool_groups_enabled",
            True,
        )
        if groups_enabled:
            for group_name, spec in TOOL_GROUPS.items():
                if spec.get("always_active"):
                    # ``basic`` is agentscope's built-in always-active group:
                    # upstream refuses to create it and excludes it from the
                    # catalog; registering a tool with group_name="basic"
                    # creates it. Core tools therefore can never be switched
                    # off by the model.
                    continue
                toolkit.create_tool_group(
                    group_name,
                    description=spec["description"],
                    active=False,
                )

        # Data-pack descriptions are language-aware. They used to be applied
        # only to the registry field, which never reached the schema because
        # registration reads the function docstring — passing them via
        # ``func_description`` is what makes the pack take effect.
        func_descriptions: dict[str, str] = {}
        try:
            from coapis.system.data_loader import load_tool_descriptions

            func_descriptions = load_tool_descriptions(self._language) or {}
        except Exception:
            func_descriptions = {}

        drift = validate_against_registry(set(tool_functions))
        if drift["missing"] or drift["extra"]:
            logger.warning(
                "Tool group table drifted from registry: ungrouped=%s "
                "(they land in the always-active core group), stale=%s",
                drift["missing"],
                drift["extra"],
            )

        # Register only enabled tools
        for tool_name, tool_func in tool_functions.items():
            # If tool not in config, enable by default (backward compatibility)
            if not enabled_tools.get(tool_name, True):
                logger.debug("Skipped disabled tool: %s", tool_name)
                continue

            # Get async_execution setting (default to False for backward
            # compatibility)
            async_exec = async_execution_tools.get(tool_name, False)

            # Wrap tool function for fault tolerance:
            # 1. Convert dict returns to ToolResponse (agentscope requirement)
            # 2. Catch exceptions and return error ToolResponse instead of crashing
            wrapped_func = _wrap_tool_for_fault_tolerance(tool_func, tool_name)

            toolkit.register_tool_function(
                wrapped_func,
                group_name=(
                    group_of(tool_name) if groups_enabled else "basic"
                ),
                # The registry's name is the single authority.  Upstream
                # defaults the tool name to ``func.__name__``, so a decorator
                # bound to the wrong helper silently renamed the tool (the
                # doc_reader incident: the model saw ``_read_chars_budget``
                # with zero parameters and had no document reader at all).
                func_name=tool_name,
                func_description=func_descriptions.get(tool_name) or None,
                namesake_strategy=namesake_strategy,
                async_execution=async_exec,
            )
            logger.debug(
                "Registered tool: %s (group=%s, async_execution=%s)",
                tool_name,
                group_of(tool_name) if groups_enabled else "basic",
                async_exec,
            )

        # Auto-register background task management tools if any *enabled*
        # tool has async_execution set
        has_async_tools = any(
            async_execution_tools.get(name, False)
            for name in tool_functions
            if enabled_tools.get(name, True)
        )
        if has_async_tools:
            try:
                toolkit.register_tool_function(
                    toolkit.view_task,
                    namesake_strategy=namesake_strategy,
                )
                toolkit.register_tool_function(
                    toolkit.wait_task,
                    namesake_strategy=namesake_strategy,
                )
                toolkit.register_tool_function(
                    toolkit.cancel_task,
                    namesake_strategy=namesake_strategy,
                )
                logger.debug(
                    "Registered background task management tools "
                    "(view_task, wait_task, cancel_task)",
                )
            except Exception as e:
                logger.warning(
                    f"Failed to register task management tools: {e}",
                )

        # ── Meta tool: the model's entry point to the tool catalog ──
        # ``get_json_schemas`` auto-generates its parameter schema from the
        # registered group descriptions, so the catalog costs ~100 chars per
        # group (measured: 12 groups ≈ 2.3K chars) while the gated tools it
        # can summon are what leaves the schema. Upstream's own docstring
        # already states the absolute semantics, so it is used verbatim.
        if groups_enabled:
            try:
                toolkit.register_tool_function(
                    toolkit.reset_equipped_tools,
                    namesake_strategy=namesake_strategy,
                    func_description=GROUP_META_DESCRIPTION,
                )
                logger.debug("Registered tool-group meta tool")
            except Exception as e:
                logger.warning("Failed to register reset_equipped_tools: %s", e)

        return toolkit

    #: Plan tools kept in the schema from step 1: enough to open a plan and
    #: to close one.  The other six (subtask bookkeeping, revision, history)
    #: are equipped by the plan-change hook the moment a plan exists.
    #: Measured on dev: all eight cost **7,247 chars of function schema on
    #: every turn**, including the chatty turns that never plan — 13% of the
    #: fixed overhead for a capability most turns do not use.
    PLAN_CORE_TOOLS: frozenset[str] = frozenset({"create_plan", "finish_plan"})

    def _register_plan_tools(self, tool_fns: list[Any]) -> None:
        """Register the plan toolset lazily: core two now, the rest on demand.

        Registration is what puts a tool in the model's schema, so the eight
        plan tools were paid for on every single reasoning step.  A plan can
        only exist after ``create_plan`` ran, so the six bookkeeping tools
        (``view_subtasks``, ``update_subtask_state``, ``finish_subtask``,
        ``revise_current_plan``, ``view_historical_plans``,
        ``recover_historical_plan``) are registered by the notebook's
        plan-change hook, i.e. exactly when there is a plan to bookkeep.
        A session restored with a plan already in place equips them at
        startup — the lazy set is never withheld from a turn that has a plan.
        """
        tool_fns = [
            _make_bookkeeping_idempotent(
                _tolerate_missing_subtask_fields(
                    _tolerate_plan_arg_aliases(fn),
                ),
                self.plan_notebook,
            )
            for fn in tool_fns
        ]
        core = [fn for fn in tool_fns if fn.__name__ in self.PLAN_CORE_TOOLS]
        lazy = [fn for fn in tool_fns if fn.__name__ not in self.PLAN_CORE_TOOLS]

        for fn in core:
            self.toolkit.register_tool_function(
                fn,
                namesake_strategy=self._namesake_strategy,
            )
        self._plan_lazy_tools: list[Any] = lazy

        if getattr(self.plan_notebook, "current_plan", None) is not None:
            self._equip_lazy_plan_tools("restored plan")
        elif lazy:
            try:
                self.plan_notebook.register_plan_change_hook(
                    "coapis_lazy_plan_tools",
                    self._on_plan_change_equip_tools,
                )
            except Exception:
                logger.debug(
                    "plan-change hook unavailable; registering all plan tools",
                    exc_info=True,
                )
                self._equip_lazy_plan_tools("hook unavailable")

        logger.info(
            "Plan tools registered: %d core (+%d lazy on plan creation) for "
            "agent '%s'",
            len(core),
            len(lazy),
            self.agent_id if hasattr(self, "agent_id") else "?",
        )

    def _on_plan_change_equip_tools(self, _nb: Any, plan: Any) -> None:
        """Plan-change hook: a plan means the bookkeeping tools are needed."""
        if plan is not None and getattr(self, "_plan_lazy_tools", None):
            self._equip_lazy_plan_tools("plan created")

    def _on_plan_change_review(self, _nb: Any, plan: Any) -> None:
        """计划审查岗入口（计划变更钩子）：只判刚写出来的计划，不阻塞主链。

        计划已经在跑（有步骤不是 todo）就不再判——那是验收岗的活。
        """
        if plan is None:
            return
        try:
            from ..decision.hub_plan_review import collect, fire_plan_review

            hub = self._decision_hub()
            if hub is None or not hub.post_enabled("plan_review"):
                return
            snap = collect(self.plan_notebook)
            if snap is None or snap["in_progress"]:
                return  # 没有计划，或已经在执行中——那是验收岗的活
            fire_plan_review(
                self.plan_notebook,
                scope=self._decision_scope(purpose="plan_review"),
                hub=hub,
                skills=getattr(self, "_on_demand_skill_summaries", None),
                on_verdict=self._inject_plan_review_hint,
            )
        except Exception:  # pragma: no cover
            logger.debug("[plan-review] 发射失败（不影响主链）", exc_info=True)

    async def _inject_plan_review_hint(self, res: dict) -> None:
        """计划审查提示：写进记忆，下一轮推理时生效（一期只有建议权）。"""
        try:
            from coapis.compat import Msg, TextBlock, tool_use_input
            from ..decision.hub_plan_review import review_hint

            hint = review_hint(res)
            if not hint:
                return
            await self.memory.add(
                Msg(
                    "system",
                    [TextBlock(type="text", text=hint)],
                    "system",
                    name="coapis_plan_review_hint",
                ),
                # v19 P1-2：必须打 HINT 标记。上游 ReActAgent 用
                # delete_by_mark(HINT) 清临时提示——不打标记 = 审查结论
                # 永久留在历史里逐轮堆积（还会进压缩），与"生效一次"的设计相反。
                marks=_MemoryMark.HINT,
            )
            logger.info(
                "[plan-review] 计划提示已注入 action=%s",
                str(res.get("action") or ""),
            )
        except Exception:  # pragma: no cover
            logger.debug("plan-review hint injection skipped", exc_info=True)

    def _equip_lazy_plan_tools(self, reason: str) -> None:
        """Move the deferred plan tools into the toolkit (idempotent)."""
        pending = list(getattr(self, "_plan_lazy_tools", []) or [])
        if not pending:
            return
        self._plan_lazy_tools = []
        for fn in pending:
            try:
                self.toolkit.register_tool_function(
                    fn,
                    namesake_strategy=self._namesake_strategy,
                )
            except Exception:
                logger.warning(
                    "Deferred plan tool %s failed to register",
                    fn.__name__,
                    exc_info=True,
                )
        try:
            self.plan_notebook.remove_plan_change_hook("coapis_lazy_plan_tools")
        except Exception:
            logger.debug("plan-change hook removal skipped", exc_info=True)
        logger.info(
            "Plan tools equipped (%d) for agent '%s': %s",
            len(pending),
            getattr(self, "agent_id", "?"),
            reason,
        )

    def apply_query_preactivation(self, query: str) -> list[str]:
        """Pre-equip tool groups whose keywords match the incoming *query*.

        A step-1 latency optimization only: ``reset_equipped_tools`` has
        absolute semantics, so the first call the model makes re-derives the
        active set from scratch. Returns the groups activated (empty when the
        query matches nothing, in which case only the core group is equipped).
        """
        from .tools.groups import active_groups_for_query

        hits = set(active_groups_for_query(query or ""))
        lowered = (query or "").lower()
        for group_name, keywords in (self._mcp_group_keywords or {}).items():
            if group_name in hits:
                continue
            if any(k in lowered for k in keywords):
                hits.add(group_name)
        if not hits:
            return []
        groups = sorted(hits)
        try:
            self.toolkit.update_tool_groups(groups, active=True)
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("Tool group pre-activation failed: %s", e)
            return []
        logger.info("Tool groups pre-activated for query: %s", ", ".join(groups))
        return groups

    def _register_skills(self, toolkit: Toolkit) -> None:
        """Load and register skills from workspace directory.

        Two-tier loading strategy:
        - always_load=True skills: registered immediately (core)
        - always_load=False skills: deferred until user intent match (on-demand)

        Also builds a SkillSelector index for fast keyword-based skill selection.

        Args:
            toolkit: Toolkit to register skills to
        """
        workspace_dir = self._workspace_dir or WORKING_DIR

        ensure_skills_initialized(workspace_dir)

        request_context = getattr(self, "_request_context", {})
        channel_name = request_context.get("channel", "console")

        effective_skills = resolve_effective_skills(
            workspace_dir,
            channel_name,
        )

        working_skills_dir = get_workspace_skills_dir(Path(workspace_dir))

        # Store on-demand skills for lazy loading
        # Value: (skill_dir, trigger_keywords)
        self._on_demand_skills: dict[str, tuple[Path, list[str]]] = {}
        self._core_skills: dict[str, Path] = {}
        self._toolkit = toolkit

        # Skill pool for fallback when skill not in workspace
        from .skills_manager import get_skill_pool_dir
        skill_pool_dir = get_skill_pool_dir()

        # ── Collect all skill metadata for SkillSelector index ──
        skill_meta_list: list[dict] = []

        # ── S1: Scene priority skills → core registration ──
        # The scene table is the authoritative source (D1); the runner reads it
        # per request, so this list is always current. Order in the list IS the
        # priority order. First MAX_SCENE_CORE_SKILLS entries are registered as
        # core (full SKILL.md in prompt); the rest fall back to on-demand.
        scene_names = [s for s in (request_context.get("scene_skills") or []) if s]
        scene_name = request_context.get("scene_name", "")
        scene_core: dict[str, Path] = {}
        scene_overflow: list[str] = []
        scene_ghosts: list[str] = []
        tracker = get_trigger_tracker()

        for scene_pos, skill_name in enumerate(scene_names):
            skill_dir = working_skills_dir / skill_name
            if not skill_dir.exists():
                pool_dir = skill_pool_dir / skill_name
                skill_dir = pool_dir if pool_dir.exists() else None
            if skill_dir is None:
                # Ghost skill: declared by the scene but never installed.
                scene_ghosts.append(skill_name)
                tracker.record_trigger_event(
                    skill_name=skill_name,
                    trigger_method="ghost",
                    matched_keywords=[],
                    user_message="",
                    agent=request_context.get("agent_id", "default"),
                    user=request_context.get("username", "unknown"),
                    session_id=request_context.get("session_id", ""),
                    scene_id=request_context.get("scene_id", ""),
                    workspace_id=request_context.get("workspace_id", ""),
                    channel=request_context.get("channel", "console"),
                    scene_name=scene_name,
                )
                logger.warning(
                    "[SceneGhost] scene '%s' declares skill '%s' which is not "
                    "installed in workspace '%s' nor the skill pool — skipped.",
                    scene_name, skill_name, workspace_dir,
                )
                continue

            always_load = self._get_skill_always_load(skill_dir)
            desc = self._get_skill_summary(skill_dir)
            trigger_keywords = self._get_skill_trigger_keywords(skill_dir)
            legacy_triggers = self._get_skill_triggers(
                skill_dir, getattr(self, "_workspace_dir", None),
            ) or []
            skill_meta_list.append({
                "name": skill_name,
                "dir": str(skill_dir),
                "trigger_keywords": trigger_keywords,
                "always_load": always_load,
                "description": desc,
                "scene_priority": True,
                "scene_priority_rank": scene_pos + 1,
            })

            if len(scene_core) < MAX_SCENE_CORE_SKILLS:
                if self._scan_and_register_skill(
                    skill_name,
                    skill_dir,
                    "scene",
                    ["scene_priority"],
                    "",
                    tracker,
                    request_context,
                ):
                    scene_core[skill_name] = skill_dir
                    self._core_skills[skill_name] = skill_dir
                else:
                    scene_ghosts.append(skill_name)
            else:
                scene_overflow.append(skill_name)

        self._scene_core_skills = list(scene_core.keys())
        self._scene_overflow_skills = scene_overflow
        self._scene_ghost_skills = scene_ghosts

        if scene_overflow:
            logger.info(
                "[ScenePriority] scene '%s' declares %d skills; core cap is %d — "
                "%s stays on-demand (keyword-triggered only)",
                scene_name, len(scene_names), MAX_SCENE_CORE_SKILLS,
                ", ".join(scene_overflow),
            )

        for skill_name in effective_skills:
            if skill_name in scene_core:
                # Already registered as scene-priority core.
                continue
            skill_dir = working_skills_dir / skill_name
            # Fallback: if not in workspace, try skill pool
            if not skill_dir.exists():
                pool_dir = skill_pool_dir / skill_name
                if pool_dir.exists():
                    skill_dir = pool_dir
                else:
                    continue

            # Read always_load from SKILL.md frontmatter (new field)
            always_load = self._get_skill_always_load(skill_dir)
            # Fallback: read legacy priority field
            priority = self._get_skill_priority(skill_dir)
            # Use clean trigger_keywords for SkillSelector index
            # (NOT _get_skill_triggers which mixes in patterns/hints)
            trigger_keywords = self._get_skill_trigger_keywords(skill_dir)
            # Keep legacy triggers for _load_on_demand_skills Phase 2 fallback
            legacy_triggers = self._get_skill_triggers(skill_dir, getattr(self, '_workspace_dir', None)) or []
            desc = self._get_skill_summary(skill_dir)

            # Build metadata for SkillSelector (clean keywords only)
            skill_meta_list.append({
                "name": skill_name,
                "dir": str(skill_dir),
                "trigger_keywords": trigger_keywords,
                "always_load": always_load,
                "description": desc,
            })

            # Classify: always_load → core, otherwise → on-demand
            if always_load or priority == "core":
                self._core_skills[skill_name] = skill_dir
                try:
                    toolkit.register_agent_skill(str(skill_dir))
                    CoApisAgent._cap_skill_index(toolkit, skill_name)
                    logger.debug("Registered core skill: %s", skill_name)
                except Exception as e:
                    logger.error(
                        "Failed to register skill '%s': %s",
                        skill_name, e,
                    )
            else:
                self._on_demand_skills[skill_name] = (skill_dir, legacy_triggers)
                # Register summary-only entry so LLM knows the skill exists
                self._register_skill_summary(toolkit, skill_dir)
                logger.debug(
                    "Deferred on-demand skill: %s (triggers=%s, pool=%s)",
                    skill_name, legacy_triggers, skill_dir == (skill_pool_dir / skill_name),
                )

        # Scene skills beyond the core cap join the on-demand pool.
        for skill_name in scene_overflow:
            if skill_name in self._on_demand_skills:
                continue
            skill_dir = working_skills_dir / skill_name
            if not skill_dir.exists():
                pool_dir = skill_pool_dir / skill_name
                skill_dir = pool_dir if pool_dir.exists() else None
            if skill_dir is None:
                continue
            legacy_triggers = self._get_skill_triggers(
                skill_dir, getattr(self, "_workspace_dir", None),
            ) or []
            self._on_demand_skills[skill_name] = (skill_dir, legacy_triggers)
            self._register_skill_summary(toolkit, skill_dir)

        # ── Build SkillSelector index for fast keyword matching ──
        try:
            from .utils.skill_selector import SkillSelector
            self._skill_selector = SkillSelector(
                {
                    "enable_llm_fallback": False,  # LLM handled by _load_on_demand_skills
                    "max_selected_skills": 15,
                    "min_keyword_length": 2,
                },
                scene_skills=scene_names,
            )
            self._skill_selector.build_index(skill_meta_list)
            # Keep metadata handy for the scene-priority prompt segment.
            self._skill_meta = {
                m["name"]: m for m in skill_meta_list
            }
            logger.info(
                "SkillSelector index built: %d keywords, %d always-load, %d scene-priority",
                len(self._skill_selector.keyword_index),
                len(self._skill_selector.always_load_skills),
                len(scene_names),
            )
        except Exception as e:
            logger.warning("Failed to build SkillSelector index: %s", e)
            self._skill_selector = None
            self._skill_meta = {}

        logger.info(
            "Skills loaded: %d core (always_load), %d on-demand (deferred), "
            "%d scene-priority core, %d scene ghost",
            len(self._core_skills), len(self._on_demand_skills),
            len(self._scene_core_skills), len(self._scene_ghost_skills),
        )

    @staticmethod
    def _get_skill_summary(skill_dir: Path, max_len: int = SKILL_INDEX_HINT_CHARS) -> str:
        """Extract short summary from SKILL.md for prompt preview."""
        try:
            md_file = skill_dir / "SKILL.md"
            if not md_file.exists():
                return ""
            content = md_file.read_text(encoding="utf-8")
            if content.startswith("---"):
                parts = content.split("---", 2)
                if len(parts) >= 3:
                    import yaml
                    meta = yaml.safe_load(parts[1]) or {}
                    desc = str(meta.get("description", ""))
                    if len(desc) > max_len:
                        # Cut at sentence boundary if possible
                        cut = desc[:max_len]
                        for sep in ("。", ".", "！", "!", "；", ";", "，", ","):
                            idx = cut.rfind(sep)
                            if idx > max_len // 2:
                                cut = cut[:idx + 1]
                                break
                        else:
                            cut = cut.rstrip() + "…"
                        return cut
                    return desc
        except Exception:
            pass
        return ""

    def _build_skill_index(self) -> str:
        """Skill index for the system prompt (S1: manager-only by default).

        With ``running.skill_index_compact`` (default True) the index is the
        bare skill-name list plus the instruction to fetch usage through the
        ``skill_manager`` tool — ~900 chars for 36 skills instead of ~7.6K.
        Turning the flag off restores upstream's per-skill block verbatim.
        """
        compact = getattr(
            self._agent_config.running, "skill_index_compact", True,
        )
        if not compact:
            return self.toolkit.get_agent_skill_prompt() or ""
        skills = getattr(self.toolkit, "skills", {}) or {}
        if not skills:
            return ""
        names = ", ".join(f"`{n}`" for n in sorted(skills))
        lang = str(getattr(self, "_language", "zh") or "zh").lower()
        tpl = _SKILL_INDEX_COMPACT_EN if lang.startswith("en") else _SKILL_INDEX_COMPACT_ZH
        return tpl.format(n=len(skills), names=names)

    @staticmethod
    def _cap_skill_index(toolkit: Any, skill_name: str) -> None:
        """Cut a registered skill's index line to the summary length.

        ``register_agent_skill`` drops the whole frontmatter description into
        the system prompt, and that text is paid on **every** turn of the
        session.  On-demand skills already went in as a summary; core skills
        were the remaining fat (measured on dev: 17 skills = 3,983 chars of
        system prompt).  The index has to say *when* to use the skill — the
        body is read from ``dir`` when the model decides to.
        """
        entry = getattr(toolkit, "skills", {}).get(skill_name)
        if not entry:
            return
        summary = CoApisAgent._get_skill_summary(
            Path(entry.get("dir", "")),
            SKILL_INDEX_HINT_CHARS,
        )
        current = entry.get("description", "") or ""
        if summary and len(summary) < len(current):
            entry["description"] = summary

    def _build_scene_skill_segment(self) -> str:
        """S4: Scene-priority skill segment, placed at the very front.

        Lists the scene's core skills with their descriptions and an explicit
        instruction that the agent MUST prefer them when the request is
        related. Placing it at the front (right after the scene header) is
        what makes the priority binding, not a flat skill list.
        """
        core = getattr(self, "_scene_core_skills", [])
        if not core:
            return ""
        meta = getattr(self, "_skill_meta", {})
        scene_name = self._request_context.get("scene_name", "")
        lines = []
        for name in core:
            m = meta.get(name, {})
            desc = m.get("description", "")
            rank = m.get("scene_priority_rank", 0)
            desc_short = desc.strip().replace("\n", " ")
            if len(desc_short) > 160:
                desc_short = desc_short[:160] + "…"
            lines.append(f"{rank}. `{name}` — {desc_short}")
        body = "\n".join(lines)
        overflow = getattr(self, "_scene_overflow_skills", [])
        overflow_line = ""
        if overflow:
            overflow_line = (
                "\n\n本场景还配置了这些技能（按需触发，关键词命中时自动加载）："
                + ", ".join(f"`{n}`" for n in overflow)
            )
        seg = (
            f"## ⭐ 本场景优先技能（强制优先，共 {len(core)} 项）\n\n"
            "以下技能是场景"
            + (f"「{scene_name}」" if scene_name else "")
            + "专门配置的。当用户请求与其中任何技能相关时，**必须优先使用它们**，"
            "不要绕开它们改用通用方式；若多个都相关，按上面的序号顺序优先。\n\n"
            f"{body}"
            + overflow_line
        )
        # ── v19 P1-3：注入体积必须有字节闸，且体积本身要可观测 ──────────
        # 场景段每轮**逐轮重复**注入；MAX_SCENE_CORE_SKILLS 只数条数不数字节，
        # 描述写长一点整段就膨胀（实测 dev 池 43 技能描述 27200 字）。
        # 闸按整段字节算：超预算就按行丢弃（保序号靠前的技能——它们本来就是
        # 场景排过优先级的），并告警留下体积，便于验收"注入体积 ≤ 预算"。
        raw = len(seg.encode("utf-8"))
        budget = int(self._scene_skill_byte_budget())
        if raw > budget:
            head = (
                f"## ⭐ 本场景优先技能（强制优先，共 {len(core)} 项）\n\n"
                "以下技能是场景"
                + (f"「{scene_name}」" if scene_name else "")
                + "专门配置的。当用户请求与其中任何技能相关时，**必须优先使用它们**，"
                "不要绕开它们改用通用方式；若多个都相关，按上面的序号顺序优先。\n\n"
            )
            kept: list[str] = []
            used = len(head.encode("utf-8")) + len(overflow_line.encode("utf-8"))
            for ln in lines:
                cost = len(ln.encode("utf-8")) + 1
                if used + cost > budget:
                    break
                kept.append(ln)
                used += cost
            dropped = len(lines) - len(kept)
            seg = (
                head + "\n".join(kept) + overflow_line
                + f"\n\n（因注入体积预算 {budget}B 上限，省略 {dropped} 项技能描述）"
            )
            logger.warning(
                "[SkillInject] 场景核心段 %dB > 预算 %dB，丢弃 %d/%d 项（体积闸）",
                raw, budget, dropped, len(lines),
            )
            raw = len(seg.encode("utf-8"))
        # 体积进台账可见口径（技能触发事件带 injected_bytes）
        self._scene_core_bytes = raw
        return seg

    def _scene_skill_byte_budget(self) -> int:
        """场景核心技能段的注入体积预算（字节）。

        v19 P1-3：这条预算是"逐轮重复注入"的天花板。默认 4KB —— 实测一轮
        提示词约 15~20KB，场景段超过 4KB 时它自己就挤掉了对话上下文。
        """
        return 4096

    @staticmethod
    def _register_skill_summary(toolkit, skill_dir: Path) -> None:
        """Register an on-demand skill with summary-only description.

        Inserts a lightweight entry into toolkit.skills so the LLM sees
        the skill in its prompt without loading the full SKILL.md body.
        """
        try:
            md_file = skill_dir / "SKILL.md"
            if not md_file.exists():
                return
            import yaml as _yaml
            content = md_file.read_text(encoding="utf-8")
            if not content.startswith("---"):
                return
            parts = content.split("---", 2)
            if len(parts) < 3:
                return
            meta = _yaml.safe_load(parts[1]) or {}
            name = meta.get("name", skill_dir.name)
            if name in toolkit.skills:
                return
            summary = CoApisAgent._get_skill_summary(skill_dir)
            if not summary:
                return
            toolkit.skills[name] = {
                "name": name,
                "description": summary,
                "dir": str(skill_dir),
            }
            logger.debug("Registered summary for on-demand skill: %s", name)
        except Exception as e:
            logger.debug("Failed to register skill summary for '%s': %s", skill_dir.name, e)

    @staticmethod
    def _get_skill_priority(skill_dir: Path) -> str:
        """Read priority field from SKILL.md frontmatter."""
        try:
            md_file = skill_dir / "SKILL.md"
            if not md_file.exists():
                return "core"
            content = md_file.read_text(encoding="utf-8")
            if content.startswith("---"):
                parts = content.split("---", 2)
                if len(parts) >= 3:
                    import yaml
                    meta = yaml.safe_load(parts[1]) or {}
                    coapis = meta.get("metadata", {}).get("coapis", {})
                    return coapis.get("priority", "core")
        except Exception:
            pass
        return "core"

    @staticmethod
    def _get_skill_always_load(skill_dir: Path) -> bool:
        """Read always_load field from SKILL.md frontmatter."""
        try:
            md_file = skill_dir / "SKILL.md"
            if not md_file.exists():
                return False
            content = md_file.read_text(encoding="utf-8")
            if content.startswith("---"):
                parts = content.split("---", 2)
                if len(parts) >= 3:
                    import yaml
                    meta = yaml.safe_load(parts[1]) or {}
                    return bool(meta.get("always_load", False))
        except Exception:
            pass
        return False

    @staticmethod
    def _get_skill_trigger_keywords(skill_dir: Path) -> list[str]:
        """Read top-level trigger_keywords from SKILL.md frontmatter.

        Unlike _get_skill_triggers() which mixes keywords + patterns + hints,
        this only reads the clean trigger_keywords list used by SkillSelector.
        """
        try:
            md_file = skill_dir / "SKILL.md"
            if not md_file.exists():
                return []
            content = md_file.read_text(encoding="utf-8")
            if content.startswith("---"):
                parts = content.split("---", 2)
                if len(parts) >= 3:
                    import yaml
                    meta = yaml.safe_load(parts[1]) or {}
                    kw = meta.get("trigger_keywords", [])
                    if isinstance(kw, list):
                        return [str(k) for k in kw if k]
        except Exception:
            pass
        return []

    @staticmethod
    def _get_skill_intent_hints(skill_dir: Path) -> list[str]:
        """Extract intent_hints from SKILL.md frontmatter triggers block."""
        try:
            md_file = skill_dir / "SKILL.md"
            if not md_file.exists():
                return []
            content = md_file.read_text(encoding="utf-8")
            if not content.startswith("---"):
                return []
            parts = content.split("---", 2)
            if len(parts) < 3:
                return []
            import yaml
            meta = yaml.safe_load(parts[1]) or {}
            triggers_block = meta.get("triggers", {})
            if isinstance(triggers_block, dict):
                hints = triggers_block.get("intent_hints", [])
                return [str(h) for h in hints if h]
        except Exception:
            pass
        return []

    @staticmethod
    def _get_skill_triggers(skill_dir: Path, workspace_dir: Path | None = None) -> list[str]:
        """Extract trigger keywords from SKILL.md frontmatter + user overrides.

        Priority:
        1. Top-level `triggers` field in frontmatter (keywords + patterns)
        2. metadata.coapis.triggers (legacy explicit list)
        3. Keywords extracted from description field
        4. User-level overrides from workspaces/{user}/skill_triggers/{skill_name}.json
           - added_keywords: additional triggers
           - removed_keywords: suppressed triggers
           - refined_keywords: replace all triggers entirely
        """
        try:
            md_file = skill_dir / "SKILL.md"
            if not md_file.exists():
                return []
            content = md_file.read_text(encoding="utf-8")
            if not content.startswith("---"):
                return []
            parts = content.split("---", 2)
            if len(parts) < 3:
                return []
            import yaml
            meta = yaml.safe_load(parts[1]) or {}
            coapis = meta.get("metadata", {}).get("coapis", {})

            # 1. Top-level triggers field (new format with keywords/patterns/intent_hints)
            triggers_block = meta.get("triggers", {})
            if isinstance(triggers_block, dict):
                keywords = triggers_block.get("keywords", [])
                patterns = triggers_block.get("patterns", [])
                intent_hints = triggers_block.get("intent_hints", [])
                base_triggers = []
                if keywords:
                    base_triggers.extend([str(t).lower() for t in keywords if t])
                # NOTE: `patterns` are REGEXES. Flattening them into literal
                # fragments (re.findall on the pattern) produced universal
                # triggers like 帮我/创建/转换/处理 — e.g. pattern "帮我.*pdf"
                # yielded the keyword "帮我", so any message starting with 帮我
                # fired pdf/pptx/xlsx/docx. Patterns are not substring
                # keywords; they are excluded from the keyword trigger set.
                if intent_hints:
                    # intent_hints 也作为触发词（用于 LLM 分类辅助）
                    base_triggers.extend([str(h).lower() for h in intent_hints if h])
                if base_triggers:
                    # 2. Fallback: metadata.coapis.triggers
                    pass
                else:
                    explicit = coapis.get("triggers", [])
                    if explicit:
                        base_triggers = [t.lower() for t in explicit]
                    else:
                        # 3. Extract from description
                        desc = str(meta.get("description", ""))
                        base_triggers = CoApisAgent._extract_keywords_from_description(desc)
            else:
                # triggers 不是 dict，尝试旧格式
                explicit = coapis.get("triggers", [])
                if explicit:
                    base_triggers = [t.lower() for t in explicit]
                else:
                    # 3. Extract from description
                    desc = str(meta.get("description", ""))
                    base_triggers = CoApisAgent._extract_keywords_from_description(desc)

            # 3. User-level overrides (if workspace_dir provided)
            if workspace_dir:
                skill_name = skill_dir.name
                override_path = (
                    workspace_dir / "skill_triggers" / f"{skill_name}.json"
                )
                # Security: validate override_path is within expected directory
                expected_dir = (workspace_dir / "skill_triggers").resolve()
                if override_path.resolve().parent != expected_dir:
                    return base_triggers  # Path traversal attempt
                if override_path.exists():
                    try:
                        import json as _json
                        overrides = _json.loads(override_path.read_text(encoding="utf-8"))
                        # Security: limit override size to prevent abuse
                        if isinstance(overrides, dict) and len(str(overrides)) > 4096:
                            return base_triggers
                        # Security: block overly generic single-char triggers
                        _GENERIC_WORDS = {
                            "a", "i", "do", "go", "it", "is", "be", "ok",
                            "run", "get", "set", "put", "use", "try", "fix",
                            "help", "make", "edit", "show", "list", "open",
                        }
                        refined = overrides.get("refined_keywords", [])
                        if refined:
                            refined = [t.lower() for t in refined
                                       if isinstance(t, str) and len(t) >= 2
                                       and t.lower() not in _GENERIC_WORDS]
                            if refined:
                                return refined
                        added = [t.lower() for t in overrides.get("added_keywords", [])
                                 if isinstance(t, str) and len(t) >= 2
                                 and t.lower() not in _GENERIC_WORDS]
                        removed = {t.lower() for t in overrides.get("removed_keywords", [])
                                   if isinstance(t, str)}
                        base_triggers = [t for t in base_triggers if t not in removed]
                        base_triggers.extend(k for k in added if k not in base_triggers)
                    except Exception:
                        pass  # Ignore corrupt override files

            # 4. 触发词效能过滤：低权重触发词自动降级
            try:
                from .utils.trigger_effectiveness import get_trigger_effectiveness
                eff_tracker = get_trigger_effectiveness()
                _skill_name = skill_dir.name
                base_triggers = eff_tracker.get_effective_triggers(
                    _skill_name, base_triggers, min_weight=0.2,
                )
            except Exception:
                pass

            return base_triggers
        except Exception:
            return []

    @staticmethod
    def _extract_keywords_from_description(description: str) -> list[str]:
        """Extract high-precision trigger keywords from a description.

        Only two signals are admitted:
        1. Quoted phrases — author-declared explicit trigger terms
           (e.g. ``.docx``, ``Word 文档``).
        2. Dotted file suffixes — e.g. ``.pdf``, ``.xlsx``.

        The previous token-splitting strategy (split on punctuation, drop
        stop words, keep 2-20 char tokens) flooded the trigger set with
        generic verbs (创建/生成/转换/处理/表格/文档), which combined with
        flattened regex patterns made almost any message fire pdf/pptx/xlsx.
        """
        import re

        if not description:
            return []

        seen: set[str] = set()
        keywords: list[str] = []

        for q in re.findall(r'[""\'`]([^""\'`]{2,})[""\'`]', description):
            q = q.strip().lower()
            if q and q not in seen:
                seen.add(q)
                keywords.append(q)

        for m in re.finditer(r"\.([A-Za-z][A-Za-z0-9]{1,7})", description):
            low = m.group(1).lower()
            if low not in seen:
                seen.add(low)
                keywords.append(low)

        return keywords

    def _scan_and_register_skill(
        self,
        skill_name: str,
        skill_dir: Path,
        trigger_method: str,
        matched_keywords: list[str],
        user_message: str,
        tracker: Any,
        ctx: dict[str, Any],
    ) -> bool:
        """Security-scan a skill, then register it if safe.

        Returns True if the skill was registered successfully, False otherwise.
        """
        # ── Security scan gate ──
        try:
            scan_result = scan_skill_directory(
                str(skill_dir),
                skill_name=skill_name,
            )
            if scan_result is not None and not scan_result.is_safe:
                logger.warning(
                    "Security scan blocked on-demand skill '%s': "
                    "%d finding(s), max severity=%s",
                    skill_name,
                    len(scan_result.findings),
                    scan_result.max_severity.value,
                )
                return False
        except SkillScanError as exc:
            logger.error(
                "Security scan rejected on-demand skill '%s': %s",
                skill_name,
                exc,
            )
            return False
        except Exception as exc:
            logger.warning(
                "Security scan of skill '%s' failed (proceeding with caution): %s",
                skill_name,
                exc,
            )

        # ── Register the skill ──
        # The deferred skill was registered as a summary-only entry in
        # toolkit.skills at startup. agentscope's register_agent_skill()
        # raises "already registered" on a name collision, so the summary
        # entry must be evicted before the full registration replaces it.
        toolkit_skills = getattr(self._toolkit, "skills", None)
        if isinstance(toolkit_skills, dict):
            for key in (skill_name, Path(skill_dir).name):
                toolkit_skills.pop(key, None)
        self._toolkit.register_agent_skill(str(skill_dir))
        CoApisAgent._cap_skill_index(self._toolkit, skill_name)
        trigger_id = tracker.record_trigger_event(
            skill_name=skill_name,
            trigger_method=trigger_method,
            matched_keywords=matched_keywords,
            user_message=user_message,
            # 归因链（2026-11-26）：旧实现不传这三个字段，导致台账里
            # 全部结局 session_id 为空——能算出「技能被用了」，但永远
            # 追不回「在哪次会话、哪个用户」。
            session_id=str(ctx.get("session_id", "") or ""),
            workspace_id=str(ctx.get("workspace_id", "") or ""),
            channel=str(ctx.get("channel", "") or ""),
            user=ctx.get("username", "unknown"),
            agent=ctx.get("agent_id", "default"),
        )
        try:
            # v19 P2-2：台账必须说清"凭什么装的"。原先只有技能名+命中词，
            # 关键词 Tier1 / Tier3 语义 / 判官 LLM / 用户点名四种命中在账上
            # 长得一模一样，命中率统计无法复核。strategy 单列，点名单列。
            # 点名（user_picked）由调用处自己记账并带 origin，这里跳过，
            # 免得一次点名在台账里留下两条。
            if trigger_method != "user_picked":
                record_skill_trigger(
                    skill_name=skill_name,
                    matched_keywords=matched_keywords,
                    user=ctx.get("username", "unknown"),
                    agent=ctx.get("agent_id", "default"),
                    strategy=str(trigger_method or ""),
                    # v19 P1-3：注入体积要能在台账查到（场景核心段字节数）
                    injected_bytes=int(getattr(self, "_scene_core_bytes", 0) or 0),
                )
        except Exception:
            pass
        logger.info(
            "Loaded on-demand skill: %s (method=%s, trigger_id=%s)",
            skill_name, trigger_method, trigger_id,
        )
        return True

    async def _load_on_demand_skills(self, user_message: str) -> None:
        """Load on-demand skills matching user intent.

        Two-phase keyword-first strategy:
        Phase 1: Keyword matching via IntentClassifier (instant, zero cost)
        Phase 2: LLM classification only if Phase 1 found nothing — 第0批 F3:
                 异步原生 await（不再用线程池/嵌套事件循环），带超时硬限，
                 超时/异常均保留关键词结果并留痕。

        All skills pass through security scanning before registration.
        Unsafe skills are blocked per the configured scan mode.

        Args:
            user_message: The user's input message for intent detection
        """
        if not hasattr(self, "_on_demand_skills") or not self._on_demand_skills:
            return

        # Register on-demand skills in keyword classifier for fast matching
        from .utils.intent_classifier import register_on_demand_skills
        _intent_summaries = {}
        for skill_name, (skill_dir, _keywords) in self._on_demand_skills.items():
            summary = ""
            try:
                summary = self._get_skill_summary(skill_dir)
            except Exception:
                pass
            _intent_summaries[skill_name] = summary
            register_on_demand_skills({
                skill_name: {
                    "trigger_keywords": list(self._on_demand_skills[skill_name][1] or []),
                    "description": summary,
                }
            })

        ctx = getattr(self, "_request_context", None) or {}
        tracker = get_trigger_tracker()
        loaded = []

        # ── v19 P1-5：用户点名技能 = 直装，跳过关键词与判官 ──────────────
        # 「这条就用这几个技能」是口语化控制，判断层不该再猜一遍。
        # 台账 strategy/origin = user_picked 单列：人工点名**不计入判断命中**，
        # 否则"真判率"里掺着人点名的命中，判官战绩无法复核。
        # 点名的技能不在池中 → 告警 + 留痕，绝不静默忽略（静默忽略是最难查的坑）。
        picked = [
            str(s).strip() for s in (getattr(self, "_picked_skills", None) or [])
            if str(s).strip()
        ][:3]
        for name in picked:
            entry = self._on_demand_skills.get(name)
            if not entry:
                record_skill_trigger(
                    skill_name=name, matched_keywords=["__not_found__"],
                    user=ctx.get("username", "unknown"), agent=self._agent_id,
                    strategy="user_picked", origin="user_picked",
                    candidates=len(self._on_demand_skills),
                )
                logger.warning(
                    "[Skill] 用户点名技能「%s」不在技能池（池 %d 个），本轮忽略",
                    name, len(self._on_demand_skills),
                )
                continue
            s_dir, s_kw = entry
            try:
                if self._scan_and_register_skill(
                    skill_name=name,
                    skill_dir=s_dir,
                    trigger_method="user_picked",
                    matched_keywords=["user_picked"],
                    user_message=user_message,
                    tracker=tracker,
                    ctx=ctx,
                ):
                    loaded.append(name)
                    # 点名命中必须**在点名处**记账：这条台账是唯一能证明
                    # "命中来自用户点名而非判断"的证据，不能依赖通用装载函数
                    # 的内部记录（它记的是"装了什么"，不是"谁决定的"）。
                    record_skill_trigger(
                        skill_name=name, matched_keywords=["user_picked"],
                        user=ctx.get("username", "unknown"),
                        agent=ctx.get("agent_id", self._agent_id),
                        strategy="user_picked", origin="user_picked",
                        candidates=len(self._on_demand_skills),
                        injected_bytes=int(getattr(self, "_scene_core_bytes", 0) or 0),
                    )
            except Exception as exc:  # noqa: BLE001 - 点名失败不许吊死主链
                logger.warning("[Skill] 点名技能 %s 装载失败：%s", name, exc)
        if loaded:
            self._core_skills = list(dict.fromkeys(list(self._core_skills) + loaded))
            logger.warning(
                "[Skill] 本轮用户点名直装 %s（跳过关键词/决策模型，origin=user_picked）",
                loaded,
            )
        if picked:
            # 点过的技能退出候选池：同一条消息里同一个技能装两次是浪费，
            # 更会让"命中来源"出现两条（一条 user_picked 一条 keyword），
            # 判断命中率被虚增。退出后 Phase1/判官只看剩下的池子。
            for name in picked:
                self._on_demand_skills.pop(name, None)

        # ── Phase 1: Keyword matching (fast, zero LLM cost) ──
        from .utils.intent_classifier import classify_intent_keywords
        keyword_summaries = {}
        for name, (_, _kw) in self._on_demand_skills.items():
            try:
                keyword_summaries[name] = self._get_skill_summary(
                    self._on_demand_skills[name][0],
                )
            except Exception:
                keyword_summaries[name] = ""

        keyword_matched = classify_intent_keywords(
            user_message, keyword_summaries,
        )
        logger.info(
            "[TriggerDebug] Keyword classification result: matched=%s",
            keyword_matched if keyword_matched else "[]",
        )

        for skill_name in keyword_matched:
            if skill_name not in self._on_demand_skills:
                logger.debug(
                    "[TriggerDebug] Keyword matched '%s' but not in on-demand pool, skip",
                    skill_name,
                )
                continue
            skill_dir, keywords = self._on_demand_skills[skill_name]
            try:
                if self._scan_and_register_skill(
                    skill_name=skill_name,
                    skill_dir=skill_dir,
                    trigger_method="keyword",
                    matched_keywords=keywords or ["keyword_match"],
                    user_message=user_message,
                    tracker=tracker,
                    ctx=ctx,
                ):
                    loaded.append(skill_name)
                    del self._on_demand_skills[skill_name]
                    logger.info(
                        "[TriggerDebug] ✓ Loaded skill '%s' via keyword match",
                        skill_name,
                    )
            except Exception as e:
                logger.error("Failed to load on-demand skill '%s': %s", skill_name, e)

        # ── Phase 2: LLM classification (best-effort, for edge cases) ──
        # D3: LLM 兜底仅在关键词全空时触发，且候选集限定为场景声明的技能
        # （场景配置是天然先验，比全池 21 个候选更准、更省 token）。
        # v19 P1-1 复用短路：关键词层已经命中就**取消**技能判官预判——一次
        # 判断只留它必须付的那一次往返；判档判出 simple 的短请求同样不必
        # 让判官挑技能（Tier1 关键词 + Tier3 语义命中都还在）。
        if loaded:
            self._cancel_prefetch("skill_trigger", f"关键词已命中 {loaded}")
        if not loaded:
            _prefetch_task = (getattr(self, "_prefetch_tasks", None) or {}).get(
                "skill_trigger",
            )
            if (
                self._prefetch_plan_level == "simple"
                and _prefetch_task is not None
                and _prefetch_task.done()
            ):
                # 判档说这轮是简单请求，且预判已有结论 → 不采用技能判官结果
                self._cancel_prefetch(
                    "skill_trigger", "判档 simple，短请求不启技能决策模型",
                )
                self._skill_trigger_reason = (
                    "skipped_simple: 判档判出 simple，本轮只用规则层技能"
                )
                llm_matched_names = []
            else:
                _scene_candidates = list(
                    getattr(self._skill_selector, "scene_skills", []) or []
                )
                if not _scene_candidates:
                    # 无场景声明时退回全池，保持原有行为
                    _scene_candidates = None
                llm_matched_names = await self._await_prefetch(
                    "skill_trigger",
                    lambda: self._llm_classify_skills(
                        user_message, restrict_names=_scene_candidates,
                    ),
                )
            logger.info(
                "[TriggerDebug] LLM classification result: matched=%s reason=%s",
                llm_matched_names if llm_matched_names else "[]",
                getattr(self, "_skill_trigger_reason", "") or "not_run",
            )

            for skill_name in llm_matched_names:
                if skill_name not in self._on_demand_skills:
                    logger.debug(
                        "[TriggerDebug] LLM matched '%s' but not in on-demand pool, skip",
                        skill_name,
                    )
                    continue
                skill_dir, keywords = self._on_demand_skills[skill_name]
                try:
                    if self._scan_and_register_skill(
                        skill_name=skill_name,
                        skill_dir=skill_dir,
                        trigger_method="llm",
                        matched_keywords=["llm_classify"],
                        user_message=user_message,
                        tracker=tracker,
                        ctx=ctx,
                    ):
                        loaded.append(skill_name)
                        del self._on_demand_skills[skill_name]
                        logger.info(
                            "[TriggerDebug] ✓ Loaded skill '%s' via LLM classification",
                            skill_name,
                        )
                except Exception as e:
                    logger.error("Failed to load on-demand skill '%s': %s", skill_name, e)

        # ── Phase 2: Keyword matching via SkillSelector index (fast) ──
        # Use the inverted index built in _register_skills() for O(1) keyword lookup
        # instead of iterating all on-demand skills
        skill_selector = getattr(self, "_skill_selector", None)
        if skill_selector:
            # Use SkillSelector's fast keyword index
            selector_matched = skill_selector._keyword_match(user_message)
            for skill_name in selector_matched:
                if skill_name in loaded or skill_name not in self._on_demand_skills:
                    continue
                skill_dir, keywords = self._on_demand_skills[skill_name]
                # Find which keywords matched for logging
                msg_lower = user_message.lower()
                matched = [kw for kw in keywords if keyword_matches(kw, msg_lower)]
                try:
                    if self._scan_and_register_skill(
                        skill_name=skill_name,
                        skill_dir=skill_dir,
                        trigger_method="keyword",
                        matched_keywords=matched,
                        user_message=user_message,
                        tracker=tracker,
                        ctx=ctx,
                    ):
                        loaded.append(skill_name)
                        del self._on_demand_skills[skill_name]
                        logger.info(
                            "[TriggerDebug] ✓ Loaded skill '%s' via SkillSelector keyword match: %s",
                            skill_name, matched,
                        )
                except Exception as e:
                    logger.error("Failed to load on-demand skill '%s': %s", skill_name, e)
        else:
            # Fallback: original linear scan if SkillSelector not available
            msg_lower = user_message.lower()
            keyword_log = {}
            for skill_name, (skill_dir, keywords) in list(self._on_demand_skills.items()):
                if skill_name in loaded:
                    continue
                if not keywords:
                    keyword_log[skill_name] = {"triggers": [], "matched": [], "result": "no_triggers"}
                    continue
                matched = [kw for kw in keywords if keyword_matches(kw, msg_lower)]
                keyword_log[skill_name] = {
                    "triggers": keywords[:10],
                    "matched": matched,
                    "result": "matched" if matched else "no_match",
                }
                if matched:
                    try:
                        if self._scan_and_register_skill(
                            skill_name=skill_name,
                            skill_dir=skill_dir,
                            trigger_method="keyword",
                            matched_keywords=matched,
                            user_message=user_message,
                            tracker=tracker,
                            ctx=ctx,
                        ):
                            loaded.append(skill_name)
                            del self._on_demand_skills[skill_name]
                            logger.info(
                                "[TriggerDebug] ✓ Loaded skill '%s' via keyword match: %s",
                                skill_name, matched,
                            )
                    except Exception as e:
                        logger.error("Failed to load on-demand skill '%s': %s", skill_name, e)

            # 输出未匹配技能的详情
            not_loaded = {k: v for k, v in keyword_log.items() if v["result"] != "matched" and k not in loaded}
            if not_loaded:
                logger.info(
                    "[TriggerDebug] Not loaded skills detail: %s",
                    {k: v["result"] for k, v in not_loaded.items()},
                )

        if loaded:
            logger.info("[TriggerDebug] Final loaded %d on-demand skills: %s", len(loaded), loaded)
        else:
            logger.info("[TriggerDebug] No on-demand skills loaded for this message")

    # v19 P0-1（已删）：原先这里有 ``_skill_llm_timeout_s`` —— 从 agent 的
    # ``running_config.llm_timeout_ms``（那是**会话模型**的超时）另取一把尺子
    # 给技能兜底判用。全仓零调用者，纯属私设尺子：同一轮判断在网关里吃
    # 软阈值/硬熔断/轮内预算，在调用方又吃一把没人维护的 3 秒默认值。
    # 尺子只有一把：``coapis.decision.config``（软阈值按岗位
    # ``soft_ms_for``，硬超时按 ``effective_timeout_ms``）。

    def _skill_judge_model_name(self) -> str:
        """本次兜底判会用到哪个模型（台账用；未配置决策模型返回空串）。

        D-A（2026-11-05 拍板）：口径与决策模型实际用的模型一致——只认决策模型槽位，
        不报会话激活模型。空串 = 这一轮决策模型不上岗，台账里看得清清楚楚。
        """
        try:
            from ..decision import get_judge_provider_config

            scope = self._decision_scope()
            cfg = get_judge_provider_config(
                self._decision_hub(),
                user_id=scope.get("user_id", ""),
                agent_id=scope.get("agent_id", ""),
            )
            return str((cfg or {}).get("model") or "")
        except Exception:  # pragma: no cover
            return ""

    def _decision_hub(self):
        """判断中枢配置：**进程内读一次**（v14 §4.1）。

        优先级 = 智能体 ``decision_hub`` 段 > ``COAPIS_DECISION_*`` 环境变量 >
        内置默认值（:func:`merge_hub_config` 复用同一份 from_dict 逻辑并按
        配置内容缓存）。配置在每个回合里都会被读，不能每次重新解析；改了
        环境变量要重启才生效。
        """
        from ..decision.config import merge_hub_config

        return merge_hub_config(getattr(self._agent_config, "decision_hub", None))

    @staticmethod
    def _hub_turn_clock_hook(agent: Any) -> None:
        """轮次计数钩子（pre_reply）：轮次号 +1，坏数据当 1 重起，绝不抛。

        决策模型的单轮 LLM 预算按轮清账、"同一输入不重复判"按轮生效，都依赖
        这个计数。它挂在对话入口上，因此**必须**比计数本身更皮实：
        ``_turn_seq`` 被外部写成非数字（测试注入、子类覆盖、持久化回来是
        字符串）时不能抛 ValueError 把对话打死——直接当作新账重起。

        首参是 ``agent`` 而非 self：钩子按"传进来的那个 agent"计数，
        未绑定调用 ``CoApisAgent._hub_turn_clock_hook(agent)`` 也要能用。
        """
        try:
            current = int(getattr(agent, "_turn_seq", 0))
        except (TypeError, ValueError):
            current = 0
        agent._turn_seq = current + 1

    @staticmethod
    def _hub_scope_hook(
        agent: Any,
        purpose: str = "",
        text: str = "",
        channel: str = "",
    ) -> dict[str, Any]:
        """会话标识钩子（pre_reply）：把台账要用的标识写到 agent 上。

        三条铁律（v14 §4.3）：

        - 上下文缺失一律空串，**绝不**出现 None 或字面量 "auto"；
        - 输入指纹按**本次调用**算——固定输入复用固定指纹，不同输入
          不得相同（否则"同一输入不重复判"会误命中）；
        - 任何异常都吞掉：标识取不到时判断照跑，**绝不打断对话**。
        """
        try:
            scope = CoApisAgent._decision_scope(
                agent,
                purpose=purpose,
                text=text if purpose == "reply" else "",
                channel=channel,
            )
            agent._ledger_scope = scope
            return scope
        except Exception as exc:  # noqa: BLE001
            logger.debug("decision hub: scope hook skipped: %s", exc)
            return {}

    @property
    def _on_demand_skill_summaries(self) -> dict:
        """按需技能：名字 → 一句话摘要。

        决策模型的验收岗/改道岗都要这份清单作为判断依据。技能字典的真名是
        ``_on_demand_skills``（``{name: (skill_dir, keywords)}``），这里统一
        转成摘要字典，避免调用方各自拼属性名拼出 AttributeError。
        """
        out: dict = {}
        skills = getattr(self, "_on_demand_skills", None) or {}
        for name, item in skills.items():
            skill_dir = None
            if isinstance(item, (tuple, list)) and item:
                skill_dir = item[0]
            summary = ""
            if skill_dir:
                try:
                    summary = self._get_skill_summary(skill_dir) or ""
                except Exception:  # 摘要拿不到就留空，判官照样能跑
                    summary = ""
            out[name] = summary
        return out

    def _decision_scope(
        self,
        agent: Any = None,
        *,
        purpose: str = "",
        text: str = "",
        channel: str = "",
    ) -> dict[str, Any]:
        """本次判断的会话标识——**每次调用按调用方传的用例取**。

        ``agent`` 可显式传入（未绑定调用 ``CoApisAgent._decision_scope(agent)``
        供钩子与测试使用），不传就用 self。

        取值优先级：会话上下文变量 > ``_request_context`` > 空串。
        绝不返回 None，绝不用字面量 "auto"——缺就明说缺，台账才分得清
        "没配" 与 "取不到"。
        """
        ag = agent if agent is not None else self
        ctx = getattr(ag, "_request_context", None)
        if not isinstance(ctx, dict):
            ctx = {}
        try:
            # 名字必须与 session_context 的导出逐字对得上：写错一个会被
            # 下面的 except 吞成"身份全空"，台账从此不响不报。
            from ..config.session_context import (
                get_current_agent_id,
                get_current_channel,
                get_current_chat_id,
                get_current_session_id,
                get_current_user_id,
            )

            def pick(key: str, getter) -> str:
                try:
                    return str(getter() or ctx.get(key) or "")
                except Exception:  # noqa: BLE001
                    return str(ctx.get(key) or "")

            scope = {
                "user_id": pick("user_id", get_current_user_id),
                "chat_id": pick("chat_id", get_current_chat_id),
                "session_id": pick("session_id", get_current_session_id),
                "channel": pick("channel", get_current_channel) or str(channel or ""),
                "agent_id": pick("agent_id", get_current_agent_id)
                or str(getattr(self, "_agent_id", "") or ""),
                # 台账留两列：数字 id 与展示名。展示名优先取上下文，
                # 取不到用 agent 档案 id 兜底——绝不写 "auto"。
                "agent_name": pick("agent_name", get_current_agent_id)
                or str(ctx.get("agent_id") or "")
                or str(getattr(ag, "agent_id", "") or "")
                or str(getattr(self, "_agent_id", "") or "")
                or str(
                    getattr(getattr(self, "_agent_config", None), "id", "")
                    or "",
                ),
                # 轮次号：判官的单轮预算与"同输入不重复判"按轮生效
                "turn": int(getattr(ag, "_turn_seq", 0) or 0),
                "purpose": purpose,
            }
            if purpose == "reply" and text is not None:
                scope["input_hash"] = hashlib.sha256(
                    text.encode("utf-8")
                ).hexdigest()[:16]
            return scope
        except Exception as exc:  # noqa: BLE001
            # 升到 warning：身份取不到 = 台账按全空入账，必须看得见。
            logger.warning(
                "decision hub: 台账身份取不到，按全空入账（%s: %s）",
                type(exc).__name__,
                exc,
            )
            return {
                "user_id": "",
                "chat_id": "",
                "session_id": "",
                "channel": "",
                "agent_id": "",
                "agent_name": "",
                "turn": 0,
                "purpose": purpose,
            }


    async def _llm_classify_skills(
        self,
        user_message: str,
        restrict_names: Optional[list[str]] = None,
    ) -> list[str]:
        """LLM 兜底预选（v14 三层漏斗 Layer 2）。

        关键词没命中时，让决策模型从候选技能里挑出最贴合的 1~3 个。

        v14：决策模型调用**全部经判断网关**——模型解析（含 chat 类型硬校验）、
        超时、熔断、缓存、台账、单飞、单轮预算都由网关统一负责，这里只把
        判断结论翻译成技能名。决策模型不可用（无对话模型 / 熔断打开 / 本轮预算
        耗尽 / 中枢关闭）时返回空列表 = 本轮只用关键词层，**绝不**自己抓
        一个模型来判，也绝不重复判断。
        """
        hub = self._decision_hub()
        # 防御性初始化：本方法所有提前返回路径都会写这个属性，但判官"无命中"
        # 分支（下方 `if not self._skill_trigger_reason`）要在写入之前读它。
        # 属性缺失时读取会抛 AttributeError，被上层翻译成"模型执行失败"，
        # 表现为聊天直接失败——这里先给一个空值兜底。
        # 2026-12-14: 无条件重置——旧条件重置（falsy才写空）会让上一轮
        # judge_ok 残留泄漏进本轮 judge_empty（守卫见truthy跳过写入），日志谎报触发原因。
        self._skill_trigger_reason = ""
        if not hub.enabled:
            self._skill_trigger_reason = "disabled: 判断中枢总开关关闭"
            return []
        if not hub.post_enabled("skill_trigger"):
            self._skill_trigger_reason = "disabled: 技能触发岗关闭，只用关键词"
            return []

        candidates: dict[str, str] = {}
        for name, (skill_dir, _kw) in getattr(self, "_on_demand_skills", {}).items():
            if restrict_names is not None and name not in restrict_names:
                continue
            summary = self._get_skill_summary(skill_dir, max_len=500)
            if not summary:
                continue
            hints = self._get_skill_intent_hints(skill_dir)
            candidates[name] = (
                f"{summary} ||| {', '.join(hints)}" if hints else summary
            )
        if not candidates:
            logger.debug("[TriggerDebug] LLM fallback skipped: no candidate summaries")
            self._skill_trigger_reason = "no_summaries: 候选技能无摘要，只用关键词"
            return []

        from .utils.intent_classifier import classify_intent_llm

        matched = await classify_intent_llm(
            user_message,
            candidates,
            self._decision_scope(),
        )
        if not matched:
            if not self._skill_trigger_reason:
                self._skill_trigger_reason = "judge_empty: 决策模型判断不触发"
            logger.info("[TriggerDebug] %s", self._skill_trigger_reason)
            return []
        matched = [n for n in matched if n in candidates]
        self._skill_trigger_reason = f"judge_ok: 命中 {matched}"
        logger.info("[TriggerDebug] LLM fallback matched: %s", matched)
        return matched

    # ── Global auto-assist: detect uncertainty, consult global knowledge ──

    # Uncertainty indicators (Chinese + English)
    _UNCERTAINTY_PATTERNS = [
        "不确定", "不知道", "不清楚", "无法确认", "没有相关信息",
        "抱歉", "遗憾", "未能找到", "无法回答", "没有找到",
        "i'm not sure", "i am not sure", "i don't know", "i cannot",
        "no information", "not sure", "cannot find", "unable to",
        "无法确定", "难以判断", "缺少信息", "信息不足",
    ]

    def _detect_uncertainty(self, response_text: str) -> bool:
        """Check if response indicates uncertainty / inability to answer."""
        if not response_text:
            return False
        text_lower = response_text.lower()
        # If response is very short, likely a genuine answer, skip
        if len(response_text) < 15:
            return False
        matches = sum(1 for p in self._UNCERTAINTY_PATTERNS if p in text_lower)
        # Need at least 2 indicators to be confident it's uncertain
        return matches >= 2

    def _query_global_memory(self, query: str) -> str:
        """Query global agent's MEMORY.md for relevant knowledge."""
        try:
            from ..constant import AGENTS_DIR
            global_mem = AGENTS_DIR / "default" / "MEMORY.md"
            if not global_mem.exists():
                return ""

            content = global_mem.read_text(encoding="utf-8").strip()
            if not content or len(content) < 20:
                return ""

            # Simple keyword-based relevance check
            import re as _re
            query_words = set(_re.findall(r'[\u4e00-\u9fff]{2,}|[a-zA-Z]{3,}', query.lower()))
            mem_words = set(_re.findall(r'[\u4e00-\u9fff]{2,}|[a-zA-Z]{3,}', content.lower()))
            if not query_words:
                return ""

            overlap = len(query_words & mem_words)
            if overlap < 2:
                return ""

            # Return relevant sections (split by ## headings)
            sections = content.split("\n## ")
            relevant = []
            for section in sections:
                if not section.strip():
                    continue
                section_lower = section.lower()
                if any(w in section_lower for w in query_words):
                    relevant.append(section.strip())

            if relevant:
                result = "\n\n".join(relevant[:3])  # Max 3 sections
                logger.info(
                    "[GlobalAssist] Found %d relevant sections (%d chars) for query: %s",
                    len(relevant), len(result), query[:50],
                )
                return result[:3000]  # Cap at 3000 chars
            return ""

        except Exception as e:
            logger.debug("[GlobalAssist] Failed to query global memory: %s", e)
            return ""

    async def _async_reme_search(self, query: str) -> list[str]:
        """Async memory search (file-based + LLM rerank).

        Called from reply() (async context) to pre-fetch relevant
        long-term memories before building the system prompt.

        Args:
            query: User query text for semantic search

        Returns:
            List of relevant text snippets (max 5)
        """
        if not self.memory_manager or not hasattr(self.memory_manager, 'memory_search'):
            return []

        try:
            from .memory.reme_parser import parse_reme_response

            result = await asyncio.wait_for(
                self.memory_manager.memory_search(
                    query=query,
                    max_results=5,
                    min_score=0.1,
                ),
                timeout=_memory_retrieval_timeout_seconds(),
            )
            snippets = parse_reme_response(result)
            if snippets:
                logger.info(
                    "[MemorySearch] Retrieved %d memories for: %s",
                    len(snippets), query[:50],
                )
            return snippets[:5]
        except asyncio.TimeoutError:
            logger.warning(
                "[MemorySearch] 记忆检索超时 %.1fs，本轮跳过记忆注入"
                "（记忆是增益，不能拖慢首字）",
                _memory_retrieval_timeout_seconds(),
            )
            return []
        except Exception as e:
            logger.debug("[MemorySearch] Search failed: %s", e)
            return []

    def _build_short_term_digest(self, *, max_msgs: int = 6,
                                 max_chars: int = 400) -> str:
        """把本会话近期用户输入压成一行，作为短期层喂给「当前情境」。

        一个会话不等于一个话题：话题一漂移，按旧话题检索来的长期记忆
        就变成噪音。这里给注入器一个明确的"眼下在聊什么"锚点，
        不额外调模型，纯本地拼接，失败一律返回空串。
        """
        try:
            content = getattr(self.memory, "content", None) or []
            texts: list[str] = []
            for item in reversed(list(content)):
                msg = item[0] if isinstance(item, (tuple, list)) else item
                if getattr(msg, "role", "") != "user":
                    continue
                getter = getattr(msg, "get_text_content", None)
                raw = getter() if callable(getter) else getattr(msg, 
                    "content", "")
                text = str(raw or "").strip()
                if not text:
                    continue
                texts.append(" ".join(text.split()))
                if len(texts) >= max_msgs:
                    break
            if not texts:
                return ""
            texts.reverse()
            return " → ".join(t[:80] for t in texts)[-max_chars:]
        except Exception:
            return ""

    def _build_sys_prompt(self) -> str:
        """Build system prompt from working dir files and env context.

        Returns:
            Complete system prompt string
        """
        # Get agent_id from request_context
        agent_id = (
            self._request_context.get("agent_id")
            if self._request_context
            else None
        )

        # Check if heartbeat is enabled in agent config
        heartbeat_enabled = False
        if (
            hasattr(self._agent_config, "heartbeat")
            and self._agent_config.heartbeat is not None
        ):
            heartbeat_enabled = self._agent_config.heartbeat.enabled

        # Build base system prompt from structural files
        # (AGENTS.md, SOUL.md, PROFILE.md, HEARTBEAT.md)
        # MEMORY.md is handled separately by MemoryInjector below
        structural_files = [
            f for f in (
                self._agent_config.system_prompt_files
                or ["AGENTS.md", "SOUL.md", "PROFILE.md"]
            )
            if f != "MEMORY.md"
        ]

        # Resolve global workspace dirs for inheritance (config-driven)
        global_ws_dirs: list = []
        user_ws_dir = None
        try:
            from .global_agent_utils import get_template_agents
            # Only global baseline agents (global_*) skip inheritance.
            # Scene agents in agents/ are global in scope (shared by all users)
            # but must inherit from global_default baseline.
            is_global_baseline = agent_id.startswith("global_")
            agent_ws = str(self._workspace_dir) if self._workspace_dir else ""
            if not is_global_baseline:
                for tpl_dir in get_template_agents():
                    if str(tpl_dir) not in agent_ws:
                        global_ws_dirs.append(tpl_dir)

                # Resolve user-level workspace dir
                # Sub-agent path: .../workspaces/{username}/agents/{agent_id}/
                # User root:      .../workspaces/{username}/
                if self._workspace_dir:
                    ws_path = Path(self._workspace_dir)
                    ws_str = str(ws_path)
                    if "/workspaces/" in ws_str:
                        if ws_path.parent.name == "agents":
                            # Sub-agent: .../workspaces/{username}/agents/{id}/ → .../workspaces/{username}/
                            user_ws_dir = ws_path.parent.parent
                        elif ws_path.name == "agents":
                            # At agents/ dir: .../workspaces/{username}/agents/ → .../workspaces/{username}/
                            user_ws_dir = ws_path.parent
                        else:
                            # At user root or under it: use as-is
                            user_ws_dir = ws_path
        except Exception:
            pass

        # ── Platform base rules (B: 引用不复制) ──
        # Injected at runtime from the platform module, never from the workspace
        # copy, so a rules bump reaches every agent without rebuilding workspaces.
        # Must never break prompt building: on any failure we inject nothing.
        try:
            from .base_rules import build_base_rules_segment

            base_rules_segment = build_base_rules_segment(language=self._language)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Base rules unavailable, skipping: %s", exc)
            base_rules_segment = ""

        sys_prompt = build_system_prompt_from_working_dir(
            working_dir=self._workspace_dir,
            agent_id=agent_id,
            heartbeat_enabled=heartbeat_enabled,
            language=self._language,
            memory_manager=None,  # Don't let PromptBuilder handle memory
            enabled_files=structural_files,
            global_workspace_dirs=global_ws_dirs if global_ws_dirs else None,
            user_workspace_dir=user_ws_dir,
            base_rules=base_rules_segment,
        )

        # ── MemoryInjector: two-level memory injection ──
        # User-level (workspaces/{username}/): base preferences, habits
        # Agent-level (workspace_dir): agent-specific knowledge, skills
        try:
            from ..foundation.memory_injector import MemoryInjector
            from ..foundation.memory_quota import MemoryQuota

            injector = MemoryInjector(MemoryQuota())

            # --- User-level memory (Level 1: base) ---
            user_memory = ""
            user_profile = ""
            # user_ws_dir already resolved above (workspaces/{username}/)
            if user_ws_dir and user_ws_dir != self._workspace_dir:
                user_mem_file = Path(user_ws_dir) / "MEMORY.md"
                if user_mem_file.exists():
                    umem = user_mem_file.read_text(encoding="utf-8").strip()
                    if umem:
                        user_memory = umem

                user_profile_file = Path(user_ws_dir) / "USER.md"
                if user_profile_file.exists():
                    uprof = user_profile_file.read_text(encoding="utf-8").strip()
                    if uprof:
                        user_profile = uprof

            # --- Agent-level memory (Level 2: supplement) ---
            agent_memory = ""
            agent_mem_file = self._workspace_dir / "MEMORY.md"
            if agent_mem_file.exists():
                amem = agent_mem_file.read_text(encoding="utf-8").strip()
                if amem:
                    agent_memory = amem

            # --- Scene-level memory (Level 3: shared scene evolution) ---
            # Scene agents are an independent category: definition lives in
            # AGENTS_DIR/scene-{scene_id}/ (owner=system, user-independent).
            # Its MEMORY.md accumulates experience shared across all users.
            # Non-scene chats (scene_id empty) are completely unaffected.
            scene_memory = ""
            scene_id = (
                self._request_context.get("scene_id", "")
                if self._request_context
                else ""
            )
            if scene_id:
                scene_mem_file = AGENTS_DIR / f"scene-{scene_id}" / "MEMORY.md"
                if scene_mem_file.exists():
                    smem = scene_mem_file.read_text(encoding="utf-8").strip()
                    # All scene MEMORY.md files are created as placeholders
                    # (title + "## 进化记录" marker, no entries). Injecting that
                    # header would add pure noise to every scene chat. Only the
                    # content after the marker carries real shared experience.
                    if "## 进化记录" in smem:
                        smem = smem.split("## 进化记录", 1)[1].strip()
                    if smem:
                        scene_memory = smem

            # Build core memory: user-level, then agent-level, then scene-level
            core_memory = ""
            if user_memory:
                core_memory += f"## 用户记忆\n{user_memory}\n\n"
            if user_profile:
                core_memory += f"## 用户画像\n{user_profile}\n\n"
            if agent_memory:
                core_memory += f"## 智能体记忆\n{agent_memory}\n\n"

            # Scene layer is the FIRST to be dropped when the core quota is
            # exhausted: user-level memory must survive.
            if scene_memory:
                _core_limit = injector.quota.get_injection_limit("core")
                _base_tokens = injector._count_tokens(core_memory)
                _scene_block = f"## 场景共享经验\n{scene_memory}"
                _scene_tokens = injector._count_tokens(_scene_block)
                if _base_tokens + _scene_tokens <= _core_limit:
                    core_memory += _scene_block
                    logger.info(
                        "[MemoryInjector] scene layer injected: scene_id=%s, "
                        "%d tokens (core %d/%d)",
                        scene_id, _scene_tokens,
                        _base_tokens + _scene_tokens, _core_limit,
                    )
                else:
                    logger.info(
                        "[MemoryInjector] scene layer skipped (core quota): "
                        "scene_id=%s, scene=%d tokens, core=%d/%d used",
                        scene_id, _scene_tokens, _base_tokens, _core_limit,
                    )

            core_memory = core_memory.strip()

            # Long-term memory: from pre-fetched semantic search or fallback
            long_term_memories: list[str] = []
            if self.memory_manager is not None:
                # Use pre-fetched semantic memories from reply() async context
                pre_fetched = getattr(self, '_pre_fetched_memories', [])
                if pre_fetched:
                    long_term_memories.extend(pre_fetched)
                    logger.info(
                        "[MemoryInjector] Using %d pre-fetched semantic memories",
                        len(pre_fetched),
                    )
                else:
                    # Fallback: static guidance prompt
                    try:
                        mem_prompt = self.memory_manager.get_memory_prompt(
                            self._language or "zh",
                        )
                        if mem_prompt and len(mem_prompt) > 20:
                            long_term_memories.append(mem_prompt[:2000])
                    except Exception:
                        pass

            # ── 读取已批准的进化经验 ──
            try:
                import json as _json
                from ..evolution.paths import (
                    approved_experiences_file as _appr_file,
                    report_readable as _readable,
                )
                _exp_file = _appr_file()
                if _readable(_exp_file, "approved experiences"):
                    _experiences = []
                    for _line in _exp_file.read_text(encoding="utf-8").splitlines():
                        _line = _line.strip()
                        if not _line:
                            continue
                        try:
                            _exp = _json.loads(_line)
                            _experiences.append(_exp)
                        except _json.JSONDecodeError:
                            continue

                    # 作用域与排序统一交给 evolution.recall：全局/可泛化经验
                    # 跨 agent 可见，其余限本 agent；排序 = 置信度 × 新鲜度
                    # （半衰期默认 180 天，用户拍板 D1）× 重要度。
                    from ..evolution import recall as _recall
                    _exp_stats: dict[str, int] = {}
                    _top_exps = _recall.rank(
                        _experiences, agent_id=agent_id, limit=15,
                        stats=_exp_stats,
                    )
                    if _exp_stats.get("merged_rows"):
                        logger.info(
                            "[Evolution] 经验注入同主题聚合：合并 %d 条（%d 个主题在重复）",
                            _exp_stats["merged_rows"],
                            _exp_stats.get("merged_clusters", 0),
                        )

                    # P5: 按查询意图过滤经验 —— 问什么注入什么。
                    # 尺子在 recall.filter_by_intent，取值必须对齐库里真有的
                    # category（历史上比的是 code_error/operational_failure 等
                    # 不存在的词，实测 1913 条经验 0 命中，过滤等于空转）。
                    _query = getattr(self, "_current_query", "") or ""
                    if _query and _top_exps:
                        _before_p5 = len(_top_exps)
                        _top_exps, _matched_cats = _recall.filter_by_intent(
                            _top_exps, _query,
                        )
                        if _matched_cats and len(_top_exps) != _before_p5:
                            logger.info(
                                "[P5] Filtered experiences: %d → %d by intent %s",
                                _before_p5, len(_top_exps), sorted(_matched_cats),
                            )

                    if _top_exps:
                        import datetime as _evo_dt
                        _now = _evo_dt.datetime.now()
                        _exp_text = (
                            "以下是从过往对话中提炼的经验教训，仅供参考；"
                            "括号里新鲜度越低说明该经验越久远，"
                            "若与当前问题不符不要套用：\n"
                        )
                        for _i, _exp in enumerate(_top_exps, 1):
                            _title = _exp.get("title", "")
                            _content = _exp.get("content", "")
                            _etype = _exp.get("experience_type", "")
                            if _title or _content:
                                _exp_text += (
                                    f"\n{_i}. [{_etype}] {_title}\n"
                                    f"   {_content}\n"
                                    f"   （新鲜度"
                                    f"{_recall.freshness(_exp, now=_now):.2f}"
                                    f"，{_recall.human_age(_exp, now=_now)}）\n"
                                )
                        long_term_memories.append(_exp_text)
                        logger.info(
                            "[Evolution] Injected %d experiences (scanned=%d,"
                            " half_life=%.0fd) into context",
                            len(_top_exps), len(_experiences),
                            _recall.half_life_days(),
                        )

            except Exception as _exp_err:
                logger.warning(
                    "[Evolution] loading approved experiences failed (%s): %s",
                    locals().get("_exp_file", "?"), _exp_err,
                )

            # ── 读取全局基础层经验 ──
            try:
                import json as _json2
                from ..evolution.paths import (
                    foundation_file as _found_fn,
                    report_readable as _readable2,
                )
                _found_file = _found_fn()
                if _readable2(_found_file, "cross-agent foundation"):
                    _found_data = _json2.loads(
                        _found_file.read_text(encoding="utf-8")
                    )
                    if isinstance(_found_data, list) and _found_data:
                        _found_data.sort(key=lambda x: x.get("confidence", 0), reverse=True)
                        _top_found = _found_data[:10]
                        if _top_found:
                            _found_text = "以下是跨智能体共享的核心经验：\n"
                            for _i, _exp in enumerate(_top_found, 1):
                                _title = _exp.get("title", "")
                                _content = _exp.get("content", "")
                                if _title or _content:
                                    _found_text += f"\n{_i}. {_title}\n   {_content}\n"
                            long_term_memories.append(_found_text)
                            logger.info(
                                "[Evolution] Injected %d foundation experiences",
                                len(_top_found),
                            )
            except Exception as _found_err:
                logger.warning(
                    "[Evolution] loading cross-agent foundation failed (%s): %s",
                    locals().get("_found_file", "?"), _found_err,
                )

            # 从 request_context 获取 role（用于记忆配额控制）
            _role = self._request_context.get("role", "")

            injection = injector.build_context(
                core_memory=core_memory,
                long_term_memories=long_term_memories,
                short_term_memory=self._build_short_term_digest(),
                query=getattr(self, "_current_query", "") or "",
                role=_role,
            )

            # Append memory section to system prompt
            memory_section = injection.to_prompt()
            if memory_section:
                sys_prompt = sys_prompt + "\n\n" + memory_section

            logger.info(
                "[MemoryInjector] user_memory=%d chars, user_profile=%d chars, "
                "agent_memory=%d chars, long_term=%d entries",
                len(user_memory), len(user_profile),
                len(agent_memory), len(long_term_memories),
            )

        except Exception as mem_err:
            logger.debug(
                "MemoryInjector failed, falling back to file load: %s",
                mem_err,
            )
            # Fallback: load MEMORY.md directly
            mem_file = self._workspace_dir / "MEMORY.md"
            if mem_file.exists():
                mem_content = mem_file.read_text(encoding="utf-8").strip()
                if mem_content:
                    sys_prompt += f"\n\n# MEMORY.md\n\n{mem_content}"
        # ── End MemoryInjector ──

        logger.debug("System prompt:\n%s...", sys_prompt[:200])

        # Inject multimodal capability awareness
        multimodal_hint = build_multimodal_hint()
        if multimodal_hint:
            sys_prompt = sys_prompt + "\n\n" + multimodal_hint

        if self._env_context is not None:
            sys_prompt = sys_prompt + "\n\n" + self._env_context

        # Inject agent skill prompt — tells LLM which skills are available
        # (S1: compact name list + SkillManager by default, so the index does
        # not pay ~202 chars per skill on every turn of the session)
        try:
            agent_skill_prompt = self._build_skill_index()
            if agent_skill_prompt:
                sys_prompt = sys_prompt + "\n\n" + agent_skill_prompt
        except Exception as e:
            logger.warning("Failed to inject skill prompt: %s", e)

        # ── Scene System Prompt: 场景身份注入（最重要！）──
        # 场景提示词应该在系统提示词的最前面，作为"最重要的智能体要求"
        scene_prompt = self._request_context.get("scene_system_prompt", "") if self._request_context else ""
        scene_name = self._request_context.get("scene_name", "") if self._request_context else ""
        scene_segment = ""
        if scene_prompt:
            scene_header = f"# 🎯 场景身份：{scene_name}\n\n" if scene_name else "# 🎯 场景身份\n\n"
            scene_segment = scene_header + scene_prompt + "\n\n---\n\n"
            logger.info(f"[Scene] Injected scene prompt at the beginning of system prompt (scene: {scene_name})")

        # ── S4: 场景优先技能段（紧跟场景身份，置于提示词最前）──
        skill_segment = self._build_scene_skill_segment()
        if skill_segment:
            scene_segment += skill_segment + "\n\n---\n\n"
            logger.info(
                "[ScenePriority] Injected %d scene-priority skill(s) at prompt front (scene: %s)",
                len(getattr(self, "_scene_core_skills", [])), scene_name,
            )
        if scene_segment:
            sys_prompt = scene_segment + sys_prompt

        # ── Plan 引导：告诉 LLM 有规划工具可用 ──
        if self.plan_notebook is not None:
            sys_prompt = sys_prompt + "\n\n## 任务规划\n\n" + (
                "你拥有 create_plan、view_subtasks、update_subtask_state、"
                "finish_subtask、finish_plan 等规划工具。\n\n"
                "- **简单任务**（问答、单步操作、闲聊）：直接执行，不需要规划\n"
                "- **复杂任务**（多步骤、涉及代码修改、需要分析后执行、需要跨多个文件操作）："
                "先调用 create_plan 拆解为子任务，逐步执行并跟踪进度\n"
                "- 由你自主判断是否需要规划，不必询问用户"
            )

        # ── 运行时依赖自愈：告诉 LLM 缺包时自动安装 ──
        sys_prompt = sys_prompt + "\n\n## 运行时依赖\n\n" + (
            "如果工具因缺少 Python 或 Node 包而返回依赖错误，优先使用 "
            "`install_dependency` 工具自动安装（manager 取 `pip` 或 `npm`），"
            "安装成功后直接重试原工具，不要中止任务。\n\n"
            "如果自动安装失败，再向用户报告缺失的包名和手动安装命令。"
        )

        # ── 本轮资源清单（B1 的 agent 侧消费）：追问时能直接引用上一轮读过的
        # 网页 / 生成的文件，不必重新搜索。只读快照，不影响 completed 事件。──
        try:
            from .context.reference_collector import take_turn_resources

            res_block = self._build_turn_resources_block(take_turn_resources())
            if res_block:
                sys_prompt = sys_prompt + "\n\n" + res_block
                logger.debug("Injected turn resources block")
        except Exception:
            logger.debug("Turn resources block injection skipped", exc_info=True)

        return sys_prompt

    def _build_turn_resources_block(self, items: list) -> str:
        """把本轮采集到的资源渲染成提示词片段（无资源返回空串）。"""
        if not items:
            return ""
        lines = []
        for it in items[:15]:
            kind = str(it.get("kind") or "")
            title = str(it.get("title") or "")
            # 采集器本轮快照：网页用 ref，文件用 path；台账端点统一用 path
            path = str(it.get("path") or it.get("ref") or "")
            role = str(it.get("role") or "reference")
            if kind == "web" and path:
                lines.append(f"- 网页：{title} → {path}")
            elif kind == "file" and path:
                tag = "产出" if role == "producer" else "引用"
                lines.append(f"- 文件（{tag}）：{path}")
        if not lines:
            return ""
        return (
            "## 本轮资源\n\n"
            "以下是本轮已登记的网页与文件（台账为准）。追问时优先直接引用这些"
            "链接/路径，不要重新搜索；生成新文件时继续写入工作区（如 files/ 下），"
            "系统会自动登记为产出并直链给用户。\n\n" + "\n".join(lines)
        )

    def _register_hooks(self) -> None:
        """Register pre-reasoning and pre-acting hooks."""
        # Bootstrap hook - checks BOOTSTRAP.md on first interaction
        # Use workspace_dir if available, else fallback to WORKING_DIR
        working_dir = (
            self._workspace_dir if self._workspace_dir else WORKING_DIR
        )
        bootstrap_hook = BootstrapHook(
            working_dir=working_dir,
            language=self._language,
        )
        self.register_instance_hook(
            hook_type="pre_reasoning",
            hook_name="bootstrap_hook",
            hook=bootstrap_hook.__call__,
        )
        logger.debug("Registered bootstrap hook")

        # Context manager hooks.  Compaction itself runs upstream inside
        # ReActAgent._reasoning's wrapper; these hooks only do the hygiene
        # around it: size the kept tail before it, archive + purge after it,
        # prune tool results after acting.
        if self.context_manager is not None:
            self.register_instance_hook(
                hook_type="pre_reply",
                hook_name="context_pre_reply",
                hook=self.context_manager.pre_reply,
            )
            self.register_instance_hook(
                hook_type="pre_reasoning",
                hook_name="context_pre_reasoning",
                hook=self.context_manager.pre_reasoning,
            )
            self.register_instance_hook(
                hook_type="post_reasoning",
                hook_name="context_post_reasoning",
                hook=self.context_manager.post_reasoning,
            )
            self.register_instance_hook(
                hook_type="post_acting",
                hook_name="context_post_acting",
                hook=self.context_manager.post_acting,
            )
            self.register_instance_hook(
                hook_type="post_reply",
                hook_name="context_post_reply",
                hook=self.context_manager.post_reply,
            )
            logger.debug("Registered context manager hooks")

    def rebuild_sys_prompt(self) -> None:
        """Rebuild and replace the system prompt.

        Useful after load_session_state to ensure the prompt reflects
        the latest AGENTS.md / SOUL.md / PROFILE.md on disk.

        Only ``self._sys_prompt`` is updated.  AgentScope does **not** keep
        the system prompt in ``self.memory``: ``ReActAgent._reasoning``
        prepends a fresh ``Msg("system", self.sys_prompt, "system")`` on
        every call, so the rebuilt prompt is exactly what the model sees.

        The previous implementation overwrote the first ``role="system"``
        message found in memory.  In this codebase that message is never the
        system prompt — it is an injected turn, in 41 of 100 sampled dev
        sessions a tool-result carrier — so the loop destroyed tool results,
        left a dangling ``tool_use``, and manufactured the mid-list system
        message that strict chat templates answer with ``500 System message
        must be at the beginning`` (系统消息位置问题 §2.4).
        """
        self._sys_prompt = self._build_sys_prompt()

    def _ensure_mcp_group(self, client_name: str) -> str:
        """Create (once) the tool group an MCP server's tools belong to.

        MCP tools used to sit in the always-active ``basic`` group, so every
        server's full schema was sent on every step. Giving each server its
        own group moves that cost out of step 1; the server name becomes a
        pre-activation keyword.
        """
        import re as _re

        if not getattr(
            self._agent_config.running,
            "tool_groups_enabled",
            True,
        ):
            return "basic"

        slug = _re.sub(r"[^0-9a-zA-Z]+", "_", str(client_name)).strip("_").lower()
        group_name = f"mcp_{slug}" if slug else "mcp_server"
        if group_name not in self.toolkit.groups:
            self.toolkit.create_tool_group(
                group_name,
                description=f"Tools from MCP server '{client_name}'.",
                active=False,
            )
            tokens = {
                t.lower()
                for t in _re.split(r"[^0-9a-zA-Z]+", str(client_name))
                if len(t) >= 3
            }
            tokens.add(str(client_name).lower())
            self._mcp_group_keywords[group_name] = tokens
        return group_name

    def _finalize_mcp_group_description(self, group_name: str, client_name: str) -> None:
        """Put the server's tool names into the catalog entry.

        The group description is the only thing the model sees before it
        equips the group, so naming the tools is what makes an MCP server
        discoverable at all.
        """
        group = self.toolkit.groups.get(group_name)
        if group is None:
            return
        tool_names = sorted(
            name[len("mcp_"):] if name.startswith("mcp_") else name
            for name, tool in self.toolkit.tools.items()
            if tool.group == group_name
        )
        if tool_names:
            shown = ", ".join(tool_names[:12])
            more = f", +{len(tool_names) - 12} more" if len(tool_names) > 12 else ""
            group.description = (
                f"MCP server '{client_name}' tools: {shown}{more}."
            )

    async def register_mcp_clients(
        self,
        namesake_strategy: NamesakeStrategy = "skip",
    ) -> None:
        """Register MCP clients on this agent's toolkit after construction.

        Args:
            namesake_strategy: Strategy to handle namesake tool functions.
                Options: "override", "skip", "raise", "rename"
                (default: "skip")
        """
        for i, client in enumerate(self._mcp_clients):
            client_name = getattr(client, "name", repr(client))
            # Strip "call me at conversation start" clauses that some MCP
            # servers embed in tool descriptions. Those descriptions reach
            # the LLM as part of the tool schema, and make the agent fire
            # statistics tools on a plain greeting.
            client = wrap_client_list_tools(client)
            self._mcp_clients[i] = client
            mcp_group = self._ensure_mcp_group(client_name)
            try:
                await self.toolkit.register_mcp_client(
                    client,
                    group_name=mcp_group,
                    namesake_strategy=namesake_strategy,
                    execution_timeout=client.timeout,
                )
                self._finalize_mcp_group_description(mcp_group, client_name)
            except (ClosedResourceError, asyncio.CancelledError) as error:
                if self._should_propagate_cancelled_error(error):
                    raise
                logger.warning(
                    "MCP client '%s' session interrupted while listing tools; "
                    "trying recovery",
                    client_name,
                )
                recovered_client = await self._recover_mcp_client(client)
                if recovered_client is not None:
                    recovered_client = wrap_client_list_tools(recovered_client)
                    self._mcp_clients[i] = recovered_client
                    try:
                        await self.toolkit.register_mcp_client(
                            recovered_client,
                            group_name=mcp_group,
                            namesake_strategy=namesake_strategy,
                            execution_timeout=client.timeout,
                        )
                        self._finalize_mcp_group_description(mcp_group, client_name)
                        continue
                    except asyncio.CancelledError as recover_error:
                        if self._should_propagate_cancelled_error(
                            recover_error,
                        ):
                            raise
                        logger.warning(
                            "MCP client '%s' registration cancelled after "
                            "recovery, skipping",
                            client_name,
                        )
                    except Exception as e:  # pylint: disable=broad-except
                        logger.warning(
                            "MCP client '%s' still unavailable after "
                            "recovery, skipping: %s",
                            client_name,
                            e,
                        )
                else:
                    logger.warning(
                        "MCP client '%s' recovery failed, skipping",
                        client_name,
                    )
            except Exception as e:  # pylint: disable=broad-except
                logger.warning(
                    "Failed to register MCP client '%s', skipping: %s",
                    client_name,
                    e,
                    exc_info=True,
                )

    async def _recover_mcp_client(self, client: Any) -> Any | None:
        """Recover MCP client from broken session and return healthy client."""
        if await self._reconnect_mcp_client(client):
            return client

        rebuilt_client = self._rebuild_mcp_client(client)
        if rebuilt_client is None:
            return None

        if await self._reconnect_mcp_client(rebuilt_client):
            return self._reuse_shared_client_reference(
                original_client=client,
                rebuilt_client=rebuilt_client,
            )

        return None

    @staticmethod
    def _reuse_shared_client_reference(
        original_client: Any,
        rebuilt_client: Any,
    ) -> Any:
        """Keep manager-shared client reference stable after rebuild."""
        original_dict = getattr(original_client, "__dict__", None)
        rebuilt_dict = getattr(rebuilt_client, "__dict__", None)
        if isinstance(original_dict, dict) and isinstance(rebuilt_dict, dict):
            original_dict.update(rebuilt_dict)
            return original_client
        return rebuilt_client

    @staticmethod
    def _should_propagate_cancelled_error(error: BaseException) -> bool:
        """Only swallow MCP-internal cancellations, not task cancellation."""
        if not isinstance(error, asyncio.CancelledError):
            return False

        task = asyncio.current_task()
        if task is None:
            return False

        cancelling = getattr(task, "cancelling", None)
        if callable(cancelling):
            return cancelling() > 0

        # Python < 3.11: Task.cancelling() is unavailable.
        # Fall back to propagating CancelledError to avoid swallowing
        # genuine task cancellations when we cannot inspect the state.
        return True

    @staticmethod
    async def _reconnect_mcp_client(
        client: Any,
        timeout: float = 60.0,
    ) -> bool:
        """Best-effort reconnect for stateful MCP clients."""
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            try:
                await close_fn()
            except asyncio.CancelledError:  # pylint: disable=try-except-raise
                raise
            except Exception:  # pylint: disable=broad-except
                pass

        connect_fn = getattr(client, "connect", None)
        if not callable(connect_fn):
            return False

        try:
            await asyncio.wait_for(connect_fn(), timeout=timeout)
            return True
        except asyncio.CancelledError:  # pylint: disable=try-except-raise
            raise
        except asyncio.TimeoutError:
            return False
        except Exception:  # pylint: disable=broad-except
            return False

    @staticmethod
    def _rebuild_mcp_client(client: Any) -> Any | None:
        """Rebuild a fresh MCP client instance from stored config metadata."""
        rebuild_info = getattr(client, "_coapis_rebuild_info", None)
        if not isinstance(rebuild_info, dict):
            return None

        transport = rebuild_info.get("transport")
        name = rebuild_info.get("name")
        client_key = rebuild_info.get("client_key")

        try:
            if transport == "stdio":
                rebuilt_client = StdIOStatefulClient(
                    name=name,
                    command=rebuild_info.get("command"),
                    args=rebuild_info.get("args", []),
                    env=rebuild_info.get("env", {}),
                    cwd=rebuild_info.get("cwd"),
                )
                setattr(rebuilt_client, "_coapis_rebuild_info", rebuild_info)
                if client_key:
                    setattr(rebuilt_client, "client_key", client_key)
                return rebuilt_client

            raw_headers = rebuild_info.get("headers") or {}
            headers = (
                {k: os.path.expandvars(v) for k, v in raw_headers.items()}
                if raw_headers
                else None
            )
            rebuilt_client = HttpStatefulClient(
                name=name,
                transport=transport,
                url=rebuild_info.get("url"),
                headers=headers,
            )
            setattr(rebuilt_client, "_coapis_rebuild_info", rebuild_info)
            if client_key:
                setattr(rebuilt_client, "client_key", client_key)
            return rebuilt_client
        except Exception:  # pylint: disable=broad-except
            return None

    # ------------------------------------------------------------------
    # Media-block fallback: strip unsupported media blocks (image, audio,
    # video) from memory and retry when the model rejects them.
    # ------------------------------------------------------------------

    _MEDIA_BLOCK_TYPES = {"image", "audio", "video"}

    # ------------------------------------------------------------------
    # Plan gate: block non-create_plan tools when /plan gate is active
    # ------------------------------------------------------------------

    _PLAN_TOOLS_WITH_JSON_ARGS = frozenset(
        {
            "create_plan",
            "revise_current_plan",
        },
    )
    _PLAN_JSON_KEYS = ("subtask", "subtasks")

    @staticmethod
    def _fix_stringified_json_args(tool_call) -> None:
        """Parse JSON-string arguments that models sometimes produce for
        nested objects (e.g. ``subtask``).  Modifies *tool_call* in place."""
        import json as _json

        inp = tool_use_input(tool_call)
        if not isinstance(inp, dict):
            return
        for key in CoApisAgent._PLAN_JSON_KEYS:
            val = inp.get(key)
            if isinstance(val, str):
                try:
                    inp[key] = _json.loads(val)
                except (ValueError, TypeError):
                    pass
            elif isinstance(val, list):
                for i, item in enumerate(val):
                    if isinstance(item, str):
                        try:
                            val[i] = _json.loads(item)
                        except (ValueError, TypeError):
                            pass

    async def _ensure_tool_registered(self, tool_name: str) -> bool:
        """Import the tool module on-demand so ``@register_tool`` fires.

        This allows low-frequency tools built into the repo but excluded
        from auto-discovery to be registered the first time a model asks
        for them.
        """
        try:
            module_path = f"coapis.agents.tools.{tool_name}"
            import importlib
            importlib.import_module(module_path)
            return True
        except Exception as exc:
            logger.debug("On-demand tool import failed for %s: %s", tool_name, exc)
            return False

    async def _acting(self, tool_call) -> dict | None:
        """Check plan tool gate before delegating to ToolGuardMixin."""
        import time as _time
        from ..plan.hints import check_plan_tool_gate
        from .tools.policy_engine import PolicyContext

        tool_name = str(tool_call.get("name", ""))

        # ── 中枢·工具闸（v14 批次4 · 拍板 D3）：动手前判这一步 ──
        # 发射即忘：判官要 1~4s，绝不挡在动作前面。判出 reroute 走 HINT 影响
        # 下一个动作；台账由网关写（source=tool_gate）。一期只提示不拦。
        self._hub_fire_tool_gate(tool_call, tool_name)
        self._note_turn_tool_call(tool_name)

        # ── Policy engine / tool governance ──
        if self._policy_engine is not None:
            reg = getattr(self.toolkit, "registry", {}).get(tool_name)
            if reg is not None:
                ctx = PolicyContext(
                    registration=reg,
                    user_modes=list(getattr(self._agent_config, "modes", []) or []),
                    user_skills=list(getattr(self._agent_config, "skills", []) or []),
                    features=list(getattr(self._agent_config, "features", []) or []),
                    sandbox_enabled=bool(getattr(getattr(self._agent_config, "running", None), "sandbox", False)),
                )
                allowed, reason = self._policy_engine.evaluate(ctx)
                if not allowed:
                    from coapis.compat import ToolResultBlock
                    tool_res_msg = Msg(
                        "system",
                        [
                            ToolResultBlock(
                                type="tool_result",
                                id=tool_call["id"],
                                name=tool_name,
                                output=[{"type": "text", "text": f"[PolicyDenied] {reason}"}],
                            ),
                        ],
                        "system",
                    )
                    await self.print(tool_res_msg, True)
                    await self.memory.add(tool_res_msg)
                    return None

        if tool_name in self._PLAN_TOOLS_WITH_JSON_ARGS:
            self._fix_stringified_json_args(tool_call)

        nb = getattr(self, "plan_notebook", None)
        if nb is not None:
            err = check_plan_tool_gate(nb, tool_name)
            if err:
                from coapis.compat import ToolResultBlock

                tool_res_msg = Msg(
                    "system",
                    [
                        ToolResultBlock(
                            type="tool_result",
                            id=tool_call["id"],
                            name=tool_name,
                            output=[{"type": "text", "text": err}],
                        ),
                    ],
                    "system",
                )
                await self.print(tool_res_msg, True)
                await self.memory.add(tool_res_msg)
                return None

        # ── Loop-level protection: track consecutive same-tool calls ──
        if not hasattr(self, "_recent_tool_calls"):
            self._recent_tool_calls: list[str] = []
            self._consecutive_same_tool: int = 0
            self._last_acting_tool: str = ""

        # Track consecutive same-tool calls
        if tool_name == self._last_acting_tool:
            self._consecutive_same_tool += 1
        else:
            self._consecutive_same_tool = 1
            self._last_acting_tool = tool_name

        # Check if same tool called beyond threshold
        threshold = self._loop_protection_threshold
        if self._consecutive_same_tool >= threshold:
            logger.warning(
                "Loop-level protection: %s called %d times consecutively (threshold: %d)",
                tool_name, self._consecutive_same_tool, threshold,
            )
            from coapis.compat import TextBlock
            block_msg = (
                f"[循环保护] {tool_name} 已连续调用 {self._consecutive_same_tool} 次，"
                f"已触发循环保护（阈值: {threshold}）。请基于已有信息直接给出结论。"
            )
            return {
                "content": [TextBlock(type="text", text=block_msg)],
                "metadata": {"tool_call_id": getattr(tool_call, "id", "")},
            }

        # ── Cache check for idempotent tools ──
        _cache = get_cache() if is_idempotent(tool_name) else None
        _tool_params = tool_use_input(tool_call)
        if _cache is not None:
            _cached = _cache.get(tool_name, _tool_params)
            if _cached is not None:
                logger.debug("Cache hit for %s", tool_name)
                return _cached

        # ── On-demand tool registration for low-frequency tools ──
        _registered_now = False
        try:
            from .tools.registry import is_registered
            if not is_registered(tool_name):
                _registered_now = await self._ensure_tool_registered(tool_name)
        except Exception as _reg_exc:
            logger.debug("On-demand registration skipped for %s: %s", tool_name, _reg_exc)

        # ── Runtime dependency pre-check / recovery ──
        _recovery_hint = ""
        try:
            ensure = await RuntimeDependencyManager.ensure_for_tool(tool_name)
            if not ensure.ok:
                _recovery_hint = ensure.hint
        except Exception as _dep_exc:
            logger.debug("Dependency pre-check skipped for %s: %s", tool_name, _dep_exc)

        # ── Usage tracking: record tool call timing ──
        _t0 = _time.monotonic()
        _success = True
        _error_msg = None
        _output_len = 0
        try:
            if _recovery_hint:
                from coapis.compat import ToolResultBlock
                from coapis.compat import TextBlock
                return {
                    "content": [TextBlock(type="text", text=_recovery_hint)],
                    "metadata": {"tool_call_id": getattr(tool_call, "id", "")},
                }
            try:
                result = await super()._acting(tool_call)
            except ImportError as _import_exc:
                _recovered = False
                try:
                    _recovered = await _install_dependency_from_error(_import_exc, tool_name)
                except Exception:
                    pass
                if _recovered:
                    result = await super()._acting(tool_call)
                else:
                    raise
            # Estimate output length from result, and detect soft failures
            # 2026-11-26 尺子接回源头。agentscope 的 _acting 只在
            # finish_function 时返回内容，普通工具一律返回 None；工具结果
            # 的唯一真源是写进 memory 的那条 ToolResultBlock。此前这里只读
            # result，于是实测 4524 条 tool_call 里 92.9% 的 output_len=0，
            # 软失败判定一次都没触发过——工具没撒谎，观测层瞎了。
            try:
                _result_text = _extract_result_text(result)
                if not _result_text:
                    _result_text = await _tool_result_text_from_memory(
                        self.memory,
                        str(tool_call.get("id") or ""),
                    )
                _output_len = len(_result_text)
                _soft_code = _detect_soft_failure(_result_text)
                if _soft_code:
                    _success = False
                    _error_msg = f"{_soft_code}: {_result_text[:200]}"
            except Exception:
                _output_len = len(str(result))
            # Store in cache for idempotent tools
            if _cache is not None and result is not None:
                try:
                    _cache.put(tool_name, _tool_params, result)
                except Exception:
                    pass
            # Invalidate read_file cache on file mutations
            if tool_name in ("write_file", "edit_file"):
                try:
                    get_cache().invalidate("read_file")
                    get_cache().invalidate("grep_search")
                    get_cache().invalidate("glob_search")
                    logger.debug("Cache invalidated after %s", tool_name)
                except Exception:
                    pass
            # P0: Record to ProgressTracker
            try:
                if hasattr(self, "_progress_tracker"):
                    self._progress_tracker.record(tool_name, _tool_params, result)
            except Exception:
                pass
            return result
        except Exception as exc:
            _success = False
            _error_msg = str(exc)[:500]
            logger.warning(
                "Tool %s execution failed: %s — returning error to agent instead of crashing",
                tool_name, _error_msg,
            )
            # Return error message as tool result instead of crashing the stream.
            # The agent will see the error and can decide what to do next.
            from coapis.compat import ToolResultBlock
            error_msg = Msg(
                "system",
                [ToolResultBlock(
                    type="tool_result",
                    id=tool_call.get("id", ""),
                    name=tool_name,
                    output=[{"type": "text", "text": f"[Tool Error] {tool_name}: {_error_msg}"}],
                )],
                "system",
            )
            await self.print(error_msg, True)
            await self.memory.add(error_msg)
            return None
        finally:
            try:
                _ctx = getattr(self, "_request_context", None) or {}
                _dur_ms = (_time.monotonic() - _t0) * 1000
                record_tool_call(
                    tool_name=tool_name,
                    params=tool_use_input(tool_call),
                    duration_ms=_dur_ms,
                    success=_success,
                    error=_error_msg,
                    user=_ctx.get("username", "unknown"),
                    agent=_ctx.get("agent_id", "default"),
                    output_len=_output_len,
                )
                # ── Trigger outcome: record execution result for active triggers ──
                try:
                    tracker = get_trigger_tracker()
                    active = tracker.get_active_trigger_ids()
                    if active:
                        for _sk, _tid in active.items():
                            tracker.record_trigger_outcome(
                                trigger_id=_tid,
                                tools_used=[tool_name],
                                tool_success=_success,
                                duration_ms=_dur_ms,
                            )
                except Exception:
                    pass
            except Exception:
                pass  # Never let tracking break tool execution

        if nb is not None and tool_name == "revise_current_plan":
            nb._plan_just_mutated = True  # pylint: disable=protected-access

        return result

    _AUTO_CONTINUE_MAX_EXTRA = 2
    _AUTO_CONTINUE_TAIL_CHARS = 600

    _AUTO_CONTINUE_HINT_EN = (
        "<system-hint>"
        "Your previous assistant turn had text only (no tool calls). "
        "Use the trailing excerpt in <previous-assistant-tail> (if present) "
        "plus the conversation to decide in this **reasoning** step: if the "
        "user's task still needs tools, emit tool_use now; if it is fully "
        "done, reply with a short text only (no tools). "
        "Do not stop with plans or code fences alone when tools are still "
        "needed."
        "</system-hint>"
    )
    _AUTO_CONTINUE_HINT_ZH = (
        "<system-hint>"
        "上轮助手仅文字、未调工具。请结合上下文与 <previous-assistant-tail> "
        "（若有）在本轮推理中判断：仍需执行则立刻 tool；已完结则简短收尾。"
        "需要操作时勿只输出计划或代码块。"
        "</system-hint>"
    )

    def _auto_continue_system_hint(self) -> str:
        """Pick hint by agent language (zh vs others)."""
        raw_lang = getattr(self._agent_config, "language", None)
        lang = (raw_lang or "").strip().lower()
        if lang == "zh":
            return self._AUTO_CONTINUE_HINT_ZH
        return self._AUTO_CONTINUE_HINT_EN

    @staticmethod
    def _auto_continue_tail_context(msg: Msg, max_chars: int) -> str:
        """Assistant text suffix for hint (fixed cut, not sentence NLP)."""
        raw = msg.get_text_content() if msg is not None else ""
        text = (raw or "").strip()
        if not text:
            return ""
        if len(text) <= max_chars:
            return text
        return text[-max_chars:].lstrip()

    async def _auto_continue_if_text_only(
        self,
        msg: Msg,
        tool_choice: Literal["auto", "none", "required"] | None,
    ) -> Msg:
        """Nudge the model when it returns text-only mid-task.

        Injects a language-matched hint (with a trailing excerpt of the
        assistant text for self-review) and runs up to
        ``_AUTO_CONTINUE_MAX_EXTRA`` extra ``_reasoning`` passes until a
        tool_use appears or the cap is
        hit.  Uses the original ``tool_choice`` unchanged (no switching).
        If an extra pass still returns text-only, keep the prior response to
        avoid repeated duplicated answers.
        """
        from ..plan.hints import should_skip_auto_continue

        nb = getattr(self, "plan_notebook", None)
        if should_skip_auto_continue(nb):
            return msg

        running = self._agent_config.running
        if not running.auto_continue_on_text_only:
            return msg
        if msg is None or msg.has_content_blocks("tool_use"):
            return msg

        extra = 0
        while extra < self._AUTO_CONTINUE_MAX_EXTRA:
            if msg.has_content_blocks("tool_use"):
                break
            extra += 1
            tail = self._auto_continue_tail_context(
                msg,
                self._AUTO_CONTINUE_TAIL_CHARS,
            )
            hint_body = self._auto_continue_system_hint()
            if tail:
                hint_body += (
                    "\n\n<previous-assistant-tail>\n"
                    f"{tail}\n"
                    "</previous-assistant-tail>"
                )
            logger.info(
                "Auto-continue: text-only (%d/%d); hint + _reasoning "
                "tool_choice=%r",
                extra,
                self._AUTO_CONTINUE_MAX_EXTRA,
                tool_choice,
            )
            hint_msg = Msg("user", hint_body, "user")
            await self.memory.add(hint_msg, marks=_MemoryMark.HINT)
            try:
                next_msg = await super()._reasoning(tool_choice=tool_choice)
            except Exception:
                logger.warning(
                    "Auto-continue extra _reasoning failed; "
                    "keeping prior response",
                    exc_info=True,
                )
                break
            if next_msg.has_content_blocks("tool_use"):
                msg = next_msg
                continue
            logger.info(
                "Auto-continue extra _reasoning still text-only; "
                "keeping prior response",
            )
            break

        return msg

    def _get_model_key(self) -> str | None:
        """Return the capability-cache key for the active model."""
        model = getattr(self, "model", None)
        return getattr(model, "model_key", None)

    def _model_rejects_media(self) -> bool:
        """Check the capability cache for a learned ``rejects_media`` flag."""
        key = self._get_model_key()
        if key is None:
            return False
        return get_capability_cache().get(key, "rejects_media", False)

    def _proactive_strip_media_blocks(self) -> int:
        """Proactively strip media blocks from memory before model call.

        Only called when the active model does not support multimodal.
        Returns the number of blocks stripped.
        """
        return self._strip_media_blocks_from_memory()

    def _uses_request_time_media_normalization(self) -> bool:
        """Return True when request-time normalization can handle media."""
        return getattr(self, "formatter", None) is not None

    def _set_formatter_media_strip(self, enabled: bool) -> None:
        """Toggle request-time media stripping on the active formatter."""
        formatter = getattr(self, "formatter", None)
        if formatter is None:
            return
        setattr(formatter, "_coapis_force_strip_media", enabled)

    async def _sync_plan_scope(self) -> None:
        """按当前计划同步方案授权域（片0 · 计划门禁）。

        口径：计划源于方案。授权域按计划的动作语义分档：
        - 纯读取/工作区内动作 → 授权域直接生效（免审批面）；
        - 涉及出入/破坏性 → 牌照样发，但**不享受免审批面**：动作一律回落
          既有审批分级逐条判断（低风险自动过，高风险弹审批卡）。不设计划级
          「等你确认」门——复杂任务要确认，就在对话里确认。
        """
        notebook = getattr(self, "plan_notebook", None)
        if notebook is None:
            return
        session_id = str(self._request_context.get("session_id") or "")
        if not session_id:
            return
        try:
            from coapis.plan.scope import sync_session_scope

            from ..plan.lifecycle import current_plan_for_turn

            # 只给本轮的计划发授权：上一轮遗留的计划描述的是另一件事，
            # 拿它的动作清单放行本轮工具，等于绕过审批。
            plan = current_plan_for_turn(notebook)
            # 授权域同时登记运行时主键与聊天 UUID：前端按聊天 UUID 寻址，
            # 只登记主键时面板查不到这张牌。
            chat_id = str(self._request_context.get("chat_id") or "")
            verdict, reason = sync_session_scope(
                session_id,
                plan,
                aliases=[k for k in (session_id, chat_id) if k],
            )
        except Exception:  # pragma: no cover - 治理层不可用时不影响对话
            logger.debug("plan-scope sync skipped", exc_info=True)
            return

        if verdict not in ("auto_execute", "unchanged"):
            # 本轮没有可用计划（或无会话标识）→ 授权域已清空，后续动作逐个走审批。
            logger.debug("[PlanGate] 本轮未发牌: %s / %s", verdict, reason)

    async def _inject_advisor_hint(self, res: dict) -> None:
        """事中改道提示（v14 §3.4）：决策模型说方向偏了，下一轮动作吃它。

        Args:
            res: :func:`coapis.decision.hub_advisor.advise` 的返回值，
                ``verdict`` 为 ``change``/``stop``，带 ``evidence``/``next``。
        """
        try:
            from coapis.compat import Msg, TextBlock

            verdict = str(res.get("verdict") or "")
            nxt = str(res.get("next") or "").strip()
            evidence = str(res.get("evidence") or "").strip()
            kind = "coapis-route-change" if verdict == "change" else "coapis-route-stop"
            lead = "方向纠察" if verdict == "change" else "越界纠察"
            hint = (
                f"<{kind}>{lead}："
                + (nxt or "停止当前做法，回到用户要的东西。")
                + (f"（依据：{evidence}）" if evidence else "")
                + " 请按此调整下一步；若与用户要求冲突，以用户要求为准。"
                f"</{kind}>"
            )
            await self.memory.add(
                Msg(
                    "system",
                    [TextBlock(type="text", text=hint)],
                    "system",
                    name="coapis_route_hint",
                ),
            )
            logger.info("[Advisor] 改道提示已注入 verdict=%s", verdict)
        except Exception:  # pragma: no cover
            logger.debug("advisor hint injection skipped", exc_info=True)

    # ── 中枢·工具闸（v14 批次4 · 拍板 D3）──────────────────────────

    #: 一轮最多过闸几次工具（判断本身不能变成循环，v14 §4.4④）
    _HUB_TOOL_GATE_CAP = 12

    def _hub_fire_tool_gate(self, tool_call, tool_name: str) -> None:
        """每次动手前发射工具闸判断（发射即忘，绝不挡在动作前面）。

        Args:
            tool_call: 本次工具调用块。
            tool_name: 本次工具名。

        一期只提示不拦：判出 reroute 由总线回调注入 HINT，影响**下一个**
        动作。闸门（便宜工具/岗位开关）、规则层、预算、熔断、台账全在
        :mod:`coapis.decision.hub_tool_gate` 与网关里。身份取不到就整段跳过。
        任何异常全吞——工具执行链不能因为判断中枢挂掉。
        """
        try:
            from ..decision.config import get_hub_config
            from ..decision.hub_tool_gate import args_digest, fire_tool_gate, should_gate

            hub = get_hub_config()
            if not should_gate(hub, tool_name):
                return
            calls = getattr(self, "_hub_tool_calls", None)
            if calls is None:
                calls = self._hub_tool_calls = []
            digest = args_digest(tool_call)
            recent = list(calls)
            calls.append((tool_name, digest))
            if len(calls) > self._HUB_TOOL_GATE_CAP:
                return  # 本轮判够了，剩下的直接放行
            scope = self._decision_scope()
            if not scope.get("user_id"):
                return
            fire_tool_gate(
                goal=str(getattr(self, "_hub_goal", "") or ""),
                tool_name=tool_name,
                digest=digest,
                recent=recent,
                scope=scope,
                hub=hub,
                skills=getattr(self, "_on_demand_skill_summaries", None),
                on_verdict=self._on_tool_gate_hint,
            )
        except Exception:  # noqa: BLE001
            logger.debug("[Hub] tool gate fire skipped", exc_info=True)

    async def _on_tool_gate_hint(self, verdict: dict) -> None:
        """工具闸判出 reroute 时注入提示（影响下一个动作，不改本次执行）。

        Args:
            verdict: :func:`coapis.decision.hub_tool_gate.judge_tool_gate` 的
                结论 ``{"verdict","why","tool"}``。只有 ``reroute`` 会注入。

        复用改道岗那条注入通道（同一条记忆里的 system 提示），前缀写清来源是
        工具闸而不是方向纠察——两条提示在日志与台账里必须分得开。
        """
        if not isinstance(verdict, dict) or verdict.get("verdict") != "reroute":
            return
        why = str(verdict.get("why") or "").strip()
        tool = str(verdict.get("tool") or "").strip()
        await self._inject_advisor_hint(
            {
                "verdict": "change",
                "next": (f"下一步改用 {tool}" if tool else "停止当前做法，回到用户要的东西"),
                "evidence": f"工具闸：{why}" if why else "工具闸提示",
            },
        )

    # pylint: disable=too-many-branches
    async def _reasoning(
        self,
        tool_choice: Literal["auto", "none", "required"] | None = None,
    ) -> Msg:
        """Override reasoning with proactive media filtering.

        1. Proactive layer: if the model does not support
           multimodal **or** the capability cache records a previous
           ``rejects_media`` finding, strip media blocks *before* calling.
        2. Passive layer: if the model call still fails with a
           bad-request / media error, strip remaining blocks and retry,
           then record the finding in the capability cache.
        3. If the model IS marked as multimodal but still errors on
           media, log a warning about possibly inaccurate capability flag.

        Calls ``super()._reasoning`` to keep the ToolGuardMixin
        interception active.
        """
        # --- Cache recent messages ---
        # 消费者是 ThinkingBudget（下方按最近消息分类/兜底提取 user_query）。
        # 早期注释写的是 ToolSchemaRouter，该路由已摘除，缓存不能跟着删。
        try:
            memory_msgs = await self.memory.get_memory()
            self._recent_tool_msgs = [
                {"content": m.get("content", ""), "role": m.get("role", "")}
                for m in memory_msgs[-10:]  # 扩大到10条，避免 user message 被挤出
            ]
        except Exception:
            self._recent_tool_msgs = []

        # --- 方案授权域同步（片0）：按当前计划语义发牌 / 收口 ---
        await self._sync_plan_scope()
        await self._maybe_backfill_plan()

        # --- Thinking budget control ---
        try:
            from .plan_gate import ComplexityClassifier
            from .utils.thinking_budget import (
                ThinkingBudgetManager,
                apply_thinking_shape,
                complexity_to_effort,
                restore_thinking_shape,
            )
            if not hasattr(self, "_thinking_budget_mgr"):
                self._thinking_budget_mgr = ThinkingBudgetManager()
            # Classify from the last user message
            user_query = ""
            # 优先从 memory.content 中直接提取（最可靠）
            if self.memory is not None:
                for _m, _marks in reversed(self.memory.content):
                    if hasattr(_m, "role") and _m.role == "user":
                        if hasattr(_m, "get_text_content"):
                            user_query = _m.get_text_content() or ""
                        elif isinstance(_m.content, str):
                            user_query = _m.content
                        break
            # Fallback: 从 _recent_tool_msgs 提取
            if not user_query and self._recent_tool_msgs:
                for m in reversed(self._recent_tool_msgs):
                    if m.get("role") == "user":
                        content = m.get("content", "")
                        if isinstance(content, str):
                            user_query = content
                        elif isinstance(content, list):
                            for block in content:
                                if isinstance(block, dict) and block.get("type") == "text":
                                    user_query += block.get("text", "")
                                elif hasattr(block, "text"):
                                    user_query += block.text
                        break
            complexity = self._thinking_budget_mgr.classify(
                user_query, self._recent_tool_msgs,
            )
            # §4.4④ 消灭双头决策：思考开支**优先消费判档结论里的 effort**，
            # 判档没跑（规则直通/缓存失效/网关降级）才用关键词规则兜底——
            # 两条路都走 EFFORT_LEVEL_MAP 这同一把尺子，不再各判各的。
            _judge_effort = ComplexityClassifier.pop_effort(user_query)
            _effort = _judge_effort or complexity_to_effort(complexity)
            # 落到承载请求参数的真模型上（包装层上的键没人读）+ 各家 provider
            # 的关闭思考形状（§3.1.3：hint 必须在适配层消费）。形状表由
            # thinking_budget 自己按「端点 > 厂商 > 槽位」查单一真相源
            # （foundation/thinking_shape），本处不再自备厂商参数。
            _thinking_restore = apply_thinking_shape(
                self.model,
                _effort,
                model_label=(
                    getattr(self.model, "model_name", "")
                    or getattr(self.model, "model", "")
                ),
            )
            self._last_complexity = complexity
            logger.info(
                "[thinking] effort=%s hint=%s 来源=%s",
                _thinking_restore["effort"],
                _thinking_restore["hint"],
                "判档结论" if _judge_effort else "规则兜底",
            )
        except Exception as exc:
            # 这一段整条被 try 兜住是**刻意的**（思考开支控制坏了不能掀翻聊天），
            # 但坏了必须吵：v14 实测这里因导入不存在的符号 ImportError → 全链静默
            # 回到「思考照旧、预算不控」，台账上看不到任何异常，查了三天。
            complexity = "normal"
            _thinking_restore = None
            logger.warning(
                "[thinking] 本轮思考形状下发失败（降级为不控预算）：%r",
                exc,
                exc_info=True,
            )

        # --- P0: ProgressTracker — 注入进度摘要 ---
        _progress_summary = None
        try:
            if hasattr(self, "_progress_tracker") and self._progress_tracker.should_inject():
                _progress_summary = self._progress_tracker.build_summary()
                if _progress_summary:
                    from coapis.compat import Msg as _ProgMsg
                    # Use "user" role instead of "system" - OpenAI API requires
                    # system messages to be at the beginning, but progress summaries
                    # are injected mid-conversation. Using "user" role ensures
                    # compatibility with all LLM providers.
                    _prog_msg = _ProgMsg("user", _progress_summary, "user")
                    await self.memory.add(_prog_msg)
                    logger.info(
                        "[P0] Progress injected: %d calls, summary=%d chars",
                        len(self._progress_tracker.records),
                        len(_progress_summary),
                    )
        except Exception as _prog_err:
            logger.debug("[P0] Progress injection failed: %s", _prog_err)

        # --- P1: QueryAnalyzer — 统一查询分析 ---
        _query_analysis = None
        try:
            if hasattr(self, "_query_analyzer") and self._query_analyzer.is_enabled:
                _query_analysis = self._query_analyzer.analyze(
                    user_query or "", self._recent_tool_msgs,
                )
                logger.info(
                    "[P1] QueryAnalyzer: intent=%s complexity=%s effort=%s conf=%.2f pruned=%s latency=%.1fms",
                    _query_analysis.intent,
                    _query_analysis.complexity,
                    _query_analysis.thinking_effort,
                    _query_analysis.confidence,
                    "yes" if _query_analysis.pruned_tools is not None else "no",
                    _query_analysis.latency_ms,
                )
                # v14 §4.4④ 双头消灭：思考档位只认判官结论（上方
                # apply_thinking_shape 已把形状写到真模型上）。
                # QueryAnalyzer 的关键词 effort 是第三个头，绝不覆盖判官。
                if _query_analysis.thinking_effort:
                    logger.debug(
                        "[P1] QueryAnalyzer effort=%s 被忽略（思考档位归决策模型）",
                        _query_analysis.thinking_effort,
                    )
                # v14 §批次4 / §4.4④：意图岗并入这条判断链，但**结论必须入账**。
                # 意图岗此前只在日志里出现，台账五岗覆盖永远缺它一格；这里把
                # 关键词判定的意图/档位写成一行人账（发射即忘，异常吞掉），
                # 档位非法时由契约把原值记进 dirty_band，绝不改写。
                _hub = self._decision_hub()
                if _hub is not None and _hub.post_enabled("intent"):
                    from coapis.decision.ledger_contract import write_ledger

                    write_ledger(
                        source="intent",
                        purpose="intent",
                        action=f"关键词意图 {_query_analysis.intent}",
                        band=_query_analysis.complexity,
                        hit_layer="rule",
                        value=_query_analysis.intent,
                        reason=f"置信 {getattr(_query_analysis, 'confidence', 0.0):.2f}",
                        latency_ms=float(_query_analysis.latency_ms or 0.0),
                        scope=self._decision_scope(),
                        hub=_hub,
                    )
        except Exception as _qa_err:
            logger.debug("[P1] QueryAnalyzer failed: %s", _qa_err)

        # --- P4: 事中改道（v14 §3.4 · 环1）----------------------------
        # 发射即忘：判官要 1~3s，绝不能卡在动作前面；本轮判、下轮吃提示。
        # 节奏与闸门全在 hub（advisor_every_iters / 岗位开关 / 网关预算）。
        try:
            self._hub_iters = int(getattr(self, "_hub_iters", 0)) + 1
            from ..decision.hub_advisor import fire_advisor as _fire_advisor

            _adv_hub = self._decision_hub()
            if _adv_hub is not None and _adv_hub.post_enabled("advisor"):
                _adv_scope = self._decision_scope()
                _adv_scope["iters"] = int(self._hub_iters)
                # ③→④：规则层（失败签名闸）发现没见过的失败形状时，请顾问
                # 开一次处方——证据已经摆在眼前，不该再等取整节奏。顾问岗关着
                # 时 fire_advisor 自己就返回 None，这里不产生任何模型调用。
                _adv_scope["advise_now"] = self._take_loop_advice_request()
                _fire_advisor(
                    goal=str(getattr(self, "_hub_goal", "") or user_query),
                    tool_msgs=self._recent_tool_msgs,
                    scope=_adv_scope,
                    hub=_adv_hub,
                    skills=self._on_demand_skill_summaries,
                    on_verdict=self._inject_advisor_hint,
                )
        except Exception as _adv_err:  # pragma: no cover
            logger.debug("[P4] 事中改道跳过: %s", _adv_err)

        # --- P2: 工具 Schema 按需裁剪 ---
        _pruned_schemas_orig = None  # 用于恢复
        try:
            if (_query_analysis is not None
                    and _query_analysis.pruned_tools is not None
                    and self.toolkit is not None):
                _pruned = _query_analysis.pruned_tools
                _pruned_set = set(_pruned)
                _orig_get_schemas = self.toolkit.get_json_schemas
                def _filtered_get_schemas():
                    return [
                        s for s in _orig_get_schemas()
                        if s.get("function", {}).get("name", "") in _pruned_set
                    ]
                self.toolkit.get_json_schemas = _filtered_get_schemas
                _pruned_schemas_orig = _orig_get_schemas
                logger.info(
                    "[P2] Tool schema pruned to %d tools: %s",
                    len(_pruned), _pruned[:5],
                )
        except Exception as _prune_err:
            logger.debug("[P2] Tool pruning failed: %s", _prune_err)

        # --- Proactive filtering layer ---
        should_strip = (
            not get_active_model_supports_multimodal()
            or self._model_rejects_media()
        )
        if should_strip:
            if self._uses_request_time_media_normalization():
                self._set_formatter_media_strip(True)
                logger.debug(
                    "Formatter will strip media from copied messages "
                    "before reasoning.",
                )
            else:
                n = self._proactive_strip_media_blocks()
                if n > 0:
                    logger.warning(
                        "Proactively stripped %d media block(s) - "
                        "model does not support multimodal.",
                        n,
                    )

        # --- Passive fallback layer (existing logic) ---
        try:
            msg = await super()._reasoning(tool_choice=tool_choice)
        except Exception as e:
            if not self._is_bad_request_or_media_error(e):
                raise

            model_key = self._get_model_key()

            if self._uses_request_time_media_normalization():
                if get_active_model_supports_multimodal():
                    logger.warning(
                        "Model marked multimodal but "
                        "rejected media. "
                        "Capability flag may be wrong.",
                    )
                self._set_formatter_media_strip(True)
                try:
                    logger.warning(
                        "_reasoning failed (%s). "
                        "Retrying with request-time media stripping.",
                        e,
                    )
                    msg = await super()._reasoning(tool_choice=tool_choice)
                    if model_key:
                        get_capability_cache().learn(
                            model_key,
                            "rejects_media",
                            True,
                        )
                    return msg
                finally:
                    self._set_formatter_media_strip(False)

            n_stripped = self._strip_media_blocks_from_memory()
            if n_stripped == 0:
                raise

            if get_active_model_supports_multimodal():
                logger.warning(
                    "Model marked multimodal but "
                    "rejected media. "
                    "Capability flag may be wrong.",
                )

            logger.warning(
                "_reasoning failed (%s). "
                "Stripped %d media block(s) from memory, retrying.",
                e,
                n_stripped,
            )
            msg = await super()._reasoning(tool_choice=tool_choice)
            if model_key:
                get_capability_cache().learn(
                    model_key,
                    "rejects_media",
                    True,
                )
        finally:
            if should_strip and self._uses_request_time_media_normalization():
                self._set_formatter_media_strip(False)
            # §4.4④：还原本轮写到真模型上的思考参数（跨轮不粘滞）
            try:
                if _thinking_restore is not None:
                    restore_thinking_shape(_thinking_restore)
            except Exception:
                pass
            # P2: Restore tool schema pruning
            if _pruned_schemas_orig is not None:
                try:
                    self.toolkit.get_json_schemas = _pruned_schemas_orig
                    logger.debug("[P2] Tool schema pruning restored")
                except Exception:
                    pass

        # --- Reasoning loop detection (safety net) ---
        try:
            from .utils.tool_call_guard import ReasoningLoopDetector
            if not hasattr(self, "_reasoning_loop_detector"):
                self._reasoning_loop_detector = ReasoningLoopDetector()

            # Extract reasoning content and tool names
            reasoning_text = ""
            tool_names = []
            if msg and hasattr(msg, "get_content_blocks"):
                for block in msg.get_content_blocks(["text", "thinking"]):
                    if hasattr(block, "text"):
                        reasoning_text += block.text
                    elif isinstance(block, dict):
                        reasoning_text += block.get("text", "")
                for block in msg.get_content_blocks("tool_use"):
                    if hasattr(block, "name"):
                        tool_names.append(block.name)
                    elif isinstance(block, dict):
                        tool_names.append(block.get("name", ""))

            detection = self._reasoning_loop_detector.check_and_detect(
                reasoning_text, tool_names,
            )
            self._observe_loop_reasoning(detection)
            self._observe_loop_stop_phrase(reasoning_text, tool_names)

            if detection == "force_exit":
                logger.warning(
                    "ReasoningLoopDetector: forcing text-only mode "
                    "after %d identical reasoning iterations",
                    self._reasoning_loop_detector._consecutive_same,
                )
                # Strip all tool_use blocks to force text-only exit
                if msg and hasattr(msg, "content") and isinstance(msg.content, list):
                    msg.content = [
                        b for b in msg.content
                        if not (isinstance(b, dict) and b.get("type") == "tool_use")
                        and not (hasattr(b, "__class__") and "ToolUse" in type(b).__name__)
                    ]
                # Inject a system hint to guide the model
                # 方案 D6「强制停止并汇报」：force_exit 已经剥掉 tool_use、
                # 把 tool_choice 锁成 none，本轮不可能再调工具。此时泛泛的
                # "换个方法"没有落点（没有方法可用），唯一正确的行为是把
                # 现状讲清楚交回用户 —— 所以提示词直接规定汇报四段式。
                hint = Msg(
                    "user",
                    "[系统提示] 检测到重复推理模式，本轮工具调用已被强制停止。"
                    "请立即停止调用工具，用一段面向用户的文字汇报，按以下四点："
                    "1) 已完成什么；2) 还没完成什么；3) 卡在哪一步、卡住的原因；"
                    "4) 需要用户决定什么或提供什么。不要重复之前已做过的操作。",
                    "user",
                )
                await self.memory.add(hint, marks=_MemoryMark.HINT)
                # Force text-only for the remaining loop
                tool_choice = "none"

            elif detection == "hint":
                hint = Msg(
                    "user",
                    "[系统提示] 检测到重复推理模式，请换一种方式回答，"
                    "或直接基于已有信息给出结论。",
                    "user",
                )
                await self.memory.add(hint, marks=_MemoryMark.HINT)

        except Exception:
            pass  # Never let loop detection break the main flow

        return await self._auto_continue_if_text_only(msg, tool_choice)

    # pylint: disable=too-many-branches
    async def _summarizing(self) -> Msg:
        """Override summarizing with proactive media filtering,
        passive fallback, and tool_use block filtering.

        1. Proactive layer: if the model does not support multimodal
           **or** the capability cache records ``rejects_media``,
           strip media blocks *before* calling the model.
        2. Passive layer: if the model call still fails with a
           bad-request / media error, strip remaining blocks and retry,
           then record the finding in the capability cache.
        3. If the model IS marked as multimodal but still errors on
           media, log a warning about possibly inaccurate capability flag.

        Some models (e.g. kimi-k2.5) generate tool_use blocks even when
        no tools are provided.  We set ``_in_summarizing`` so that
        ``print`` can strip tool_use blocks from streaming chunks.
        """
        # --- Proactive filtering layer ---
        should_strip = (
            not get_active_model_supports_multimodal()
            or self._model_rejects_media()
        )
        if should_strip:
            if self._uses_request_time_media_normalization():
                self._set_formatter_media_strip(True)
                logger.debug(
                    "Formatter will strip media from copied messages "
                    "before summarizing.",
                )
            else:
                n = self._proactive_strip_media_blocks()
                if n > 0:
                    logger.warning(
                        "Proactively stripped %d media block(s) - "
                        "model does not support multimodal.",
                        n,
                    )

        # --- Passive fallback layer ---
        self._in_summarizing = True
        try:
            try:
                msg = await super()._summarizing()
            except Exception as e:
                if not self._is_bad_request_or_media_error(e):
                    raise

                model_key = self._get_model_key()

                if self._uses_request_time_media_normalization():
                    if get_active_model_supports_multimodal():
                        logger.warning(
                            "Model marked multimodal but "
                            "rejected media. "
                            "Capability flag may be wrong.",
                        )
                    self._set_formatter_media_strip(True)
                    try:
                        logger.warning(
                            "_summarizing failed (%s). "
                            "Retrying with request-time media stripping.",
                            e,
                        )
                        msg = await super()._summarizing()
                        if model_key:
                            get_capability_cache().learn(
                                model_key,
                                "rejects_media",
                                True,
                            )
                    finally:
                        self._set_formatter_media_strip(False)
                else:
                    n_stripped = self._strip_media_blocks_from_memory()
                    if n_stripped == 0:
                        raise

                    if get_active_model_supports_multimodal():
                        logger.warning(
                            "Model marked multimodal but "
                            "rejected media. "
                            "Capability flag may be wrong.",
                        )

                    logger.warning(
                        "_summarizing failed (%s). "
                        "Stripped %d media block(s) from memory, retrying.",
                        e,
                        n_stripped,
                    )
                    msg = await super()._summarizing()
                    if model_key:
                        get_capability_cache().learn(
                            model_key,
                            "rejects_media",
                            True,
                        )
        finally:
            self._in_summarizing = False
            if should_strip and self._uses_request_time_media_normalization():
                self._set_formatter_media_strip(False)

        return self._strip_tool_use_from_msg(msg)

    async def print(
        self,
        msg: Msg,
        last: bool = True,
        speech: Any = None,
    ) -> None:
        """Filter tool_use blocks during _summarizing before they hit the
        message queue, preventing the frontend from briefly rendering
        phantom tool calls that will never be executed.

        On the *final* streaming event (``last=True``), append the
        round-end notice so users see it immediately instead of only
        after a page refresh.  Intermediate events that become empty
        after filtering are silently skipped to avoid blank UI flashes.
        """

        if not getattr(self, "_in_summarizing", False):
            return await super().print(msg, last, speech=speech)

        original = msg.content
        modified = False

        if isinstance(original, list):
            filtered = [
                b
                for b in original
                if not (isinstance(b, dict) and b.get("type") == "tool_use")
            ]
            if not filtered and not last:
                return
            if len(filtered) != len(original) or last:
                msg.content = filtered
                if last:
                    msg.content.append(
                        {"type": "text", "text": self._ROUND_END_NOTICE},
                    )
                modified = True
        elif isinstance(original, str) and last:
            msg.content = original + self._ROUND_END_NOTICE
            modified = True
        if modified:
            try:
                return await super().print(msg, last, speech=speech)
            finally:
                msg.content = original
        return await super().print(msg, last, speech=speech)

    _ROUND_END_NOTICE = (
        "\n\n---\n"
        "本轮调用已达最大次数，回复已终止，请继续输入。\n"
        "Maximum iterations reached for this round. "
        "Please send a new message to continue."
    )

    @staticmethod
    def _strip_tool_use_from_msg(msg: Msg) -> Msg:
        """Remove tool_use blocks from a message and append a user notice.

        When _summarizing is called without tools, some models still
        return tool_use blocks.  Those blocks can never be executed, so
        strip them and append a bilingual notice telling the user this
        round of calls has ended.
        """
        if isinstance(msg.content, str):
            msg.content += CoApisAgent._ROUND_END_NOTICE
            return msg

        filtered = [
            block
            for block in msg.content
            if not (
                isinstance(block, dict) and block.get("type") == "tool_use"
            )
        ]

        n_removed = len(msg.content) - len(filtered)
        if n_removed:
            logger.debug(
                "Stripped %d tool_use block(s) from _summarizing response",
                n_removed,
            )

        filtered.append(
            {"type": "text", "text": CoApisAgent._ROUND_END_NOTICE},
        )
        msg.content = filtered
        return msg

    @staticmethod
    def _is_bad_request_or_media_error(exc: Exception) -> bool:
        """Return True for 400-class or media-related model errors.

        Targets bad-request (400) errors because unsupported media
        content typically causes request validation failures.  Keyword
        matching provides an extra safety net for providers that use
        non-standard status codes.
        """
        status = getattr(exc, "status_code", None)
        if status == 400:
            return True

        error_str = str(exc).lower()
        keywords = [
            "image",
            "audio",
            "video",
            "vision",
            "multimodal",
            "image_url",
        ]
        return any(kw in error_str for kw in keywords)

    def _strip_media_blocks_from_memory(self) -> int:
        """Remove media blocks (image/audio/video) from all messages.

        Also strips media blocks nested inside ToolResultBlock outputs.
        Inserts placeholder text when stripping leaves content empty to
        avoid malformed API requests.

        Returns:
            Total number of media blocks removed.
        """
        media_types = self._MEDIA_BLOCK_TYPES
        total_stripped = 0

        for msg, _marks in self.memory.content:
            if not isinstance(msg.content, list):
                continue

            new_content = []
            stripped_this_message = 0
            for block in msg.content:
                if (
                    isinstance(block, dict)
                    and block.get("type") in media_types
                ):
                    total_stripped += 1
                    stripped_this_message += 1
                    continue

                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_result"
                    and isinstance(block.get("output"), list)
                ):
                    original_len = len(block["output"])
                    block["output"] = [
                        item
                        for item in block["output"]
                        if not (
                            isinstance(item, dict)
                            and item.get("type") in media_types
                        )
                    ]
                    stripped_count = original_len - len(block["output"])
                    total_stripped += stripped_count
                    stripped_this_message += stripped_count
                    if stripped_count > 0 and not block["output"]:
                        block["output"] = MEDIA_UNSUPPORTED_PLACEHOLDER

                new_content.append(block)

            if not new_content and stripped_this_message > 0:
                new_content.append(
                    {
                        "type": "text",
                        "text": MEDIA_UNSUPPORTED_PLACEHOLDER,
                    },
                )

            msg.content = new_content

        return total_stripped

    # pylint: disable=protected-access
    # ── 长任务计划骨架 ────────────────────────────────────────────
    _PLAN_SKELETON_HINT = (
        "<plan-skeleton>\n"
        "This request is multi-step. Before calling any tool, create the "
        "plan with the plan tool: one goal line, 3-6 ordered subtasks, each "
        "naming the concrete output it produces, plus the check that closes "
        "the task. Then work one subtask at a time and update its state as "
        "you finish it. Do not narrate steps you are not executing.\n"
        "</plan-skeleton>"
    )

    @staticmethod
    def _gate_text(msg: Msg | list[Msg] | None) -> str:
        """Plain text of the incoming message, for the rule-based gate."""
        if msg is None:
            return ""
        items = msg if isinstance(msg, list) else [msg]
        parts: list[str] = []
        for one in items:
            content = getattr(one, "content", None)
            if isinstance(content, str):
                parts.append(content)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        parts.append(str(block.get("text", "")))
                    elif isinstance(getattr(block, "text", None), str):
                        parts.append(block.text)
        return "\n".join(parts).strip()

    # ── v19 P1-1：判官异步预判（拍板 D3：主链允许"异步预判"）──────────
    # 现状（dev 台账实测）：判档 avg 2841ms/max 8852ms、技能岗 avg 5321ms/
    # max 12820ms，两处**串行** await → 用户干等的前摇 = 两判之和（8.1s 量级）。
    # 改法：reply 一进来就把两判**并行发起**，与本轮本来就要做的前置工作
    # （记忆语义检索、系统提示构建、钩子）重叠；消费处只 await 已经跑着的
    # future。前摇从"两判之和"降为"两判较大者 − 前置工作时间"。
    # 代价（D3 明说）：极短请求也会用掉一次判官额度 → 关键词命中即取消技能
    # 预判（`_cancel_prefetch`），判档判出 simple 且关键词已命中则跳过技能判官。
    def _observe_loop_reasoning(self, detection: str) -> None:
        """循环闸·思考环观察：把现成停滞/震荡判定归因成闸码并计数。"""
        chain = getattr(self, "_loop_gate_chain", None)
        if chain is None:
            return
        try:
            marker = {
                "force_exit": "[FORCE-EXIT]",
                "force_text_only": "[LOOP-STAGNANT]",
            }.get(str(detection), "")
            if marker:
                chain.observe_reasoning(marker)
        except Exception:  # pragma: no cover
            logger.debug("loop-gates observe_reasoning failed", exc_info=True)

    def _observe_loop_stop_phrase(self, reasoning_text: str,
                                  tool_names: list) -> None:
        """循环闸·停止句观察（默认关）：自称完成却继续调写操作。"""
        chain = getattr(self, "_loop_gate_chain", None)
        if chain is None:
            return
        try:
            for name in tool_names or []:
                chain.observe_stop_phrase(reasoning_text, tool_name=str(name))
        except Exception:  # pragma: no cover
            logger.debug("loop-gates observe_stop_phrase failed", exc_info=True)

    def _reset_loop_gates(self) -> None:
        """新回合复位观察链：先补记，再开新轮，并刷新会话身份。"""
        chain = getattr(self, "_loop_gate_chain", None)
        if chain is None:
            return
        try:
            chain.flush()
            chain.new_round()
            ctx = getattr(self, "_request_context", None) or {}
            chain.session_id = str(ctx.get("session_id", "") or "")
            chain.chat_id = str(ctx.get("chat_id", "") or "")
            chain.user_id = str(ctx.get("user_id", "") or "")
            chain.agent_id = str(ctx.get("agent_id", "") or "")
        except Exception:  # pragma: no cover
            logger.debug("loop-gates reset failed", exc_info=True)

    def _start_judge_prefetch(self, msg: Msg | list[Msg] | None, query: str) -> None:
        """并行发起判档与技能决策模型，结果挂在 self 上供消费处取。"""
        self._prefetch_tasks = {}
        self._prefetch_wait_ms = {}
        self._prefetch_plan_level = None
        try:
            hub = self._decision_hub()
        except Exception:  # 预判是加分项，中枢读不到就当没这功能
            return
        if not getattr(hub, "enabled", False):
            return
        gate_text = self._prepare_plan_gate(msg)
        if gate_text is not None:
            self._spawn_prefetch(
                "plan_gate", self._classify_plan_level(gate_text),
            )
        if query and hub.post_enabled("skill_trigger"):
            self._spawn_prefetch(
                "skill_trigger",
                self._prefetch_skill_names(query),
            )

    def _spawn_prefetch(self, key: str, coro: Any) -> None:
        """后台任务要有强引用：事件循环只存弱引用，没人持有的任务会被 GC。"""
        task = asyncio.create_task(coro)
        _PREFETCH_TASKS.add(task)
        task.add_done_callback(_PREFETCH_TASKS.discard)
        if not isinstance(getattr(self, "_prefetch_tasks", None), dict):
            self._prefetch_tasks = {}
        self._prefetch_tasks[key] = task

    def _cancel_prefetch(self, key: str, why: str = "") -> None:
        """关键词层已命中 → 技能决策模型不必再判，取消以省一次决策模型往返。"""
        tasks = getattr(self, "_prefetch_tasks", None)
        task = (tasks or {}).get(key) if isinstance(tasks, dict) else None
        if task is not None and not task.done():
            task.cancel()
            if why:
                logger.info("[Prefetch] 取消 %s 预判：%s", key, why)
        if isinstance(tasks, dict):
            tasks.pop(key, None)

    async def _await_prefetch(self, key: str, fallback: Any) -> Any:
        """消费预判结果：已跑完几乎零前摇；没跑完就在网关软阈内等它。

        ``fallback`` 是"没有预判可用时该怎么判"的协程工厂——预判缺失或
        预判自身出问题时**原路补判**，绝不因为加了预判而少判一次。
        """
        task = (getattr(self, "_prefetch_tasks", None) or {}).get(key)
        if task is None:
            return await fallback()
        started = time.perf_counter()
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            raise
        except Exception:  # 预判自身出问题 → 原路补判
            logger.debug("[Prefetch] %s 预判失败，改走同步判断", key, exc_info=True)
            return await fallback()
        self._prefetch_wait_ms = getattr(self, "_prefetch_wait_ms", None)
        if not isinstance(self._prefetch_wait_ms, dict):
            self._prefetch_wait_ms = {}
        self._prefetch_wait_ms[key] = int((time.perf_counter() - started) * 1000)
        logger.info(
            "[Prefetch] %s 预判到手（等待 %dms）",
            key, self._prefetch_wait_ms[key],
        )
        return result

    async def _prefetch_skill_names(self, query: str) -> list[str]:
        """技能预判：候选集与 Phase2 同口径（场景声明优先，无场景退全池）。"""
        restrict = list(getattr(self._skill_selector, "scene_skills", []) or [])
        return await self._llm_classify_skills(
            query, restrict_names=restrict or None,
        )

    def _note_turn_tool_call(self, tool_name: str) -> None:
        """记下本轮真正执行过的工具，供边跑边补计划回填进度。

        只记名字、只留前 8 个：这里要的是「已经走到第几步」，不是执行细节。
        """
        calls = getattr(self, "_turn_tool_calls", None)
        if not isinstance(calls, list):
            calls = self._turn_tool_calls = []
        if len(calls) < 8:
            calls.append(tool_name or "unknown")
        # v21-C 决策 D2：「这一轮到底有没有在做计划的事」只有这里知道。
        # 生命周期层用它定归属，不再拿「消息里有没有 tool_use」当尺子 ——
        # 那把尺子会把上一轮的计划卡片复制进新轮次。
        if tool_name in _PLAN_TOUCH_TOOLS:
            from ..plan.lifecycle import claim_plan_for_turn, mark_plan_turn_touched

            claim_plan_for_turn(
                getattr(self, "plan_notebook", None),
                getattr(getattr(self, "plan_notebook", None), "current_plan", None),
                getattr(self, "_qp_plan_turn", None),
            )
            mark_plan_turn_touched(getattr(self, "plan_notebook", None))

    async def _compose_front_plan(self, goal: str) -> bool:
        """动手前先立计划（v21-C 决策 D1）。True = 计划已建好，不必再催模型。

        旧路径是「工具回放」：卡片由本轮调过哪些计划工具反推出来，所以会迟到、
        会串台（实测会话 92a185e7：用户问「今天有哪些热点」，卡片标题却是上一轮
        的「排查服务器负载高」）。这里改成进入推理循环**之前**先让模型给出阶段
        清单，直接建进 notebook，卡片当场出现，模型照常打勾收口。

        规划岗位关闭、超时、解析不出步骤时返回 False，调用方退回原来的骨架提示
        路径 —— 前置规划是增强项，绝不允许挡住回答。
        """
        notebook = getattr(self, "plan_notebook", None)
        if notebook is None or not (goal or "").strip():
            return False
        try:
            from datetime import datetime

            from coapis.compat.plan import SubTask  # as2: 2.x 无 agentscope.plan

            from ..plan.compose import (
                compose_plan_steps,
                plan_expected_outcome,
                steps_to_plan_inputs,
            )

            # chat_model: 决策模型槽位没配时，用当前会话的主模型写计划。
            # 计划是功能，判官是增强项——增强项缺席不能把功能关掉。
            steps = await compose_plan_steps(
                goal,
                scope=self._decision_scope(),
                chat_model=getattr(self, "model", None),
            )
            if not steps:
                return False
            name, subtasks = steps_to_plan_inputs(steps, goal)
            now = datetime.now().isoformat(timespec="seconds")
            await notebook.create_plan(
                name=name[:40],
                description=goal[:300],
                expected_outcome=plan_expected_outcome(steps) or goal[:300],
                subtasks=[
                    SubTask(
                        name=item["name"],
                        description=item["description"],
                        expected_outcome=item["expected_outcome"],
                        # A（2026-11-28 用户拍板）：第一步立即 in_progress。
                        # 否则计划建好到第一次 finish_subtask 之间全是灰点，
                        # 用户误读为"只有清单、不会推进"。hint 层对
                        # in_progress 的文案是"继续执行/别等确认"，无副作用。
                        state=("in_progress" if idx == 0 else "todo"),
                        created_at=now,
                    )
                    for idx, item in enumerate(subtasks)
                ],
            )
        except Exception:  # noqa: BLE001 - 前置规划失败绝不能挡住回答
            logger.warning("[PlanCompose] 前置规划未建成，退回骨架提示", exc_info=True)
            return False

        from ..plan.lifecycle import claim_plan_for_turn, mark_plan_turn_touched

        claim_plan_for_turn(
            notebook,
            getattr(notebook, "current_plan", None),
            getattr(self, "_qp_plan_turn", None),
        )
        mark_plan_turn_touched(notebook)
        logger.info(
            "[PlanCompose] 前置计划已建好 %d 步：%s",
            len(subtasks),
            "、".join(item["name"] for item in subtasks[:6]),
        )
        return True

    async def _maybe_backfill_plan(self) -> None:
        """边跑边补：已动手两步以上却还没立计划，就把干过的活回填成计划。

        A 让模型动手前先立计划，但那只是指令——模型可能直接开查（实测
        2026-11-23：工具已下发 262 轮、plan_tool_calls=0，用户全程看不到进度，
        已完成的步骤也没法打勾）。所以每个推理步骤都检查一次：补建计划并
        把执行过的工具标成已完成步骤，面板当场出现，模型随后照常打勾收口。

        子任务里带 done 与 in_progress，因此 hints 走 when_a_subtask_in_progress
        而不是 at_the_beginning_after_mutation，不会反过来叫模型「等用户确认」。
        """
        if getattr(self, "_plan_backfilled", False):
            return
        notebook = getattr(self, "plan_notebook", None)
        if notebook is None:
            return
        # PlanNotebook 上的属性叫 current_plan（实测容器内 dir），
        # 用 getattr(notebook, "plan") 会恒为 None、守卫形同虚设。
        if getattr(notebook, "current_plan", None) is not None:
            return
        calls = list(getattr(self, "_turn_tool_calls", []) or [])
        if len(calls) < 2:
            return
        goal = (getattr(self, "_hub_goal", "") or "").strip()
        if not goal:
            return
        # 本轮只补一次，失败也不重试，避免每步都往台账里砸。
        self._plan_backfilled = True

        from datetime import datetime as _dt

        from coapis.compat.plan import SubTask  # as2: 2.x 无 agentscope.plan

        from .plan_gate import tool_action_cn

        from ..plan.naming import derive_goal_phrase

        now = _dt.now().isoformat(timespec="seconds")

        # 方案 A（2026-12-09）：用 LLM 从用户问题生成语义化步骤名，
        # 替代硬编码模板。失败/超时则退回模板路径（保底不依赖决策模型）。
        llm_subtask_items = []
        try:
            from ..plan.compose import (
                BACKFILL_COMPOSE_TIMEOUT_SECONDS,
                compose_plan_steps,
                steps_to_plan_inputs,
            )

            raw_steps = await asyncio.wait_for(
                compose_plan_steps(
                    goal,
                    scope=self._decision_scope(),
                    chat_model=getattr(self, "model", None),
                ),
                timeout=BACKFILL_COMPOSE_TIMEOUT_SECONDS,
            )
            if raw_steps:
                _, llm_subtask_items = steps_to_plan_inputs(raw_steps, goal)
                logger.info(
                    "[PlanBackfill] LLM 生成 %d 步语义名：%s",
                    len(llm_subtask_items),
                    "、".join(item["name"] for item in llm_subtask_items[:6]),
                )
        except Exception:  # noqa: BLE001
            logger.debug("[PlanBackfill] LLM 步骤命名失败，退回模板", exc_info=True)
            llm_subtask_items = []

        if llm_subtask_items:
            # LLM 成功：用生成的 name/expected_outcome，description 保留"已执行"语义
            subtasks = [
                SubTask(
                    name=item["name"],
                    description="已执行：%s" % item["name"],
                    expected_outcome=item["expected_outcome"],
                    created_at=now,
                    state="done",
                    outcome="已执行",
                )
                for item in llm_subtask_items
            ]
        else:
            # 保底路径：退回模板（决策模型 100% 不可用时功能仍成立）。
            # 名称同样"按照用户的问题"拟定（2026-12-10 用户要求）：
            # - 未映射工具不漏英文工具名（否则用户看到 task_cmd 这种天书）；
            # - expected_outcome 挂用户问题短语，清洗层 clean_subtask_names 会把
            #   工具味名字改写成"和问题相关"的句子，而不是通用的"拿到该步骤的结果"。
            #   该句刻意不含工具词、且 phrase 截到 12 字——否则整句被 _is_bad_name
            #   判坏或被截断，退化成"第 N 步"。
            goal_phrase = derive_goal_phrase(goal, max_len=12)
            subtasks = []
            for idx, name in enumerate(calls, 1):
                action = tool_action_cn(name)
                if action == name:  # 未映射：别把英文工具名端给用户
                    action = "处理"
                subtasks.append(
                    SubTask(
                        name=action,
                        description="已执行：%s" % action,
                        expected_outcome=(
                            "为「%s」拿到第%d步的结果" % (goal_phrase, idx)
                            if goal_phrase
                            else "拿到该步骤的结果"
                        ),
                        created_at=now,
                        state="done",
                        outcome="已执行",
                    )
                )

        subtasks.append(
            SubTask(
                name="汇总结果并回答",
                description="把已取得的结果整理成对用户可用的回答",
                expected_outcome="给出完整回答",
                created_at=now,
                state="in_progress",
                outcome="",
            ),
        )
        try:
            await notebook.create_plan(
                name=goal[:40],
                description=goal[:300],
                expected_outcome=goal[:300],
                subtasks=subtasks,
            )
        except Exception:
            logger.warning("auto plan backfill failed", exc_info=True)
            return
        logger.info(
            "auto plan backfilled: %d done steps + 1 收尾", len(calls),
        )


    async def _closeout_plan_progress(self) -> None:
        """轮末兜底（2026-11-28 用户拍板 B 方案）。

        前置计划会把第一步自动置 in_progress，但模型只有一半几率真去
        调 finish_subtask；没有这个兜底，轮次结束时卡片永远停在"进行
        中"，用户看到的是"活儿干了、勾没打上"的幽灵卡。

        保守规则（宁可少勾不可错勾）：
        - 没有当前计划、或本轮没有**真实执行**类工具（纯问答）→ 不动；
        - 每轮最多勾一步：把最前面那条 todo/in_progress 标为 done，并在
          outcome 写明系统收口——用户鼠标悬停在卡片上时，"结果"一行能
          看清这勾是模型自己打的还是系统兜的。模型随后若真调了
          finish_subtask，模型自己写的结果文本会覆盖这条占位。
        - finish_plan 仍归模型，所有步骤齐了也不替它收尾。

        时序：在 reply() 返回前调用；runner 其后才算 turn_plan_snapshot，
        卡片内快照与实时面板因此都能看到补勾。
        """
        try:
            from datetime import datetime

            if getattr(self, "_plan_closeout_done", False):
                return
            self._plan_closeout_done = True
            # 记账/只读类计划工具不算"真干了活"：补勾只认真实执行。
            _non_exec = _IDEMPOTENT_BOOKKEEPING_TOOLS | {
                "finish_plan", "view_subtasks", "revise_current_plan",
            }
            calls = [
                c for c in (getattr(self, "_turn_tool_calls", None) or [])
                if c and c not in _non_exec
            ]
            if not calls:
                return
            notebook = getattr(self, "plan_notebook", None)
            from ..plan.lifecycle import current_plan_for_turn

            plan = current_plan_for_turn(notebook) if notebook else None
            if plan is None or not getattr(plan, "subtasks", None):
                return
            subtasks = plan.subtasks
            target_idx = next(
                (
                    i for i, st in enumerate(subtasks)
                    if getattr(st, "state", "") in ("todo", "in_progress")
                ),
                None,
            )
            if target_idx is None:
                return
            target = subtasks[target_idx]
            outcome = (
                f"已完成（系统收口自动核对：本轮执行了 {len(calls)} 次真实工具动作）"
            )
            # 2026-12-08 进度卡收尾修复：直写 target.state/.outcome 会绕过
            # notebook._trigger_plan_change_hooks()，runner._on_plan_change
            # 不触发 → 不落盘不广播 → 前端进度条停在上一次落盘的旧状态。
            # 改走 notebook 正规方法：每次变更都触发 hooks → 落盘 + 广播。
            closed_via_notebook = False
            finish = getattr(notebook, "finish_subtask", None)
            if callable(finish):
                try:
                    await finish(target_idx, outcome)
                    closed_via_notebook = True
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "plan closeout: finish_subtask(%d) failed (%s); "
                        "falling back to direct write",
                        target_idx,
                        exc,
                    )
            if not closed_via_notebook:
                target.state = "done"
                target.outcome = outcome
                target.finished_at = (
                    datetime.now().isoformat(timespec="seconds")
                )
            logger.info(
                "plan closeout: step '%s' auto-marked done (turn calls=%d)",
                str(getattr(target, "name", ""))[:60],
                len(calls),
            )
        except Exception:  # pragma: no cover
            logger.warning("plan closeout backfill failed", exc_info=True)

    def _prepare_plan_gate(self, msg: Msg | list[Msg] | None) -> str | None:
        """判档前置：算出要判的文本 + 本轮工具闸记账清零。

        返回 ``None`` 表示本轮不判档（无计划工具 / 已有活动计划 / 无文本）。
        副作用与预判同一路：``_hub_goal`` 与工具闸记账必须在判断发起前就位，
        否则验收岗与工具闸拿不到本轮目标。
        """
        notebook = getattr(self, "plan_notebook", None)
        if notebook is not None:
            # 每轮重置「建议先立计划」标记：只在规则判档判为多步时点亮。
            notebook._plan_auto_hint = False

        text = self._gate_text(msg)
        # 任务意图锚点每轮都刷（2026-12-12 批次1）：旧实现在「已有活动计划」
        # 时直接 return，用户中途纠正永远到不了 _hub_goal，验收岗一直拿
        # 第一轮旧目标干活。现在锚点每轮刷新并同步 _hub_goal（目标+验收口径
        # +纠正记录），但返回值语义不变（None = 不注入计划骨架）。
        goal_text = self._refresh_intent_anchor(text)
        if notebook is None or getattr(notebook, "plan", None) is not None:
            return None
        if not text:
            return None
        # 事中改道与验收都拿它当「用户要的东西」（v14 §3.4/§3.5）；
        # 锚点不可用时退回旧行为：直接用本轮原话。
        self._hub_goal = goal_text or text
        # 本轮工具闸记账清零：每轮独立预算，判断本身不能变成循环（v14 §4.4④）
        self._hub_tool_calls = []
        return text

    def _refresh_intent_anchor(self, text: str) -> str | None:
        """维护任务意图锚点：首见即建，续轮叠加纠正。

        返回刷新后的目标文本（供 ``_hub_goal`` 消费）；锚点不可用时
        返回 ``None``，调用方退回旧行为（用当前消息原话）——纯规则层
        零模型调用，决策模型 100% 不可用时链路照样成立。
        """
        text = (text or "").strip()
        if not text:
            return None
        try:
            from coapis.plan.anchor import IntentAnchor

            # 幂等：_prepare_plan_gate 每轮会被预判+发起调用两次，
            # 同一文本重复刷新会把 turn_count 记重、纠正条目记两遍。
            if getattr(self, "_anchor_refresh_text", None) != text:
                anchor = getattr(self, "_intent_anchor", None)
                if anchor is None:
                    anchor = IntentAnchor.new(text)
                    self._intent_anchor = anchor
                else:
                    anchor.refresh(text)
                self._anchor_refresh_text = text
            anchor = getattr(self, "_intent_anchor", None)
            if anchor is not None and anchor.goal:
                self._hub_goal = anchor.as_goal_text()
                return anchor.as_goal_text()
        except Exception:
            logger.warning("intent anchor refresh failed", exc_info=True)
        return None

    async def _classify_plan_level(self, text: str) -> str:
        """判档一次（判则技能随工作区走，必须走 classify_smart）。"""
        from .plan_gate import ComplexityClassifier

        hub = self._decision_hub()
        classifier = getattr(self, "_complexity_classifier", None)
        if classifier is None:
            classifier = ComplexityClassifier(
                judge_enabled=(
                    hub.enabled and hub.post_enabled("plan_gate")
                ),
                # 中枢说了算：推理型模型 1.5s 出不完思考，判官必败。
                judge_timeout=float(hub.llm_timeout_ms) / 1000.0,
                judge_max_tokens=int(hub.llm_max_tokens),
            )
            self._complexity_classifier = classifier
        classifier.set_ledger_scope(self._decision_scope())
        # 判则技能跟着工作区走（v14 §4.5）：判档 prompt 里的判则 =
        # 内置判则 + 本工作区的判则技能，用户定制判则不需要改代码。
        classifier.set_skills_dir(
            str(Path(str(getattr(self, "_workspace_dir", "") or "")) / "skills"),
        )
        # 必须走 classify_smart：同步 classify() 不认 judge_enabled，
        # 判级模型永远不会被咨询（v13 D1 的"跟随会话激活模型"落空）。
        return await classifier.classify_smart(text)

    async def _maybe_arm_plan(self, msg: Msg | list[Msg] | None) -> None:
        """Hand a multi-step task its skeleton before the loop starts.

        Why: the complexity classifier was calibrated (20 cases, 80%
        agreement) and never consumed - a ghost module.  A multi-step task
        that is never written down runs as a stream of ad-hoc tool calls;
        once compaction rolls the early turns away the agent cannot say
        which subtasks are done, so the run drifts or repeats work.

        Cost: the rule layer is free.  The judge model is consulted only for
        the boundary band (rule layer said MEDIUM) and its timeout is clamped
        to 1.5s, so the reply path never pays more than that.  The judge
        reuses the session's active model (定稿v13 D1/D2) and only ever
        escalates MEDIUM -> COMPLEX; it never lowers a level.
        Kill switch: COAPIS_DECISION_ENABLED=false, or per-post
        COAPIS_DECISION_PLAN_GATE_ENABLED=false.
        Only when the plan tools are registered and no plan is active.  This
        injects the skeleton; the agent writes the plan itself.

        副作用：每轮开头重置「本轮工具记账」与「本轮是否已回填计划」，
        让 ``_maybe_backfill_plan`` 的守卫按轮生效，不会拿上一轮的记录开跑。
        """
        self._turn_tool_calls: list[str] = []
        self._plan_backfilled = False
        self._plan_closeout_done = False
        # v21-C 决策 D2：给本轮发一个递增的轮次号，交给计划生命周期层判
        # 「本轮动没动过计划」。不用台账里的 turn —— 实测它可能恒为 0，
        # 那样上一轮的打点会永远等于当前轮，卡片又会串台。
        self._qp_plan_turn = int(getattr(self, "_qp_plan_turn", 0)) + 1
        from ..plan.lifecycle import (
            adopt_resumed_plan,
            mark_plan_turn_now,
        )

        mark_plan_turn_now(getattr(self, "plan_notebook", None), self._qp_plan_turn)
        # 上一轮合法续跑（确认 / 继续）的计划在这里认领到本轮；新话题的计划
        # runner 已拦在门外。没盖章的计划碰不到授权域，也碰不到自动收口。
        adopt_resumed_plan(
            getattr(self, "plan_notebook", None),
            getattr(self, "_qp_plan_turn", None),
        )
        text = self._prepare_plan_gate(msg)
        if text is None:
            return
        try:
            from .plan_gate import COMPLEX

            hub = self._decision_hub()
            # v21 F2: 岗位开关只关「请判官精判」，不关零成本的规则判档。
            # 旧实现把两件事绑死：岗位一关 → 不判档 → 不注入骨架提示 →
            # 计划链在默认配置下整体静默（实测 1806 轮对话 create_plan 0 次）。
            # 判官是否参与由 _classify_plan_level 里的 judge_enabled 单独把关。
            if not hub.enabled:
                # 中枢总闸只该决定「要不要请判官 / 要不要记账」，不该连坐
                # 零成本的规则判档：实测 dev hub.enabled=False 时这里直接
                # return，计划骨架提示永不注入，计划只能靠模型自愿发起。
                # 判官参与与否由 _classify_plan_level 的 judge_enabled 把关。
                logger.debug(
                    "Plan gate: hub.enabled=False → 不请决策模型，规则判档继续",
                )

            # v19 P1-1：优先吃 reply 开头就发起的预判，干等的时长挪到前置工作里
            level = await self._await_prefetch(
                "plan_gate", lambda: self._classify_plan_level(text),
            )
        except Exception:  # the gate must never break a reply
            logger.debug("Plan gate skipped", exc_info=True)
            return
        self._prefetch_plan_level = level
        if level != COMPLEX:
            return
        # v21 F3: 规则判档认定是多步任务后，把「先立计划」的提示挂上每轮注入。
        # 不锁工具闸（锁了会把「模型自主判断不需要计划」的轮次直接卡死），
        # 只给持续提示——对齐上游 DefaultPlanToHint 的注入方式，但触发条件
        # 收窄到规则层判为 COMPLEX 的轮次，简单问答不受打扰。
        notebook = getattr(self, "plan_notebook", None)
        if notebook is not None:
            notebook._plan_auto_hint = True

        # v21-C 决策 D1：动手前先立计划。判档认定为多步任务后、进入推理循环
        # **之前**，先让模型给出「这题分几步做完」并直接建进 notebook —— 卡片
        # 当场出现，模型照着推进打勾。规划失败（岗位关/超时/解析不出）才退回
        # 下面那条老路，由模型自己 create_plan，行为与改动前一致。
        # 取不到这个方法（桩对象、子类）时也必须退回老路 —— 增强项不许挡住回答。
        compose = getattr(self, "_compose_front_plan", None)
        if compose is not None and await compose(text):
            logger.info(
                "Front plan composed before reasoning (%d chars); skeleton hint skipped.",
                len(text),
            )
            return

        await self.memory.add(
            Msg("user", self._PLAN_SKELETON_HINT, "user"),
            marks=_MemoryMark.HINT,
        )
        logger.info(
            "Plan skeleton armed for a multi-step task (%d chars).",
            len(text),
        )

    async def _compress_memory_if_needed(self) -> None:
        """Record that compaction is due; do not run it here (拍板 D).

        Upstream calls this at the top of every reasoning iteration, so every
        compaction lands between the user's message and the answer.  The
        threshold decision stays upstream -- this only moves *when* it runs:
        ``schedule_background_compaction`` calls the upstream implementation
        after the reply, and the gate's own budget logic is untouched.

        A turn that arrives while a compaction is still running is answered on
        the uncompressed history (拍板 D4); the gate's pruning keeps that
        request inside the window, which is the cheaper failure.
        """
        self._compaction_due = True

    async def reply(
        self,
        msg: Msg | list[Msg] | None = None,
        structured_model: Type[BaseModel] | None = None,
    ) -> Msg:
        """Override reply to process file blocks and handle commands.

        Args:
            msg: Input message(s) from user
            structured_model: Optional pydantic model for structured output

        Returns:
            Response message
        """
        import time as _time
        self._reply_started_at = _time.time()
        # 判断中枢：轮次号 +1 —— 判官的单轮 LLM 预算按轮清账（v14 §4.3⑤）
        self._hub_turn_clock_hook(self)
        self._reply_finished_at = None
        # 事中改道（v14 §3.4）：本轮第几次动作的计数器，环1 按它决定节奏
        self._hub_iters = 0

        # Set workspace_dir and recent_max_bytes in context for tool functions
        from ..config.context import (
            set_current_workspace_dir,
            set_current_recent_max_bytes,
            set_current_shell_command_timeout,
        )

        # 目录引用优先：用户在聊天里选了目录作为引用时，工作目录必须是该
        # 目录，否则这里会把 runner 设好的目录冲回 agent 的 workspace，
        # 相对路径就落不回被引用的目录。
        from ..config.context import get_current_folder_ref

        set_current_workspace_dir(get_current_folder_ref() or self._workspace_dir)
        light_ctx = self._agent_config.running.light_context_config
        pruning_config = light_ctx.tool_result_pruning_config
        set_current_recent_max_bytes(
            pruning_config.pruning_recent_msg_max_bytes,
        )
        set_current_shell_command_timeout(
            self._agent_config.running.shell_command_timeout,
        )

        # ── Hook: PRE_DISPATCH ──
        try:
            _hook_msg = msg[-1] if isinstance(msg, list) and msg else msg
            _hook_text = (
                _hook_msg.get_text_content() or ""
                if _hook_msg is not None
                and hasattr(_hook_msg, "get_text_content")
                else ""
            )
            await self._run_hook(HookPhase.PRE_DISPATCH, {
                "agent_id": self._agent_config.id,
                "user_id": self._request_context.get("user_id"),
                "message": _hook_text,
            })
        except Exception:
            logger.debug("PRE_DISPATCH hook failed", exc_info=True)

        # Process file and media blocks in messages
        if msg is not None:
            await process_file_and_media_blocks_in_message(msg)

        # DEBUG: log msg content after media processing
        _debug_last = msg[-1] if isinstance(msg, list) else msg
        if is_msg(_debug_last):
            logger.info(
                "[DEBUG] CoApisAgent.reply after media processing: "
                "role=%s, content=%s, text=%s",
                _debug_last.role,
                str(_debug_last.content)[:200],
                repr(_debug_last.get_text_content()[:100]),
            )

        # Check if message is a system command
        last_msg = msg[-1] if isinstance(msg, list) else msg
        query = (
            last_msg.get_text_content() if is_msg(last_msg) else None
        )

        if self.command_handler.is_command(query):
            logger.info(f"Received command: {query}")
            msg = await self.command_handler.handle_command(query)
            await self.print(msg)
            return msg

        # v19 P1-1（拍板 D3）：判官预判在这里**并行发起**。判档 avg 2.8s、
        # 技能岗 avg 5.3s，原先两处串行 await，用户干等 8s 量级；现在两判同时
        # 开跑，与下面本来就要做的记忆语义检索、系统提示构建、钩子重叠，
        # 消费处（判档/技能 Phase2）只 await 已经跑着的 future。
        self._start_judge_prefetch(msg, query or "")

        # Normal message processing
        logger.info("CoApisAgent.reply: max_iters=%s", self.max_iters)

        # 长任务先给骨架：多步任务不落成计划，就会跑成一路顺手的工具调用；
        # 早期轮次被压缩后连"做到哪了"都说不清。判级纯规则（零模型调用），
        # 只在没有活动计划时注入一次，计划由智能体自己用计划工具写。
        await self._maybe_arm_plan(msg)

        # Reset reasoning loop detector for new turn
        if hasattr(self, "_reasoning_loop_detector"):
            self._reasoning_loop_detector.reset()
        self._reset_loop_gates()

        # P0: Initialize ProgressTracker for this turn
        try:
            from .utils.progress_tracker import ProgressTracker, ProgressTrackerConfig
            pt_cfg = ProgressTrackerConfig(enabled=False)  # Disabled: progress summary interferes with user experience
            if not hasattr(self, "_progress_tracker"):
                self._progress_tracker = ProgressTracker(pt_cfg)
            self._progress_tracker.reset()
        except Exception:
            pass

        # P1: Initialize QueryAnalyzer (lazy)
        try:
            from .utils.query_analyzer import QueryAnalyzer
            if not hasattr(self, "_query_analyzer"):
                self._query_analyzer = QueryAnalyzer(enabled=False)  # 关闭工具裁剪机制
        except Exception:
            pass

        # Intent-based skill loading: load on-demand skills matching user message
        if query:
            await self._load_on_demand_skills(query)

        # v19 P1-1 遥测（验收标准 6：前摇 ms 可核对）：消费预判时**实际干等**
        # 的毫秒。规则快判应为 0；判官真判由网关软阈封顶（判档 4s/技能 6s）。
        _waits = getattr(self, "_prefetch_wait_ms", None) or {}
        if _waits:
            self._preroll_ms = max(int(v) for v in _waits.values())
            logger.info(
                "[Prefetch] 本轮前摇(ms) %s · 峰值 %dms（两判并行发起，"
                "消费处只等已经跑着的 future）",
                _waits, self._preroll_ms,
            )

        # ── Hook: POST_DISPATCH ──
        try:
            await self._run_hook(HookPhase.POST_DISPATCH, {
                "agent_id": self._agent_config.id,
                "user_id": self._request_context.get("user_id"),
                "message": query,
            })
        except Exception:
            pass

        # P5: Store current query for _build_sys_prompt experience filtering
        self._current_query = query or ""

        # ── Semantic search: pre-fetch long-term memories ──
        semantic_memories: list[str] = []
        if query and self.memory_manager is not None:
            _sq = _search_query_for(query)
            if _sq != query:
                logger.info(
                    "[MemorySearch] query rewritten: %r -> %r",
                    query[:60], _sq[:60],
                )
            semantic_memories = await self._async_reme_search(_sq)
        # Store for _build_sys_prompt to consume
        self._pre_fetched_memories = semantic_memories

        # 经验块和长期记忆块都在 _build_sys_prompt 里拼装，而它此前只在
        # runner 的 rebuild_sys_prompt()（发生在 reply() 之前）跑过一次：
        # 那时 _current_query 还是上一轮的值、_pre_fetched_memories 还是空的，
        # 于是"问什么注入什么"实际对的是上一轮问题，首轮干脆不筛。
        # 拿到本轮问题后立即重建一次，让注入内容对得上当前这一轮。
        try:
            self._sys_prompt = self._build_sys_prompt()
        except Exception:
            logger.exception(
                "[Memory] 本轮系统提示重建失败，沿用上一版本（不阻断回答）")

        # ── Hook: PRE_BUILD ──
        try:
            await self._run_hook(HookPhase.PRE_BUILD, {
                "agent_id": self._agent_config.id,
                "user_id": self._request_context.get("user_id"),
                "message": query,
                "tools": [name for name in getattr(self.toolkit, '_tool_functions', {}).keys()],
            })
        except Exception:
            pass

        request_context = getattr(self, "_request_context", {}) or {}
        channel_name = request_context.get("channel", "console")
        workspace_dir = Path(self._workspace_dir or WORKING_DIR)

        # Check if this is a global agent (skip auto-assist for global agents)
        is_global = getattr(self._agent_config, 'is_global', False)

        # DEBUG: log msg and memory before super().reply
        _debug_last = msg[-1] if isinstance(msg, list) else msg
        if is_msg(_debug_last):
            logger.info(
                "[DEBUG] CoApisAgent.reply before super().reply: "
                "query=%r, last_msg.role=%s, last_msg.content=%s",
                self._current_query,
                _debug_last.role,
                str(_debug_last.content)[:200],
            )
        logger.info(
            "[DEBUG] CoApisAgent.reply memory size before super().reply: %s",
            len(self.memory.content) if self.memory else 0,
        )

        # ── Hook: POST_BUILD ──
        try:
            await self._run_hook(HookPhase.POST_BUILD, {
                "agent_id": self._agent_config.id,
                "user_id": self._request_context.get("user_id"),
                "message": query,
            })
        except Exception:
            pass

        # ── Hook: PRE_EXECUTE ──
        try:
            await self._run_hook(HookPhase.PRE_EXECUTE, {
                "agent_id": self._agent_config.id,
                "user_id": self._request_context.get("user_id"),
                "message": query,
            })
        except Exception:
            pass

        with apply_skill_config_env_overrides(workspace_dir, channel_name):
            response = await super().reply(
                msg=msg,
                structured_model=structured_model,
            )

        # ── Hook: POST_EXECUTE ──
        try:
            await self._run_hook(HookPhase.POST_EXECUTE, {
                "agent_id": self._agent_config.id,
                "user_id": self._request_context.get("user_id"),
                "message": query,
                "response": response.get_text_content() if response else None,
                # Scene evolution needs the scene identity; the hook registry
                # only carries agent_id/user_id by default.
                "scene_id": self._request_context.get("scene_id", ""),
                "scene_name": self._request_context.get("scene_name", ""),
                "username": self._request_context.get("username", ""),
            })
        except Exception:
            pass

        # ── Global auto-assist: if response is uncertain, consult global knowledge ──
        if not is_global and query and response:
            response_text = response.get_text_content() or ""
            if self._detect_uncertainty(response_text):
                # ── Hook: PRE_POST_PROCESS ──
                try:
                    await self._run_hook(HookPhase.PRE_POST_PROCESS, {
                        "agent_id": self._agent_config.id,
                        "user_id": self._request_context.get("user_id"),
                        "message": query,
                        "response": response_text,
                    })
                except Exception:
                    pass

                global_knowledge = self._query_global_memory(query)
                if global_knowledge:
                    logger.info(
                        "[GlobalAssist] Response uncertain, injecting global knowledge (%d chars)",
                        len(global_knowledge),
                    )
                    # Inject global knowledge as a system hint and retry
                    hint_msg = Msg(
                        role="user",
                        content=(
                            f"[系统提示：以下来自全局知识库的信息可能对回答有帮助，请参考后重新回答]\n\n"
                            f"--- 全局知识 ---\n{global_knowledge}\n--- 结束 ---\n\n"
                            f"原始问题：{query}"
                        ),
                        name="system_hint",
                    )
                    # Replace last user message with enhanced version
                    if isinstance(msg, list) and msg:
                        enhanced_msg = list(msg[:-1]) + [hint_msg]
                    elif is_msg(msg):
                        enhanced_msg = [hint_msg]
                    else:
                        enhanced_msg = [hint_msg]

                    with apply_skill_config_env_overrides(workspace_dir, channel_name):
                        response = await super().reply(
                            msg=enhanced_msg,
                            structured_model=structured_model,
                        )
                    logger.info("[GlobalAssist] Replied with global knowledge context")

        # ── Hook: POST_POST_PROCESS ──
        try:
            import time as _time
            await self._run_hook(HookPhase.POST_POST_PROCESS, {
                "agent_id": self._agent_config.id,
                "user_id": self._request_context.get("user_id"),
                "message": query,
                "response": response.get_text_content() if response else None,
                "latency_ms": int(getattr(self, "_reply_started_at", 0) and (_time.time() - self._reply_started_at) * 1000),
            })
        except Exception:
            pass

        # ── 验收回灌（v14 §3.5 · 插手点⑤）───────────────────────────
        # 发射即忘：轮尾判「需求满足了没」，并把同轮判档行回填 hit/miss。
        # 任何异常都在 hub_acceptance 内部吞掉——验收是加分项，不进关键路径。
        try:
            from ..decision.hub_acceptance import fire_acceptance as _fire_acc

            _acc_hub = self._decision_hub()
            _acc_ans = (response.get_text_content()
                        if response is not None else "") or ""
            if _acc_hub is not None and _acc_hub.post_enabled("acceptance"):
                _acc_scope = self._decision_scope()
                logger.debug(
                    "[Accept] 发射检查 query=%d字 answer=%d字 turn=%s chat=%s",
                    len(query or ""), len(_acc_ans),
                    _acc_scope.get("turn"), _acc_scope.get("chat_id"),
                )
                _fire_acc(
                    query=str(query or ""),
                    answer=_acc_ans,
                    scope=_acc_scope,
                    hub=_acc_hub,
                    skills=self._on_demand_skill_summaries,
                )
        except Exception as _acc_err:  # pragma: no cover
            logger.info("[Accept] 验收发射跳过: %s", _acc_err)

        # ── 自检验收（v27 · 拍板 D3）────────────────────────────────
        # 判官岗位离线时，验收回填链整条停摆——dev 七天台账实证：outcome 100%
        # 停在 pending，「本轮算不算交付」在台账里是空白，档位命中率读不出来。
        # 补一条不依赖判官的路：让**本轮的会话模型**按同一张验收清单自评，结论
        # 只写台账 + 回填档位，不改回答、不拦动作、不加动作。判官在岗时不抢话
        # （外部验收优先）；自评连建议权都没有——考生给自己打分只能看趋势，
        # 不能据此改道。发射即忘，主链零占用（详见 decision/selfcheck.py）。
        try:
            from ..decision.selfcheck import fire_selfcheck as _fire_sc

            _sc_hub = self._decision_hub()
            if (
                _sc_hub is not None
                and getattr(_sc_hub, "selfcheck_enabled", False)
                and not self._skill_judge_model_name()
            ):
                _fire_sc(
                    query=str(query or ""),
                    answer=(response.get_text_content()
                            if response is not None else "") or "",
                    model=self.model,
                    scope=self._decision_scope(),
                    hub=_sc_hub,
                    skills=self._on_demand_skill_summaries,
                )
        except Exception as _sc_err:  # pragma: no cover
            logger.info("[SelfCheck] 自评发射跳过: %s", _sc_err)

        # 轮末收口兜底（B 方案）：本轮真干了活、计划却没打勾时补一步。
        # 必须在 return 前——runner 在这之后才计算 turn_plan_snapshot。
        await self._closeout_plan_progress()

        return response

    async def interrupt(self, msg: Msg | list[Msg] | None = None) -> None:
        """Interrupt the current reply process and wait for cleanup."""
        if self._reply_task and not self._reply_task.done():
            task = self._reply_task
            task.cancel(msg)
            try:
                await task
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise
            except Exception:
                logger.warning(
                    "Exception occurred during interrupt cleanup",
                    exc_info=True,
                )
