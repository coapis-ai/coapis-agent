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

"""AgentCore - The brain of each agent.

Orchestrates LLM calls, tool execution, and response generation.
Inspired by external reference's run_agent.py loop.
"""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Any

import httpx2 as httpx
from openai import AsyncOpenAI

logger = logging.getLogger(__name__)


# wave-2 W2-4: mutating tool names refused when the tool sandbox is absent.
_MUTATING_TOOLS = frozenset({"execute_shell_command", "write_file", "edit_file"})


def tool_sandbox_refusal(tool_name: str, sandbox_present: bool) -> "str | None":
    """Return a refusal reason when a mutating tool must not run unguarded."""
    if sandbox_present:
        return None
    if tool_name in _MUTATING_TOOLS:
        return (
            "tool sandbox unavailable: refusing mutating tool "
            f"{tool_name!r} (fail-closed, wave-2 W2-4)"
        )
    return None

@dataclass



class ResponseBlock:
    """Structured output block from stream_chat.

    .. deprecated::
        Use :class:`stream_utils.ResponseBlock` instead.
        This alias is kept for backward compatibility during the
        unified-agent-architecture migration.
    """
    type: str          # "text" | "thinking" | "tool_call" | "tool_output" | "newline"
    content: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)


def _safe_import(module_name: str) -> bool:
    """Return True if module can be imported, False otherwise."""
    import importlib
    try:
        importlib.import_module(module_name)
        return True
    except ImportError:
        return False


def _web_search_has_any_backend() -> bool:
    """web_search availability probe (2026-12-08).

    The old check only looked at API-key env vars and reported the tool
    unavailable even though the free HTML backends (browser/baidu/sogou)
    need no key at all — the model was then told "do not attempt to call"
    web_search while it actually worked. Probe the real backend table
    instead; fall back to a bare env probe only if the module is broken.
    """
    try:
        import importlib

        mod = importlib.import_module("coapis.agents.tools.web_search")
        order = getattr(mod, "_BACKEND_ORDER", ())
        return any(getattr(mod, "_backend_available")(name) for name in order)
    except Exception:
        import os

        return bool(os.environ.get("EXA_API_KEY"))


# ── Tool → Skill fallback mapping ──────────────────────────────────
# When a tool fails, the LLM is hinted to read the related SKILL.md
# for an alternative approach (e.g. using an external library).
# Format: tool_name → (skill_name, brief_reason)
TOOL_SKILL_FALLBACKS: Dict[str, tuple] = {
    "browser_use": ("browser_use", "内置浏览器工具不可用，可使用外部 browser-use 库"),
    "web_search": ("web_search", "搜索工具暂时出错，请检查参数后重试"),
    "desktop_screenshot": ("desktop_screenshot", "截图工具不可用"),
    "send_file_to_user": ("file_reader", "文件发送不可用"),
    "himalaya": ("himalaya", "邮件工具不可用"),
    "execute_shell_command": ("guidance", "命令执行不可用"),
}


class AgentCore:
    """Core agent loop - processes messages through LLM with tool calling.

    Features:
    - Automatic tool calling loop until completion
    - Configurable model parameters
    - Error handling and recovery
    - Message history management
    - Support for multiple model providers
    - Hierarchical memory integration (FoundationManager)
    - Tiered context compression (zero LLM cost for short conversations)
    """

    def __init__(
        self,
        config: Dict[str, Any],
        foundation_manager: Any = None,
        evolution_engine: Any = None,
    ):
        self.config = config
        self.model = config.get("model", "claude-sonnet-4-20250514")
        self.base_url = config.get("base_url", "https://api.anthropic.com")
        # Important: preserve None as None - don't default to empty string
        # Empty string "" causes OpenAI client to fail; None tells it to skip auth header
        self.api_key = config.get("api_key")
        if self.api_key is None and "api_key" not in config:
            self.api_key = ""  # Only default to "" if key wasn't in config at all
        self.temperature = config.get("temperature", 0.7)
        self.max_tokens = config.get("max_tokens", 4096)
        self.max_tool_calls = config.get("max_tool_calls", 20)
        self.top_p = config.get("top_p", 0.95)

        # System prompt components
        self.system_prompt = config.get("system_prompt", "")
        self.identity = config.get("identity", "coapis Agent")

        # Hierarchical memory integration
        self.foundation_manager = foundation_manager

        # Evolution engine integration (self-improvement)
        self.evolution_engine = evolution_engine

        # Security: cross-platform sandbox for tool execution
        self._tool_sandbox = None
        self._import_sandbox = None
        self._ast_sandbox = None
        self._resource_limiter = None
        self._process_isolator = None
        self._sandbox_init_failed = False
        try:
            from ..security.tool_sandbox import ToolSandbox
            from ..security.ast_sandbox import ASTSandbox
            from ..security.resource_limiter import ResourceLimiter
            from ..security.process_isolator import ProcessIsolator
            workspace_dir = config.get("workspace_dir", "")
            username = config.get("username", "")
            # wave-2 W2-4：沙箱不再因 username 缺失而静默缺席（全局/场景
            # 智能体本就无 username）；ToolSandbox 仅以 username 作审计归属，
            # allowed_dirs 以 workspace 为根。
            if workspace_dir:
                self._tool_sandbox = ToolSandbox(username or "", workspace_dir)
                self._ast_sandbox = ASTSandbox()
                self._resource_limiter = ResourceLimiter()
                self._process_isolator = ProcessIsolator(workspace_dir)
                logger.info(
                    "Cross-platform sandbox initialized for user %s",
                    username or "<global>",
                )
        except Exception as e:
            # wave-2 W2-4：fail-loud——沙箱建不起来时变更类工具被拒
            # （见 tool_sandbox_refusal），不再裸奔。
            self._sandbox_init_failed = True
            logger.error(f"Sandbox init failed; mutating tools will be refused: {e}")

        # LLM client (lazy init)
        self._client: Optional[AsyncOpenAI] = None

        # Session state for foundation memory injection
        self._session_initialized = False

        # Context budget — the same window, trigger ratio and floor the ReAct
        # gate uses (window_source).  The second compaction engine
        # (ContextCompressor) is gone; one rule decides what fits.
        self._window: Any = None

    def context_window(self) -> Any:
        """Resolved context window for this core's model (cached)."""
        from .context.window_source import reported_window_for, resolve_window

        if self._window is None:
            provider_id = self.config.get("provider_id")

            class _Reported:
                max_sequence_length = reported_window_for(
                    provider_id,
                    self.model,
                )

            running = None
            try:
                from ..config.config import load_agent_config

                running = load_agent_config(
                    self.config.get("id") or "default",
                ).running
            except Exception:
                running = None
            self._window = resolve_window(_Reported(), running)
        return self._window

    def trim_to_budget(
        self,
        messages: list,
        tools: Any = None,
        system: str | None = None,
    ) -> list:
        """Prune the oldest messages so the request fits the window.

        ``system`` is measured too: the system prompt is fixed overhead the
        provider charges on every step, and AgentCore passes it separately
        from the history, so a budget check that ignored it would keep
        under-counting exactly the way the old compressor did.

        Raises:
            ContextOverflowError: The request cannot fit even after pruning.
                Callers surface this to the user instead of sending an
                oversized request and taking a provider 400.
        """
        from .context.context_budget import trim_messages_to_budget

        window = self.context_window()
        ratio = 0.8
        try:
            from ..config.config import load_agent_config

            ratio = (
                load_agent_config(
                    self.config.get("id") or "default",
                ).running.light_context_config.context_compact_config
                .compact_threshold_ratio
            )
        except Exception:
            pass
        measured = (
            [{"role": "system", "content": system}] + list(messages or [])
            if system
            else list(messages or [])
        )
        kept, dropped, _snap = trim_messages_to_budget(
            measured,
            window,
            compact_threshold_ratio=ratio,
            tools=tools,
        )
        if dropped:
            logger.info(
                "AgentCore trimmed %d oldest message(s) to fit the window",
                len(dropped),
            )
        # Drop the synthetic system row again if we injected one.
        if system and kept and kept[0].get("role") == "system":
            return kept[1:]
        return kept

    @property
    def client(self) -> AsyncOpenAI:
        """Get or create LLM client."""
        if self._client is None:
            # OpenAI SDK requires a non-empty api_key string.
            # For local LLM (no auth), use "EMPTY" - vLLM and similar servers
            # reject "none" (403 Forbidden) but accept "EMPTY".
            # Never pass None or "" to the client - it will reject the request.
            api_key = self.api_key
            if not api_key:
                api_key = "EMPTY"  # Placeholder for local LLM (vLLM-compatible)
            self._client = AsyncOpenAI(
                base_url=self.base_url,
                api_key=api_key,
                timeout=httpx.Timeout(connect=10.0, read=120.0, write=10.0, pool=10.0),
            )
            # 装计量钩子（2026-11-25）：这条链路上的每次 chat.completions.create
            # 都自动进用量台账。此前它直调裸 SDK，实测台账里一条都没有——
            # 包括本类自己的三处调用，以及进化引擎、会话标题生成借用
            # ``agent_core.client`` 的那几处。在客户端创建的咽喉点装一次，
            # 比在九个调用点各写一遍记账可靠得多。
            from ..token_usage.recorder import with_usage_metering

            self._client = with_usage_metering(self._client, self._meter_meta)
        return self._client

    def _meter_meta(self) -> dict:
        """计量元信息：调用时才求值，让归属信息取到最新值。

        取不到 user_id 不阻断记账——台账宁可留 NULL 归属，也不要整条
        链路不入账。
        """
        meta = {
            "source": "chat",
            "model": self.model,
            "agent_id": getattr(self, "agent_id", None),
        }
        try:
            from ..config.session_context import (
                get_current_chat_id,
                get_current_session_id,
                get_current_user_id,
                get_current_username,
            )
            meta["user_id"] = get_current_user_id()
            meta["username"] = get_current_username()
            meta["session_id"] = get_current_session_id()
            meta["chat_id"] = get_current_chat_id()
        except Exception:  # noqa: BLE001 - 后台链路没有上下文是常态
            pass
        return meta

    async def process(
        self,
        messages: List[Dict],
        skills: Any = None,
        memory: Any = None,
        is_initial: bool = True,
        query: str = "",
        tools: Any = None,
    ) -> Dict[str, Any]:
        """Process messages through LLM with tool calling loop.

        Args:
            messages: Message history
            skills: SkillManager instance
            memory: MemoryManager instance
            is_initial: Whether this is the first message in session
            query: Current user query (for foundation memory retrieval)
            tools: ToolRegistry instance for on-demand tool selection

        Returns:
            Response dict with content and tool_calls
        """
        system = self._build_system_prompt(skills, memory, is_initial, query)

        # Get on-demand tools (core tools + query-relevant tools)
        openai_tools = None
        if tools:
            openai_tools = tools.get_openai_tools(query=query, core_only=not is_initial)

        # Budget check must see the whole request — system prompt and tool
        # schemas are the fixed overhead, and they are what used to be left
        # out of the accounting.
        messages = self.trim_to_budget(
            messages,
            tools=openai_tools,
            system=system,
        )

        result = await self._call_llm(system, messages, tools=openai_tools)
        content = result.get("content", "")
        tool_calls = result.get("tool_calls")

        # Execute tools if requested
        if tool_calls:
            for tc in tool_calls:
                tool_name = tc["function"]["name"]
                tool_args = json.loads(tc["function"].get("arguments", "{}"))
                try:
                    # wave-2 W2-4：fail-closed 闸——沙箱缺席时变更类工具
                    # 直接拒绝（此前静默放行）。
                    refusal = tool_sandbox_refusal(
                        tool_name,
                        self._tool_sandbox is not None,
                    )
                    if refusal:
                        raise PermissionError(refusal)
                    # Sandbox: validate tool name and arguments
                    if self._tool_sandbox:
                        if tool_name in ("read_file", "write_file", "edit_file"):
                            path = tool_args.get("file_path", "")
                            if path:
                                result = self._tool_sandbox.check_path(path)
                                if not result.allowed:
                                    raise PermissionError(f"Path: {result.reason}")
                        if tool_name == "execute_shell_command":
                            cmd = tool_args.get("command", "")
                            if cmd:
                                result = self._tool_sandbox.check_command(cmd)
                                if not result.allowed:
                                    raise PermissionError(f"Command: {result.reason}")

                    # Prefer ToolRegistry (has registered tool functions)
                    if tools:
                        tool_result = await tools.call(tool_name, **tool_args)
                    elif skills:
                        tool_result = await skills.execute_tool(tool_name, tool_args)
                    else:
                        tool_result = f"No tool executor available for {tool_name}"
                except PermissionError as e:
                    tool_result = f"⛔ Security: {e}"
                    logger.warning(f"Tool {tool_name} blocked by sandbox: {e}")
                except Exception as e:
                    tool_result = f"Tool error: {e}"
                    logger.warning(f"Tool {tool_name} failed: {e}")
                # Use json.dumps to ensure proper JSON format (double quotes)
                # str() produces Python-style single quotes which break LLM JSON parsing
                try:
                    if isinstance(tool_result, dict):
                        tool_result_str = json.dumps(tool_result, ensure_ascii=False, default=str)
                    else:
                        # Handle ToolResponse dataclass (agentscope.tool.ToolResponse)
                        # Extract content blocks and serialize as proper JSON
                        from agentscope.tool import ToolResponse
                        if isinstance(tool_result, ToolResponse):
                            blocks = []
                            for block in tool_result.content:
                                if hasattr(block, "model_dump"):
                                    blocks.append(block.model_dump())
                                elif hasattr(block, "dict"):
                                    blocks.append(block.dict())
                                else:
                                    blocks.append({"type": "text", "text": str(block)})
                            tool_result_str = json.dumps(blocks, ensure_ascii=False, default=str)
                        else:
                            tool_result_str = json.dumps(tool_result, ensure_ascii=False, default=str)
                except Exception:
                    tool_result_str = str(tool_result)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "name": tool_name,
                    "content": tool_result_str,
                })
            # Recursive call with tool results
            result = await self._call_llm(system, messages, tools=openai_tools)
            content = result.get("content", "")

        # Evolution: record trajectory
        if self.evolution_engine:
            self.evolution_engine.on_turn_end(
                assistant_message=content,
                tool_calls=tool_calls,
            )

        return {"content": content, "tool_calls": tool_calls}

    async def stream_chat(
        self,
        message: str = None,
        context: Any = None,
        memory: Any = None,
        skills: Any = None,
        compressor: Any = None,
        is_initial: bool = True,
        tools: Any = None,
        show_tool_details: bool = True,
    ):
        """Stream chat response — matches console.py calling convention.

        Args:
            message: Current user message text
            context: ChatContext instance (has .get_messages() and .add_message())
            memory: MemoryManager instance
            skills: SkillManager instance
            compressor: Ignored.  The budget rule lives in one place
                (window_source + context_budget); callers used to hand in a
                ContextCompressor and get a second, divergent policy.
            is_initial: Whether this is the first message in session
            tools: ToolRegistry instance for on-demand tool selection
            show_tool_details: If True, yield 🔧 tool markers into output text.
                If False, suppress them — tool call noise stays internal.

        Yields:
            Text chunks (strings) — consumed by console.py SSE formatter
        """
        # Get message history from context
        messages = context.get_messages() if context else []

        # Build system prompt
        query = message or ""
        system = self._build_system_prompt(skills, memory, is_initial, query)

        # Resolve on-demand tools before the budget gate: the budget has to be
        # measured against the whole assembled request (tool schemas count),
        # and ``openai_tools`` must exist before ``trim_to_budget`` reads it.
        openai_tools = None
        if tools:
            openai_tools = tools.get_openai_tools(query=query, core_only=not is_initial)

        # Budget check runs on the assembled request (system + history +
        # tool schemas), not on the history alone — that is the whole prompt
        # the provider is about to be charged for.
        messages = self.trim_to_budget(
            messages,
            tools=openai_tools,
            system=system,
        )

        # Build request params
        request_params = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, *messages],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "top_p": self.top_p,
            "stream": True,
        }
        # Add tools if provided (on-demand tool selection)
        if openai_tools:
            request_params["tools"] = openai_tools

        # Tool-calling loop: keep calling LLM until no more tool calls
        tool_call_rounds = 0
        any_text_yielded = False
        try:
            for _tool_round in range(self.max_tool_calls):
                # Tool rounds append assistant + tool messages each time, so
                # the request grows mid-turn; re-check every round.
                request_params["messages"] = self.trim_to_budget(
                    request_params["messages"],
                    tools=request_params.get("tools"),
                )
                # Debug: dump messages for JSON issue diagnosis
                _msgs_for_log = [{"role": m.get("role"), "content": str(m.get("content", ""))[:200]} for m in request_params["messages"]]
                logger.info(f"LLM request: model={request_params.get('model')} msgs={len(request_params['messages'])} tools={len(request_params.get('tools') or [])}")
                for _i, _m in enumerate(_msgs_for_log):
                    logger.info(f"  msg[{_i}] role={_m['role']} content_preview={_m['content'][:150]}")
                stream = await self.client.chat.completions.create(**request_params)

                full_content = []
                full_reasoning = []
                tool_calls_data = []
                finish_reason = None

                async for chunk in stream:
                    # Guard against empty choices (some providers send keepalive/no-op chunks)
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta
                    finish_reason = getattr(chunk.choices[0], "finish_reason", None)
                    content = getattr(delta, "content", None) or ""
                    reasoning_content = getattr(delta, "reasoning_content", None) or ""
                    if not reasoning_content:
                        reasoning_content = getattr(delta, "reasoning", None) or ""

                    # Accumulate tool call chunks (streaming format)
                    if hasattr(delta, "tool_calls") and delta.tool_calls:
                        for tc_delta in delta.tool_calls:
                            idx = tc_delta.index
                            while len(tool_calls_data) <= idx:
                                tool_calls_data.append({"id": "", "function": {"name": "", "arguments": ""}})
                            tc = tool_calls_data[idx]
                            if tc_delta.id:
                                tc["id"] = tc_delta.id
                            if tc_delta.function:
                                if tc_delta.function.name:
                                    tc["function"]["name"] = tc_delta.function.name
                                if tc_delta.function.arguments:
                                    tc["function"]["arguments"] += tc_delta.function.arguments

                    if reasoning_content:
                        full_reasoning.append(reasoning_content)
                        yield ResponseBlock(type="thinking", content=reasoning_content)
                    elif content:
                        full_content.append(content)
                        any_text_yielded = True
                        yield ResponseBlock(type="text", content=content)

                # If no tool calls, we're done
                if not tool_calls_data or not any(tc["function"]["name"] for tc in tool_calls_data):
                    break

                # Execute tool calls and build next round messages
                tool_call_rounds += 1
                assistant_tool_msg = {
                    "role": "assistant",
                    "tool_calls": [
                        {"id": tc["id"], "type": "function", "function": tc["function"]}
                        for tc in tool_calls_data if tc["function"]["name"]
                    ],
                }
                messages.append(assistant_tool_msg)
                request_params["messages"] = [{"role": "system", "content": system}, *messages]

                for tc in tool_calls_data:
                    if not tc["function"]["name"]:
                        continue
                    tool_name = tc["function"]["name"]
                    try:
                        tool_args = json.loads(tc["function"]["arguments"]) if tc["function"]["arguments"] else {}
                    except json.JSONDecodeError:
                        tool_args = {}

                    try:
                        logger.info(f"Tool {tool_name} called with args: {json.dumps(tool_args, ensure_ascii=False)[:500]}")
                        if tools:
                            tool_result = await tools.call(tool_name, **tool_args)
                        elif skills:
                            tool_result = await skills.execute_tool(tool_name, tool_args)
                        else:
                            tool_result = f"No tool executor available for {tool_name}"
                        logger.info(f"Tool {tool_name} result (first 300): {str(tool_result)[:300]}")
                    except Exception as e:
                        tool_result = f"Tool error: {e}"
                        logger.warning(f"Tool {tool_name} failed: {e}")
                        # Skill fallback hint: guide LLM to read SKILL.md
                        fallback = TOOL_SKILL_FALLBACKS.get(tool_name)
                        if fallback:
                            skill_name, reason = fallback
                            tool_result += (
                                f"\n\n💡 提示：{reason}。"
                                f"请读取 {skill_name} 技能的 SKILL.md 文件获取详细说明和替代方案。"
                            )

                    # Always yield tool_call so the renderer can decide
                    # how to display (full details, smart summary, or hide)
                    yield ResponseBlock(
                        type="tool_call",
                        content=f"\n\n🔧 [{tool_name}]\n",
                        meta={"tool_name": tool_name, "tool_args": tool_args},
                    )

                    # Yield tool_result so workspace can persist it to session
                    # Extract readable content from tool result (handle ToolResponse)
                    try:
                        if isinstance(tool_result, str):
                            _tr_content = tool_result[:4000]
                        else:
                            from agentscope.tool import ToolResponse
                            if isinstance(tool_result, ToolResponse):
                                # Extract text blocks from ToolResponse
                                _tr_parts = []
                                for _blk in tool_result.content:
                                    if hasattr(_blk, "model_dump"):
                                        _blk_dict = _blk.model_dump()
                                    elif hasattr(_blk, "dict"):
                                        _blk_dict = _blk.dict()
                                    else:
                                        _blk_dict = {"type": "text", "text": str(_blk)}
                                    if _blk_dict.get("type") == "text":
                                        _tr_parts.append(_blk_dict.get("text", str(_blk_dict)))
                                    else:
                                        _tr_parts.append(json.dumps(_blk_dict, ensure_ascii=False))
                                _tr_content = "\n".join(_tr_parts)[:4000] if _tr_parts else str(tool_result)[:4000]
                            elif isinstance(tool_result, dict):
                                _tr_content = json.dumps(tool_result, ensure_ascii=False, default=str)[:4000]
                            else:
                                _tr_content = str(tool_result)[:4000]
                    except Exception:
                        _tr_content = str(tool_result)[:4000]
                    yield ResponseBlock(
                        type="tool_result",
                        content=_tr_content,
                        meta={"tool_name": tool_name, "tool_call_id": tc["id"]},
                    )

                    # Use json.dumps to ensure proper JSON format (double quotes)
                    try:
                        if isinstance(tool_result, dict):
                            tool_result_str = json.dumps(tool_result, ensure_ascii=False, default=str)[:8000]
                        else:
                            from agentscope.tool import ToolResponse
                            if isinstance(tool_result, ToolResponse):
                                blocks = []
                                for block in tool_result.content:
                                    if hasattr(block, "model_dump"):
                                        blocks.append(block.model_dump())
                                    elif hasattr(block, "dict"):
                                        blocks.append(block.dict())
                                    else:
                                        blocks.append({"type": "text", "text": str(block)})
                                tool_result_str = json.dumps(blocks, ensure_ascii=False, default=str)[:8000]
                            else:
                                tool_result_str = json.dumps(tool_result, ensure_ascii=False, default=str)[:8000]
                    except Exception:
                        tool_result_str = str(tool_result)[:8000]
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "name": tool_name,
                        "content": tool_result_str,
                    })
                    request_params["messages"] = [{"role": "system", "content": system}, *messages]

        except Exception as e:
            logger.error(f"stream_chat LLM call failed: {e}", exc_info=True)
            yield ResponseBlock(type="text", content=f"\n\n❌ 抱歉，LLM 调用失败：{e}\n")

        # ──────────────────────────────────────────────────────────────
        # Final-answer fallback: if tool calls were made but no text
        # content was produced, force one more LLM round to summarize.
        # ──────────────────────────────────────────────────────────────
        if tool_call_rounds > 0 and not any_text_yielded:
            logger.info("No text content after tool calls — requesting final summary")
            messages.append({
                "role": "user",
                "content": "请根据上面的工具调用结果，直接给出最终回答。不要调用任何工具。",
            })
            request_params["messages"] = [{"role": "system", "content": system}, *messages]
            request_params.pop("tools", None)  # disable tools for this round
            try:
                summary_stream = await self.client.chat.completions.create(**request_params)
                async for chunk in summary_stream:
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta
                    reasoning_content = getattr(delta, "reasoning_content", None) or ""
                    if not reasoning_content:
                        reasoning_content = getattr(delta, "reasoning", None) or ""
                    content = getattr(delta, "content", None) or ""
                    if reasoning_content:
                        full_reasoning.append(reasoning_content)
                        yield ResponseBlock(type="thinking", content=reasoning_content)
                    elif content:
                        full_content.append(content)
                        yield ResponseBlock(type="text", content=content)
            except Exception as e:
                logger.warning(f"Final summary round failed: {e}")

        # Evolution: record trajectory (combine both reasoning and content)
        if self.evolution_engine:
            self.evolution_engine.on_turn_end(
                assistant_message="".join(full_content),
            )

        # Sampled online eval telemetry (best-effort; see
        # agent_eval/telemetry_hook.py). Silent when the eval runner drives
        # this call (COAPIS_EVAL_RUNNER) or sampling is disabled.
        try:
            from ..agent_eval.telemetry_hook import record_online_turn
            asyncio.ensure_future(record_online_turn(
                context=context,
                final_answer="".join(full_content),
                llm_calls=tool_call_rounds + 1,
            ))
        except Exception:  # noqa: BLE001 - never break the chat path
            pass

    def reset_session(self):
        """Reset session state for new conversation."""
        self._session_initialized = False
        self._cached_system_prompt = None
        self._last_memory_context = None
        # Window cache is per-model, not per-session: keep it.
        # Force rebuild system prompt on next request
        self._cached_system_prompt = None
        if self.foundation_manager:
            self.foundation_manager.reset_injection_state()

    async def _call_llm(self, system: str, messages: List[Dict], tools: List[Dict] = None, **kwargs) -> Dict:
        """Call LLM and parse response (supports tool calling)."""
        try:
            # Build request params
            request_params = {
                "model": self.model,
                "messages": [{"role": "system", "content": system}, *messages],
                "temperature": self.temperature,
                "max_tokens": self.max_tokens,
                "top_p": self.top_p,
            }
            # Add tools if provided (on-demand tool selection)
            if tools:
                request_params["tools"] = tools

            response = await self.client.chat.completions.create(**request_params)

            msg = response.choices[0].message
            # Qwen3 reasoning-parser writes to msg.reasoning instead of msg.content
            content = msg.content or ""
            reasoning = getattr(msg, "reasoning", None) or ""
            # Merge: use reasoning as fallback when content is empty
            merged_content = content if content else reasoning
            result = {"content": merged_content}

            # Parse tool calls
            if hasattr(msg, "tool_calls") and msg.tool_calls:
                tool_calls = []
                for tc in msg.tool_calls:
                    tool_calls.append({
                        "id": tc.id,
                        "type": tc.type,
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    })
                result["tool_calls"] = tool_calls

            return result

        except Exception as e:
            logger.error(f"LLM call failed: {e}")
            return {"content": f"Error: {e}"}

    # ── Tool availability detection (cached once per process) ──

    _tool_availability_cache: str | None = None

    def _get_tool_availability_hint(self) -> str:
        """Check which tools work at runtime and return a prompt section.

        Results are cached because tool deps don't change within a process.
        """
        if self._tool_availability_cache is not None:
            return self._tool_availability_cache

        import importlib, os

        # (tool_name, description, check_callable, how_to_enable)
        checks = [
            (
                "web_search",
                "网页搜索",
                lambda: _web_search_has_any_backend(),
                "web_search 无需 API Key 即可使用（Bing/百度/搜狗免费后端）",
            ),
            (
                "browser_use",
                "浏览器自动化（打开网页、截图、填表等）",
                lambda: _safe_import("browser_use") and _safe_import("playwright"),
                "在 Dockerfile 中添加: pip install browser-use && playwright install chromium",
            ),
            (
                "http_client",
                "HTTP 请求（抓取网页、调用 API）",
                lambda: _safe_import("requests"),
                "已可用（requests 已安装）",
            ),
        ]

        available = []
        unavailable = []
        partial = []

        for name, desc, check, how in checks:
            try:
                ok = check()
            except Exception:
                ok = False
            if ok:
                available.append(f"  ✅ {name}: {desc}")
            else:
                # http_client is "partial" — works but limited for JS pages
                if name == "http_client":
                    partial.append(f"  ⚠️ {name}: {desc}（对 JS 动态渲染页面有限）")
                else:
                    unavailable.append(f"  ❌ {name}: {desc}\n     启用方法: {how}")

        lines = ["\n[TOOL AVAILABILITY]\n以下工具当前可用性状态（如不可用请直接告知用户，不要尝试调用）："]
        lines.extend(available)
        lines.extend(partial)
        if unavailable:
            lines.extend(unavailable)
            lines.append("\n注意：当用户请求依赖不可用工具的功能时，请：")
            lines.append("1. 告知用户该功能当前不可用及原因")
            lines.append("2. 提供替代方案（如有）")
            lines.append("3. 说明如何启用该功能")

        result = "\n".join(lines)
        self._tool_availability_cache = result
        return result

    def _build_system_prompt(
        self,
        skills: Any,
        memory: Any,
        is_initial: bool,
        query: str,
    ) -> str:
        """Build system prompt with hierarchical memory integration.

        优化策略:
        1. 首次请求注入完整 system prompt，后续请求复用缓存（仅替换动态部分）
        2. Skills index 按需精简 — 首次注入完整列表，后续仅保留已使用的技能
        3. Foundation memory 首次注入后缓存，后续不重复注入

        Args:
            skills: SkillManager instance
            memory: MemoryManager instance
            is_initial: Whether this is the initial message in session
            query: Current user query (for foundation memory retrieval)

        Returns:
            Complete system prompt
        """
        # Performance: reuse cached system prompt if available
        if hasattr(self, '_cached_system_prompt') and self._cached_system_prompt and not is_initial:
            # For non-initial requests, reuse the cached base prompt
            # Only rebuild if memory context changed significantly
            if memory:
                memory_context = memory.get_context()
                if memory_context and memory_context != getattr(self, '_last_memory_context', ''):
                    # Memory changed, rebuild
                    self._last_memory_context = memory_context
                    return self._build_full_system_prompt(skills, memory, is_initial, query)
            return self._cached_system_prompt

        # Build full system prompt (first request or memory changed)
        result = self._build_full_system_prompt(skills, memory, is_initial, query)

        # Cache for subsequent requests (only the static parts)
        if is_initial:
            self._cached_system_prompt = result
        return result

    def _load_workspace_md_files(self) -> str:
        """Load AGENTS.md, SOUL.md, PROFILE.md from workspace directory."""
        from pathlib import Path
        import json as _json

        # Get workspace_dir from agent.json
        workspace_dir = None
        try:
            # Canonical id only.  The retired "agent_id" key used to win here,
            # and ``agent_id.split(':')[-1]`` then turned "agent:20" into a
            # directory named "20" — a silent miss that made workspace MD
            # files load from the wrong (or no) workspace.
            agent_id = self.config.get("id", "")
            logger.info("Workspace MD loader: agent_id=%s, config_keys=%s", agent_id, list(self.config.keys())[:15])
            # Try common workspace paths
            from ..constant import AGENTS_DIR, WORKSPACES_DIR
            from ..config.config import derive_workspace_dir

            possible_paths = []
            try:
                possible_paths.append(derive_workspace_dir(agent_id))
            except (ValueError, Exception):  # noqa: BLE001 - fall through to legacy probes
                pass
            possible_paths += [
                AGENTS_DIR / "global_default",
                WORKSPACES_DIR / "global_default",
            ]
            for p in possible_paths:
                if (p / "agent.json").exists():
                    with open(p / "agent.json") as f:
                        cfg = _json.load(f)
                    workspace_dir = Path(cfg.get("workspace_dir", str(p)))
                    break
        except Exception as e:
            logger.debug("Failed to get workspace_dir: %s", e)

        if not workspace_dir:
            logger.warning("Workspace MD loader: no workspace_dir found for agent_id=%s", agent_id)
            return ""

        # Load enabled files from system_prompt_files config
        enabled_files = self.config.get("system_prompt_files", ["AGENTS.md", "SOUL.md", "PROFILE.md"])
        logger.info("Workspace MD loader: enabled_files=%s, workspace_dir=%s", enabled_files, workspace_dir)
        parts = []
        for filename in enabled_files:
            file_path = workspace_dir / filename
            if file_path.exists():
                try:
                    content = file_path.read_text(encoding="utf-8").strip()
                    if content:
                        parts.append(f"\n# {filename}\n\n{content}")
                except Exception as e:
                    logger.debug("Failed to read %s: %s", file_path, e)

        return "\n".join(parts)

    def _register_memory_citations(self) -> None:
        """把本轮实际注入的沉淀记忆挂到引用溯源卡片（kind=memory）。

        卡片是"系统替我做了什么"的可见性入口：注入了就必须让用户看见，
        并且能一路走到治理页撤销。延迟导入避免 agents → app 的循环依赖。
        """
        try:
            fm = self.foundation_manager
            if fm is None:
                return
            items = getattr(fm, "last_injected_items", None) or []
            if not items:
                return
            from ...app.runner.runner import _enrich_citations_ctx

            sink = _enrich_citations_ctx.get()
            if sink is None:
                return
            for it in items:
                sink.append({
                    "kind": "memory",
                    "kb_id": "",
                    "resource_id": f"memory:{it.get('id')}",
                    "doc_title": it.get("title") or (it.get("content") or "")[:40],
                    "snippet": (it.get("content") or "")[:140],
                    "relevance": float(it.get("score") or 0.0),
                })
            logger.debug("CoApis: %d memory citation(s) registered", len(items))
        except Exception:
            logger.debug("CoApis: memory citation skipped", exc_info=True)

    def _build_full_system_prompt(
        self,
        skills: Any,
        memory: Any,
        is_initial: bool,
        query: str,
    ) -> str:
        """Build the complete system prompt from all sources."""
        parts = []

        # Workspace markdown files (AGENTS.md, SOUL.md, PROFILE.md)
        try:
            md_content = self._load_workspace_md_files()
            logger.info("Workspace MD content length: %d", len(md_content) if md_content else 0)
            if md_content:
                parts.append(md_content)
                logger.info("After adding MD content, parts count: %d", len(parts))
        except Exception as e:
            logger.warning("Failed to load workspace markdown files: %s", e)

        # Base identity
        if self.system_prompt:
            parts.append(self.system_prompt)
            logger.info("After adding system_prompt, parts count: %d", len(parts))

        # Foundation memory injection (only on initial request)
        if self.foundation_manager and is_initial:
            context = self.foundation_manager.build_context(
                is_initial=True,
                query=query,
                user_id=self.config.get("username", "")
                or getattr(memory, "_username", "")
                or "",
                agent_id=self.config.get("id", "") or "",
            )
            if context:
                parts.append(f"\n[FOUNDATION MEMORY]\n{context}")
            self._register_memory_citations()

        # Skills index — on-demand loading based on query
        if skills:
            # ``toolkit.skills`` is the set the agent can actually load
            # (pool + user + agent manifests, see resolve_effective_skills);
            # SkillManager scans skills_dir alone, so without this filter the
            # index listed 5 workspace skills while 21 were loadable and the
            # model never saw most of what it could use.
            # toolkit 不在本方法参数里，从实例取；取不到则不过滤（同旧行为）
            toolkit = getattr(self, "toolkit", None)
            loadable = set(toolkit.skills.keys()) if getattr(toolkit, "skills", None) else None
            # Use query-based matching for initial requests, compact for subsequent
            if is_initial and query:
                skill_index = skills.get_index_prompt(compact=False, query=query, only=loadable)
            else:
                skill_index = skills.get_index_prompt(compact=not is_initial, only=loadable)
            if skill_index:
                parts.append(f"\n[AVAILABLE SKILLS]\n{skill_index}")

        # Inject dynamic built-in skills section from PromptBuilder
        try:
            from .prompt import PromptBuilder
            from pathlib import Path
            pb = PromptBuilder(
                working_dir=Path("."),
                enabled_files=[],
                heartbeat_enabled=False,
                language="zh",
                memory_manager=None,
                include_skills=True,
            )
            discovered = pb._discover_skills()
            if discovered:
                skills_section = pb._build_skills_section(discovered)
                if skills_section:
                    parts.append(f"\n{skills_section}")
        except Exception as e:
            logger.debug("Failed to inject built-in skills section: %s", e)

        # Tool usage instructions — tell the LLM it has function calling tools
        # and should actively use them rather than just answering.
        tool_usage_hint = (
            "\n[TOOL USAGE]\n"
            "你拥有完整的工具集来执行实际操作。当用户的请求涉及以下任何场景时，"
            "你**必须**通过 function call 调用对应工具，而不是仅用文字描述：\n"
            "- 搜索/查找文件内容 -> 使用 grep_search 或 glob_search\n"
            "- 读取文件 -> 使用 read_file\n"
            "- 写入/创建文件 -> 使用 write_file\n"
            "- 编辑文件 -> 使用 edit_file\n"
            "- 执行命令/运行脚本 -> 使用 execute_shell_command\n"
            "- 搜索网页/获取信息 -> 使用 browser_use 或 web_search\n"
            "- 发送文件给用户 -> 使用 send_file_to_user\n"
            "- 查看图片/视频 -> 使用 view_image 或 view_video\n"
            "- 截屏 -> 使用 desktop_screenshot\n"
            "- 查询时间 -> 使用 get_current_time\n"
            "- 代理间通信 -> 使用 chat_with_agent 或 list_agents\n\n"
            "规则：\n"
            "1. 不要说'我会搜索...'，直接调用工具。\n"
            "2. 不要说'这个文件包含...'，直接用 read_file 读取。\n"
            "3. 不要说'我来帮你写个文件'，直接用 write_file 写入。\n"
            "4. 工具执行失败时，分析错误并尝试修复，不要放弃。\n"
            "5. 复杂任务可以连续调用多个工具，工具结果会自动返回给你。\n"
        )
        parts.append(tool_usage_hint)

        # Tool availability — tell the LLM which tools actually work right now.
        # This prevents wasting tokens on tools that will fail at runtime.
        tool_availability = self._get_tool_availability_hint()
        if tool_availability:
            parts.append(tool_availability)

        # Memory context
        if memory:
            memory_context = memory.get_context()
            if memory_context:
                parts.append(f"\n[MEMORY]\n{memory_context}")

        # Timeline digest: 被动桥接，记忆台账 → 系统提示词（批次 1）。
        # 只读、失败静默降级为空串，绝不影响提示词主体。
        try:
            from ..foundation.timeline_digest import build_timeline_digest

            # 用户名来自内存管理器（ReMeLightMemoryManager._username，
            # 构造时由 AgentApp 注入）；取不到则 digest 返回空串，静默跳过。
            uid = getattr(memory, "_username", None)
            digest = build_timeline_digest(user_id=uid)
            if digest:
                parts.append(digest)
        except Exception as exc:
            logger.debug("Timeline digest skipped: %s", exc)

        result = "\n".join(parts) if parts else self.system_prompt or ""
        logger.info("Final system prompt length: %d, parts count: %d", len(result), len(parts))
        return result
