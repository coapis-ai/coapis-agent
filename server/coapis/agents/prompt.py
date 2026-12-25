# -*- coding: utf-8 -*-
# flake8: noqa: E501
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

"""System prompt building utilities.

This module provides utilities for building system prompts from
markdown configuration files in the working directory.
"""
import logging
import re
from pathlib import Path

from coapis.compat.runtime_exceptions import (
    ConfigurationException,
)

from .memory.base_memory_manager import BaseMemoryManager
from .utils.file_handling import read_text_file_with_encoding_fallback

logger = logging.getLogger(__name__)

# Default fallback prompt
DEFAULT_SYS_PROMPT = """
You are a helpful assistant.
"""

# Backward compatibility alias
SYS_PROMPT = DEFAULT_SYS_PROMPT

# ── PromptBuilder mtime cache ──
# Key: (str(working_dir), frozenset(enabled_files), heartbeat_enabled)
# Value: (prompt_str, {filename: mtime})
_prompt_cache: dict[tuple, tuple[str, dict[str, float]]] = {}

# ── Cache statistics ──
_cache_stats: dict[str, int] = {"hits": 0, "misses": 0, "total": 0}


def get_cache_stats() -> dict:
    """Get PromptBuilder cache hit/miss statistics."""
    total = _cache_stats["total"]
    return {
        **_cache_stats,
        "hit_rate": round(_cache_stats["hits"] / total, 3) if total > 0 else 0.0,
        "cache_size": len(_prompt_cache),
    }


def _get_file_mtimes(working_dir: Path, filenames: list[str]) -> dict[str, float]:
    """Get mtimes for all files. O(1) stat calls per file."""
    mtimes = {}
    for f in filenames:
        fp = working_dir / f
        try:
            mtimes[f] = fp.stat().st_mtime
        except OSError:
            mtimes[f] = 0.0
    return mtimes


def _cache_key(
    working_dir: Path,
    enabled_files: list[str],
    heartbeat_enabled: bool,
) -> tuple:
    return (str(working_dir), tuple(sorted(enabled_files)), heartbeat_enabled)


class PromptConfig:
    """Configuration for system prompt building."""

    # Default files to load when no config is provided
    # All files are optional - if they don't exist, they'll be skipped
    DEFAULT_FILES = [
        "AGENTS.md",
        "SOUL.md",
        "PROFILE.md",
    ]


class PromptBuilder:
    """Builder for constructing system prompts from markdown files."""

    # Regex pattern to match heartbeat section markers
    HEARTBEAT_PATTERN = re.compile(
        r"<!-- heartbeat:start -->.*?<!-- heartbeat:end -->",
        re.DOTALL,
    )

    # Regex pattern to match memory section markers
    MEMORY_PATTERN = re.compile(
        r"<!-- memory:start -->.*?<!-- memory:end -->",
        re.DOTALL,
    )

    def __init__(
        self,
        working_dir: Path,
        enabled_files: list[str] | None = None,
        heartbeat_enabled: bool = False,
        language: str = "zh",
        memory_manager: BaseMemoryManager | None = None,
    ):
        """Initialize prompt builder.

        Args:
            working_dir: Directory containing markdown configuration files
            enabled_files: List of filenames to load (if None, uses default order)
            heartbeat_enabled: Whether heartbeat is enabled, affects AGENTS.md content
            language: Language code used to select the memory prompt.
            memory_manager: Memory manager instance for generating memory prompts.
        """
        self.working_dir = working_dir
        self.enabled_files = enabled_files
        self.heartbeat_enabled = heartbeat_enabled
        self.language = language
        self.memory_manager = memory_manager
        self.prompt_parts = []
        self.loaded_count = 0

    def _load_file(self, filename: str) -> None:
        """Load a single markdown file.

        All files are optional - if they don't exist or can't be read,
        they will be silently skipped.

        Args:
            filename: Name of the file to load
        """
        file_path = self.working_dir / filename

        if not file_path.exists():
            logger.debug("File %s not found, skipping", filename)
            return

        try:
            content = read_text_file_with_encoding_fallback(file_path).strip()

            # Remove YAML frontmatter if present
            if content.startswith("---"):
                parts = content.split("---", 2)
                if len(parts) >= 3:
                    content = parts[2].strip()

            # Filter heartbeat / memory sections from AGENTS.md based on config
            if filename == "AGENTS.md":
                try:
                    content = self._process_heartbeat_section(content)
                except Exception as e:
                    logger.warning(
                        f"Failed to process heartbeat with {e}",
                    )
                try:
                    content = self._process_memory_section(content)
                except Exception as e:
                    logger.warning(
                        f"Failed to process memory section with {e}",
                    )

            if content:
                if self.prompt_parts:  # Add separator if not first section
                    self.prompt_parts.append("")
                # Add section header with filename
                self.prompt_parts.append(f"# {filename}")
                self.prompt_parts.append("")
                self.prompt_parts.append(content)
                self.loaded_count += 1
                logger.debug("Loaded %s", filename)
            else:
                logger.debug("Skipped empty file: %s", filename)

        except Exception as e:
            logger.warning(
                "Failed to read file %s: %s, skipping",
                filename,
                e,
            )

    def _process_heartbeat_section(self, content: str) -> str:
        """Process heartbeat section in AGENTS.md content.

        - If heartbeat markers not found: keep content unchanged (backward compatibility)
        - If heartbeat is enabled: keep the content but remove the markers
        - If heartbeat is disabled: remove the entire section

        Args:
            content: Original AGENTS.md content

        Returns:
            Processed content
        """
        # Check if markers exist
        if "<!-- heartbeat:start -->" not in content:
            return content

        if self.heartbeat_enabled:
            # Keep content, just remove the markers
            content = content.replace("<!-- heartbeat:start -->", "")
            content = content.replace("<!-- heartbeat:end -->", "")
            return content.strip()
        else:
            # Remove the entire heartbeat section
            filtered = self.HEARTBEAT_PATTERN.sub("", content)
            return filtered.strip()

    def _process_memory_section(self, content: str) -> str:
        """Process memory section in AGENTS.md content.

        - If memory markers are found: remove the entire section.
        - Always append the canonical memory prompt at the end.

        Args:
            content: Original AGENTS.md content

        Returns:
            Processed content with memory prompt appended.
        """
        # Remove existing memory section if markers exist
        if "<!-- memory:start -->" in content:
            content = self.MEMORY_PATTERN.sub("", content).strip()

        # Get memory prompt from manager or fallback
        if self.memory_manager:
            memory_section = self.memory_manager.get_memory_prompt(
                self.language,
            )
        else:
            memory_section = ""

        return (
            (content + "\n\n" + memory_section).strip()
            if content
            else memory_section
        )

    def build(self) -> str:
        """Build the system prompt from markdown files.

        All files are optional. If no files can be loaded, returns the default prompt.

        Returns:
            Constructed system prompt string
        """
        # Determine which files to load
        files_to_load = (
            PromptConfig.DEFAULT_FILES
            if self.enabled_files is None
            else self.enabled_files
        )

        # Load all files (all are optional)
        for filename in files_to_load:
            self._load_file(filename)

        # Build language instruction — strengthened to reduce mixed-language output
        if self.language == "zh":
            lang_instruction = (
                "\n\n# 语言设置\n\n"
                "你必须使用中文回复用户。所有思考过程、分析、回答内容均须使用中文，"
                "禁止在回复中夹杂英文（专有名词和技术术语除外）。"
            )
        elif self.language == "en":
            lang_instruction = (
                "\n\n# Language Settings\n\n"
                "You MUST respond to the user in English. "
                "All reasoning, analysis, and responses must be in English."
            )
        else:
            lang_instruction = (
                f"\n\n# Language Settings\n\n"
                f"Please respond to the user in {self.language}."
            )

        if not self.prompt_parts:
            logger.warning("No content loaded from working directory")
            return DEFAULT_SYS_PROMPT + lang_instruction

        # Join all parts with double newlines
        final_prompt = "\n\n".join(self.prompt_parts)

        # Append explicit language instruction for LLM output
        final_prompt += lang_instruction

        logger.debug(
            "System prompt built from %d file(s), total length: %d chars",
            self.loaded_count,
            len(final_prompt),
        )

        return final_prompt


class SectionMerger:
    """Merge markdown content by ## sections with priority-based override.

    Usage:
        merger = SectionMerger()
        merger.add_layer("global", global_content, priority=0)
        merger.add_layer("user", user_content, priority=1)
        merger.add_layer("agent", agent_content, priority=2)
        result = merger.merge()
    """

    def __init__(self) -> None:
        self._layers: list[tuple[str, str, int]] = []

    def add_layer(self, name: str, content: str, priority: int) -> None:
        if content and content.strip():
            self._layers.append((name, content.strip(), priority))

    @staticmethod
    def _parse_sections(content: str) -> list[tuple[str, str]]:
        """Split markdown into (header, body) pairs by ## headers.

        Returns list of (section_name, full_section_text) tuples.
        A preamble (text before first ##) is stored as "(preamble)".
        """
        import re
        sections: list[tuple[str, str]] = []
        # Split on lines starting with ##
        parts = re.split(r'^(## .+)$', content, flags=re.MULTILINE)
        # parts[0] = preamble, then alternating header/body
        preamble = parts[0].strip()
        if preamble:
            sections.append(("(preamble)", preamble))
        for i in range(1, len(parts), 2):
            header = parts[i].strip()
            body = parts[i + 1].strip() if i + 1 < len(parts) else ""
            name = header.lstrip("#").strip()
            sections.append((name, f"{header}\n\n{body}"))
        return sections

    def merge(self) -> str:
        """Merge all layers, higher priority overrides same-name sections."""
        if not self._layers:
            return ""

        # Collect all section names across layers, preserving first-seen order
        section_order: list[str] = []
        # name → list of (priority, content) sorted desc by priority
        section_candidates: dict[str, list[tuple[int, str]]] = {}

        for _name, content, priority in self._layers:
            for section_name, section_text in self._parse_sections(content):
                if section_name not in section_candidates:
                    section_candidates[section_name] = []
                    section_order.append(section_name)
                section_candidates[section_name].append((priority, section_text))

        # For each section, pick highest priority version
        result_parts: list[str] = []
        for section_name in section_order:
            candidates = section_candidates[section_name]
            candidates.sort(key=lambda x: x[0], reverse=True)
            best = candidates[0][1]
            if best:
                result_parts.append(best)

        return "\n\n---\n\n".join(result_parts)


def _merge_three_layers(
    global_prompt: str,
    user_prompt: str,
    agent_prompt: str,
) -> str:
    """Merge three priority layers: global → user-level → agent-level.

    Uses SectionMerger for section-based fusion with priority override.
    """
    merger = SectionMerger()
    merger.add_layer("global", global_prompt, priority=0)
    merger.add_layer("user", user_prompt, priority=1)
    merger.add_layer("agent", agent_prompt, priority=2)
    return merger.merge()


def _apply_base_rules(prompt: str, base_rules: str) -> str:
    """把平台基座纪律置于结构文件（AGENTS.md/SOUL.md）之前。

    基座文本由调用方（react_agent）从 ``base_rules`` 模块取，**不来自工作区
    文件**，因此改平台纪律即刻对所有智能体生效，无需重建或迁移工作区。
    空串表示不注入（调用方降级路径）。永不抛异常。
    """
    if not base_rules:
        return prompt
    try:
        return f"{base_rules}{prompt}"
    except Exception:  # pragma: no cover - defensive
        return prompt


def build_system_prompt_from_working_dir(
    working_dir: Path | None = None,
    enabled_files: list[str] | None = None,
    agent_id: str | None = None,
    heartbeat_enabled: bool = False,
    language: str = "zh",
    memory_manager: BaseMemoryManager | None = None,
    global_workspace_dir: Path | None = None,
    global_workspace_dirs: list[Path] | None = None,
    user_workspace_dir: Path | None = None,
    base_rules: str = "",
) -> str:
    """
    Build system prompt by reading markdown files from working directory.

    This function constructs the system prompt by loading markdown files from
    the specified working directory (workspace_dir for multi-agent setup).
    These files define the agent's behavior, personality, and operational guidelines.

    The files to load are determined by the enabled_files parameter or
    agents.system_prompt_files configuration. If not configured, falls back to
    default files:
    - AGENTS.md - Detailed workflows, rules, and guidelines
    - SOUL.md - Core identity and behavioral principles
    - PROFILE.md - Agent identity and user profile

    All files are optional. If a file doesn't exist or can't be read, it will be
    skipped. If no files can be loaded, returns the default prompt.

    Args:
        working_dir: Directory to read markdown files from (if None, uses
            global WORKING_DIR for backward compatibility)
        enabled_files: List of filenames to load (if None, uses config or defaults)
        agent_id: Agent identifier to include in system prompt (optional)
        heartbeat_enabled: Whether heartbeat is enabled. When False, filters
            heartbeat section from AGENTS.md to avoid confusing instructions.
        language: Language code (``"zh"`` or ``"en"``) for memory prompt.
        memory_manager: Memory manager instance for generating memory prompts.
            If provided, uses its ``get_memory_prompt()`` method instead of
            the standalone function.

    Returns:
        str: Constructed system prompt from markdown files.
             If no files exist, returns the default prompt.

    Example:
        If working_dir contains AGENTS.md, SOUL.md and PROFILE.md, they will be combined:
        "# AGENTS.md\\n\\n...\\n\\n# SOUL.md\\n\\n...\\n\\n# PROFILE.md\\n\\n..."
    """
    from ..constant import WORKING_DIR
    from ..config import load_config

    # Use provided working_dir or fallback to global WORKING_DIR
    if working_dir is None:
        working_dir = Path(WORKING_DIR)

    # Load enabled files from parameter or config
    if enabled_files is None:
        # Use agent-specific config if agent_id provided
        if agent_id:
            from ..config.config import load_agent_config

            try:
                agent_config = load_agent_config(agent_id)
                enabled_files = agent_config.system_prompt_files
            except (ValueError, FileNotFoundError, ConfigurationException):
                # Agent not found in config, fallback to global config
                config = load_config()
                enabled_files = config.agents.system_prompt_files
        else:
            # Fallback to global config for backward compatibility
            config = load_config()
            enabled_files = config.agents.system_prompt_files

    # ── Resolve global template dirs for inheritance ──
    if global_workspace_dir is not None:
        # Backward compat: single-dir caller
        global_workspace_dirs = [global_workspace_dir]
    if not global_workspace_dirs:
        try:
            from .global_agent_utils import get_template_agents
            global_workspace_dirs = get_template_agents()
        except Exception:
            pass

    # ── Build three layers: global → user-level → agent-level ──
    # Global layer (lowest priority): from template agents
    global_prompt = ""
    if global_workspace_dirs:
        global_parts: list[str] = []
        for tpl_dir in global_workspace_dirs:
            if tpl_dir and tpl_dir.is_dir():
                g = PromptBuilder(
                    working_dir=tpl_dir,
                    enabled_files=enabled_files,
                    heartbeat_enabled=heartbeat_enabled,
                    language=language,
                    memory_manager=None,
                )
                part = g.build()
                if part:
                    global_parts.append(part)
        global_prompt = "\n\n".join(global_parts)

    # User-level layer (middle priority): from user workspace root
    user_prompt = ""
    if user_workspace_dir and user_workspace_dir.is_dir():
        u = PromptBuilder(
            working_dir=user_workspace_dir,
            enabled_files=enabled_files,
            heartbeat_enabled=heartbeat_enabled,
            language=language,
            memory_manager=None,
        )
        user_prompt = u.build() or ""

    # ── mtime cache check: skip rebuild if files unchanged ──
    cache_k = _cache_key(working_dir, enabled_files, heartbeat_enabled)
    _cache_stats["total"] += 1
    if cache_k in _prompt_cache:
        cached_prompt, cached_mtimes = _prompt_cache[cache_k]
        current_mtimes = _get_file_mtimes(working_dir, enabled_files)
        if current_mtimes == cached_mtimes:
            _cache_stats["hits"] += 1
            prompt = cached_prompt
            prompt = _merge_three_layers(global_prompt, user_prompt, prompt)
            # ── System-level file operation directive ──
            prompt += _get_file_operation_directive(language)
            prompt = _apply_base_rules(prompt, base_rules)
            if agent_id:
                identity_header = (
                    f"# Agent Identity\n\n"
                    f"Your agent id is `{agent_id}`. "
                    f"This is your unique identifier in the multi-agent system.\n\n"
                )
                return identity_header + prompt
            return prompt

    builder = PromptBuilder(
        working_dir=working_dir,
        enabled_files=enabled_files,
        heartbeat_enabled=heartbeat_enabled,
        language=language,
        memory_manager=memory_manager,
    )
    prompt = builder.build()
    _cache_stats["misses"] += 1

    # ── Merge three layers: global → user → agent (highest priority) ──
    prompt = _merge_three_layers(global_prompt, user_prompt, prompt)

    # ── System-level file operation directive ──
    prompt += _get_file_operation_directive(language)

    # ── Cache the result for next call ──
    current_mtimes = _get_file_mtimes(working_dir, enabled_files)
    _prompt_cache[cache_k] = (prompt, current_mtimes)

    # Platform base rules go on top of the structural files (not cached, so a
    # base-rules bump takes effect without invalidating the file mtime cache).
    prompt = _apply_base_rules(prompt, base_rules)

    # Add agent identity information at the beginning of the prompt
    if agent_id:
        identity_header = (
            f"# Agent Identity\n\n"
            f"Your agent id is `{agent_id}`. "
            f"This is your unique identifier in the multi-agent system.\n\n"
        )
        prompt = identity_header + prompt

    return prompt


def build_bootstrap_guidance(
    language: str = "zh",
) -> str:
    """Build bootstrap guidance message for first-time setup.

    Args:
        language: Language code (zh/en/ru)

    Returns:
        Formatted bootstrap guidance message
    """
    if language == "zh":
        return (
            "# 引导模式\n"
            "\n"
            "这是首次对话。请遵循以下规则：\n"
            "\n"
            "1. 如果用户问了具体问题，请先回答用户的问题。\n"
            "2. 回答完毕后，友好地询问用户如何称呼。\n"
            "3. 只进行简单对话，不要调用任何工具或创建文件。\n"
            "4. 保持简洁，不要过度探索。\n"
            "\n"
        )
    # en / ru / other — default to English
    return (
        "# Bootstrap Mode\n"
        "\n"
        "This is the first conversation. Please follow these rules:\n"
        "\n"
        "1. If the user asked a specific question, answer it first.\n"
        "2. After answering, politely ask how the user would like to be addressed.\n"
        "3. Keep the conversation simple and do NOT call any tools or create files.\n"
        "4. Keep it concise and avoid over-exploring.\n"
        "\n"
    )


def _get_active_model_info():
    """Resolve the active model's ModelInfo and model name.

    Tries agent-specific model first, then falls back to global.

    Returns:
        A ``(ModelInfo, model_name)`` tuple.  Both elements are *None*
        when the active model cannot be resolved.
    """
    try:
        from ..app.agent_context import get_current_agent_id
        from ..config.config import load_agent_config
        from ..providers.provider_manager import ProviderManager

        manager = ProviderManager.get_instance()

        # 与 model_factory 共用同一解析入口（用户全局偏好 → 智能体默认 →
        # 全局默认）。若两处各算各的，聊天用模型 A、多模态判断用模型 B，
        # 图片上传会出现"模型不支持"的误警告。
        active_slot = None
        try:
            agent_id = get_current_agent_id()
            from ..app.agent_context import get_current_username
            from ..app.routers.user_model_prefs import resolve_chat_model_slot

            active_slot = resolve_chat_model_slot(get_current_username(), agent_id)
        except Exception:
            pass

        if not active_slot:
            active = manager.get_active_model()
            if not active:
                return None, None
            provider_id, model_id = active.provider_id, active.model
        else:
            provider_id, model_id = active_slot

        provider = manager.get_provider(provider_id)
        if not provider:
            return None, None

        # agentscope>=2.0.11 模型配置合并：extra_models 属性已废弃（属性访问即抛
        # AttributeError），模型统一在 models 列表、条目自带多模态字段。旧写法在
        # for 头就炸、被 except 吞掉返回 (None, None) → 调用方 supports_multimodal
        # 恒 False → 用户图片块被剥 → 附件图片"解析失败"（2026-12-09 实锤）。
        candidates = list(provider.models)
        _extra = getattr(provider, "extra_models", None) or []
        candidates.extend(_extra)
        for m in candidates:
            if m.id == model_id:
                return m, model_id
        return None, None
    except Exception:
        return None, None


def get_active_model_supports_multimodal() -> bool:
    """Check if the current active model supports multimodal input."""
    model_info, _ = _get_active_model_info()
    if model_info is None:
        return False
    return bool(model_info.supports_multimodal)


def get_active_model_multimodal_raw() -> bool | None:
    """Return the effective multimodal capability flag for the active model.

    Checks ``supports_multimodal``, ``supports_image``, and
    ``supports_video`` — any of them being ``True`` means multimodal
    is confirmed.

    - ``True``: confirmed multimodal support (via any of the three flags)
    - ``False``: confirmed text-only (supports_multimodal is explicitly
      False and neither supports_image nor supports_video is True)
    - ``None``: unknown / not yet probed (all three are None)
    """
    model_info, _ = _get_active_model_info()
    if model_info is None:
        return None
    if model_info.supports_image or model_info.supports_video:
        return True
    return model_info.supports_multimodal


def build_multimodal_hint() -> str:
    """Build a short system-prompt snippet describing multimodal capability."""
    model_info, model_name = _get_active_model_info()
    if model_info is None:
        return ""
    return format_multimodal_hint(model_info, model_name)


def format_multimodal_hint(model_info, _model_name: str) -> str:
    """Format the multimodal hint string for the system prompt."""
    if (
        model_info.supports_image
        or model_info.supports_video
        or model_info.supports_multimodal is None
    ):
        return ""
    return (
        "It appears that you can only understand text content. "
        " Please honestly inform the user about this when "
        " their input includes multimodal information."
    )


_FILE_OPERATION_DIRECTIVE_ZH = (
    "\n\n---\n\n## [系统指令] 文件产出规范\n\n"
    "决定产出文件时**必须调用 `write_file` 实际写入**，不要只给路径。\n\n"
    "**何时产出**（按优先级，命中即产出）：\n"
    "- T1 用户明确要求（生成文件/导出/发我一份/保存为…）→ 必产出，**不受长度限制**。\n"
    "- T2 成文类任务（写作、报告、方案、清单、表格、邮件、总结、说明书）→ 产出。\n"
    "- T3 单条回复 > __THRESHOLD__ 字且属成文 → 产出。\n"
    "- T4 闲聊、问答、操作确认、代码片段、解释 → 直接回答，**不建文件**。\n\n"
    "**格式**：过程与交付默认 md；仅当用户**明确指定**格式（docx/pdf）时在交付那一刻转换一次。\n\n"
    "**落点**：**只给文件名**（如 `季度报告.md`）—— 目录由系统按会话自动规划"
    "（`files/2026-10/2026-10-22_任务名/`），**不要自己拼目录前缀**，也不要造多层目录。"
    "临时文件写 `.temp/`（系统自动清理）；用户要求保存/导出/指定路径、交付要发外部、"
    "需长期复用 → 写正式区，系统会落到本会话目录。**同名直接覆盖更新**，"
    "用户要求留版本才用 `_v2`。\n\n"
    "**引用产出文件**：回答里提到刚写的文件，就用 `write_file` 返回给你的那个**相对路径**"
    "（形如 `files/报告.md`），**绝不写服务器绝对路径**；预览与下载链接由系统自动挂在"
    "回答下方，**不要自己拼 URL**，也不要让用户去目录里手动找。\n\n"
    "**正文自带摘要**：交付报告/材料/文档时，回答正文必须给出文档的结构化内容"
    "摘要（核心结论、主要要点、关键数据），让用户不打开文件就能掌握全貌；"
    "不能只报路径加一两句概述。更新已有文件时，摘要覆盖全貌并注明本次更新点。\n\n"
    "**脚本**：优先内置工具与已装依赖；需额外依赖时脚本与产物都放 `files/.temp/`。\n"
)

_FILE_OPERATION_DIRECTIVE_EN = (
    "\n\n---\n\n## [System Directive] File Output Policy\n\n"
    "Producing a file means **calling `write_file`**, not suggesting a path.\n\n"
    "**When** (first match wins): **T1** the user asks for a file (generate/export/send me/"
    "save as…) → always, **no length limit**; **T2** document-shaped work (writing, report, "
    "plan, checklist, table, email, summary) → file; **T3** a reply over __THRESHOLD__ "
    "characters that is document-shaped → file; **T4** chat, Q&A, confirmations, code "
    "snippets → inline, **no file**.\n\n"
    "**Format**: `md` for process and deliverable; convert **once at delivery** only if the "
    "user **explicitly** names a format (docx/pdf).\n\n"
    "**Location**: give **just the file name** (`quarterly-report.md`) — the system plans the "
    "folder per session (`files/2026-10/2026-10-22_task-name/`), so **do not build folder "
    "prefixes yourself** and do not create nested levels. Scratch work goes to `.temp/` "
    "(auto-cleaned); use the permanent area when the user asks to save/export/download or "
    "names a path, the deliverable leaves for third parties, or it is for long-term reuse — "
    "the system lands it in this session's folder. **Same name = overwrite**; `name_v2` only "
    "if the user wants versions kept.\n\n"
    "**Referencing a produced file**: in your reply use the **relative path** `write_file` "
    "returned (shaped like `files/report.md`) and **never a server absolute path**; preview "
    "and download links are attached to the answer by the system, so **do not build URLs "
    "yourself** and do not tell the user to go look in the folder.\n\n"
    "**Scripts**: built-in tools and installed dependencies first; with extra dependencies, "
    "script and outputs stay in `files/.temp/`.\n"
)

_FILE_OPERATION_DIRECTIVE_RU = (
    "\n\n---\n\n## [Системная директива] Политика создания файлов\n\n"
    "Если создаёте файл, **обязательно вызовите `write_file` для фактической записи**, "
    "а не только предложите путь.\n\n"
    "**Когда создавать** (по приоритету, первое совпадение решает):\n"
    "- T1 Явная просьба (создай файл / экспортируй / пришли мне / сохрани как…) → файл обязателен, "
    "**без ограничения длины**.\n"
    "- T2 Документный результат (текст, отчёт, план, чек-лист, таблица, письмо, резюме, инструкция) "
    "→ создайте файл.\n"
    "- T3 Ответ длиннее __THRESHOLD__ символов и документный → создайте файл.\n"
    "- T4 Болтовня, вопросы-ответы, подтверждение действий, фрагменты кода, пояснения → ответ в чате, "
    "**файл не создавайте**.\n\n"
    "**Формат**: `md` по умолчанию и для процесса, и для результата; конвертация **один раз при выдаче**, "
    "только если пользователь **явно** запросил формат (docx/pdf).\n\n"
    "**Расположение**: указывайте **только имя файла** (`otchet.md`) — папку на сессию "
    "планирует система (`files/2026-10/2026-10-22_задача`), поэтому **не придумывайте "
    "префиксы папок сами** и не создавайте вложенность. Временное — в `.temp/` (очищается "
    "автоматически); в постоянную зону — если пользователь просит сохранить/экспортировать/"
    "скачать или указал путь, если результат уходит вовне либо нужно длительное "
    "переиспользование; система положит её в папку текущей сессии. "
    "**Файл с тем же именем просто перезаписывается**; `имя_v2` — только по просьбе о версиях.\n\n"
    "**Ссылка на созданный файл**: в ответе используйте **относительный путь**, возвращённый "
    "`write_file` (вида `files/report.md`), и **никогда — абсолютный путь сервера**; ссылки "
    "просмотра и загрузки система добавляет к ответу сама, поэтому **не составляйте URL "
    "вручную** и не отправляйте пользователя искать файл в папке.\n\n"
    "**Скрипты**: встроенные инструменты и установленные зависимости; при дополнительных зависимостях "
    "скрипт и результаты — только в `files/.temp/`.\n"
)


_BOOTSTRAP_GUIDANCE_TAG = "__COAPIS_BOOTSTRAP_GUIDANCE__"


def build_bootstrap_guidance_v2(
    language: str = "zh",
    attempt: int = 1,
    max_attempts: int = 3,
) -> str:
    """Build concise bootstrap guidance for first-time user setup.

    .. deprecated::
        This function injects tool-call directives and is no longer used.
        Use `get_bootstrap_prompt` from hooks.bootstrap instead.
        The v3 implementation (see bootstrap.py) no longer injects any
        message into agent memory. Instead, runner.py appends simple
        conversational prompts after streaming ends.
        
        Do NOT use this function as it may trigger unwanted tool calls.

    Args:
        language: Language code (zh/en).
        attempt: Current attempt number (1-based).
        max_attempts: Maximum allowed attempts.

    Returns:
        System-message text with the guidance tag prefix.
    """
    import warnings
    warnings.warn(
        "build_bootstrap_guidance_v2 is deprecated and should not be used. "
        "Use get_bootstrap_prompt from hooks.bootstrap instead.",
        DeprecationWarning,
        stacklevel=2,
    )
    
    remaining = max_attempts - attempt
    if language == "zh":
        if attempt == 1:
            tail = "回答末尾问一句用户怎么称呼、喜欢什么风格。"
        elif attempt == 2:
            tail = "回答末尾轻提一句上次的问题，换个说法。"
        else:
            tail = "最后一次，简短提一句，用户不答就不再问。"

        return (
            f"{_BOOTSTRAP_GUIDANCE_TAG}\n"
            f"[内部指令 — 禁止展示给用户] 首次引导({attempt}/{max_attempts})\n"
            f"规则：先完整回答问题。{tail}"
            "用户给了名字/偏好就更新PROFILE.md。"
            "用户明确拒绝或引导完成就创建`.bootstrap_completed`。"
        )
    # English
    if attempt == 1:
        tail_en = "At the end, casually ask what to call them and preferred style."
    elif attempt == 2:
        tail_en = "Drop a brief, differently-worded reminder at the end."
    else:
        tail_en = "Last attempt — very brief. If user doesn't engage, never ask again."

    return (
        f"{_BOOTSTRAP_GUIDANCE_TAG}\n"
        f"[Internal — do NOT show to user] Bootstrap ({attempt}/{max_attempts})\n"
        f"Rules: Answer fully first. {tail_en} "
        "Update PROFILE.md if user shares info. "
        "Create `.bootstrap_completed` when done or if user declines."
    )


def _file_output_min_chars() -> int:
    """T3 volume-fallback threshold, from ``agents.defaults.file_output_min_chars``.

    Read per call so config edits take effect without a restart. Falls back to
    200 on any problem (missing field, unreadable config, non-positive value).
    """
    try:
        from ..config import load_config

        value = int(load_config().agents.defaults.file_output_min_chars)
        return value if value > 0 else 200
    except Exception:  # pylint: disable=broad-except
        return 200


def _get_file_operation_directive(language: str = "zh") -> str:
    """Return the system-level file operation directive for the given language."""
    if language == "ru":
        text = _FILE_OPERATION_DIRECTIVE_RU
    elif language == "en":
        text = _FILE_OPERATION_DIRECTIVE_EN
    else:
        text = _FILE_OPERATION_DIRECTIVE_ZH
    return text.replace("__THRESHOLD__", str(_file_output_min_chars()))


__all__ = [
    "build_system_prompt_from_working_dir",
    "build_bootstrap_guidance",
    "build_bootstrap_guidance_v2",
    "_BOOTSTRAP_GUIDANCE_TAG",
    "build_multimodal_hint",
    "format_multimodal_hint",
    "get_active_model_supports_multimodal",
    "get_active_model_multimodal_raw",
    "PromptBuilder",
    "PromptConfig",
    "DEFAULT_SYS_PROMPT",
    "SYS_PROMPT",  # Backward compatibility
]
