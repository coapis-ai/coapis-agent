"""CoApis 业务装配逻辑共享 mixin（B5b W1.4 前置重构，方案 A）。

从 react_agent.CoApisAgent 抽出的、与 v1/2.x 内核无关的业务装配能力：
技能注册、工具包创建、系统提示构建、计划工具、短期摘要等。v1 的
CoApisAgent 与 2.x 的 CoApisAgentNative 共用这一份，保证业务行为单一真值、
不随内核迁移漂移。

本模块只含业务逻辑，不含任何 v1 内核钩子（_reasoning/_acting/_reply）或
2.x 内核细节；对基类的唯一属性依赖是 _build_short_term_digest 里的
``self.memory``（v1 有、原生侧经 try/except 降级为空摘要，接线时适配）。
"""
from __future__ import annotations

import functools
import inspect
import logging
import re as _re
from pathlib import Path
from typing import Any, Literal

from agentscope.tool import Toolkit

from coapis.agents.context.window_source import resolve_for_model
from coapis.agents.model_factory import create_model_and_formatter_from_ref
from coapis.agents.prompt import build_multimodal_hint, build_system_prompt_from_working_dir
from coapis.agents.skills_manager import (
    ensure_skills_initialized,
    get_workspace_skills_dir,
    resolve_effective_skills,
)
from coapis.agents.utils.trigger_tracker import get_trigger_tracker
from coapis.agents.utils.usage_tracker import record_skill_trigger
from coapis.constant import AGENTS_DIR, WORKING_DIR
from coapis.security.skill_scanner import SkillScanError, scan_skill_directory
from coapis.skills.manager import SKILL_INDEX_HINT_CHARS

logger = logging.getLogger(__name__)

NamesakeStrategy = Literal["override", "skip", "raise", "rename"]

MAX_SCENE_CORE_SKILLS = 5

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

_PLAN_ARG_ALIASES: dict[str, tuple[str, ...]] = {
    "subtask_idx": (
        "subject_idx", "subtask_index", "task_idx", "step_idx", "idx", "index",
    ),
    "subtask_outcome": ("outcome", "subtask_result", "result"),
    "subtask_state": ("state", "status"),
}

_IDEMPOTENT_BOOKKEEPING_TOOLS = frozenset({"finish_subtask", "update_subtask_state"})

_PLAN_SETTLED_HINT = (
    "当前没有活动计划（可能已收口）。该子任务无需重复登记，"
    "也不要重试簿记工具——直接给出最终回答即可。"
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


class CoApisBusinessMixin:
    """业务装配共享 mixin（v1 CoApisAgent 与 2.x CoApisAgentNative 共用）。"""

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
                    self._cap_skill_index(toolkit, skill_name)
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
            from ..foundation.memory_injector import MemoryInjector, pack_scene_within_budget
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
            # exhausted: user-level memory must survive.  Within whatever is
            # left, the newest scene entries are packed in until the budget
            # runs out, so a scene body larger than the quota still
            # contributes instead of being dropped whole.
            if scene_memory:
                _core_limit = injector.quota.get_injection_limit("core")
                _base_tokens = injector._count_tokens(core_memory)
                _remaining = max(0, _core_limit - _base_tokens)
                _scene_block, _sel_entries, _all_entries, _full_block = (
                    pack_scene_within_budget(
                        scene_memory, _remaining, injector._count_tokens,
                    )
                )
                if _scene_block:
                    _scene_tokens = injector._count_tokens(_scene_block)
                    core_memory += _scene_block
                    logger.info(
                        "[MemoryInjector] scene layer injected: scene_id=%s, "
                        "%d/%d entries, %d tokens (core %d/%d)",
                        scene_id, _sel_entries, _all_entries, _scene_tokens,
                        _base_tokens + _scene_tokens, _core_limit,
                    )
                else:
                    logger.info(
                        "[MemoryInjector] scene layer skipped (core quota): "
                        "scene_id=%s, scene=%d tokens, core=%d/%d used, "
                        "budget_left=%d",
                        scene_id, injector._count_tokens(_full_block),
                        _base_tokens, _core_limit, _remaining,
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
                        base_triggers = CoApisBusinessMixin._extract_keywords_from_description(desc)
            else:
                # triggers 不是 dict，尝试旧格式
                explicit = coapis.get("triggers", [])
                if explicit:
                    base_triggers = [t.lower() for t in explicit]
                else:
                    # 3. Extract from description
                    desc = str(meta.get("description", ""))
                    base_triggers = CoApisBusinessMixin._extract_keywords_from_description(desc)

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
        self._cap_skill_index(self._toolkit, skill_name)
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
            summary = CoApisBusinessMixin._get_skill_summary(skill_dir)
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

    def _scene_skill_byte_budget(self) -> int:
        """场景核心技能段的注入体积预算（字节）。

        v19 P1-3：这条预算是"逐轮重复注入"的天花板。默认 4KB —— 实测一轮
        提示词约 15~20KB，场景段超过 4KB 时它自己就挤掉了对话上下文。
        """
        return 4096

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
        summary = CoApisBusinessMixin._get_skill_summary(
            Path(entry.get("dir", "")),
            SKILL_INDEX_HINT_CHARS,
        )
        current = entry.get("description", "") or ""
        if summary and len(summary) < len(current):
            entry["description"] = summary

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
