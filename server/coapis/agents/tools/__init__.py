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
from coapis.compat.tools import (
    execute_python_code,
    view_text_file,
    write_text_file,
)

# ── Plugin registry: auto-register all builtin tools ──
from .registry import register_tool, get_registered_tools, get_tool_names, apply_tool_descriptions
from ._auto_register import register_all_builtin_tools
register_all_builtin_tools()

# ── Apply tool descriptions from data pack (language-aware) ──
try:
    apply_tool_descriptions("zh")
except Exception:
    pass

# ── 门面导出 ─────────────────────────────────────────────────────────
# 调用方（memory/proactive/proactive_responder 等）按 `from ...tools import X`
# 取用这些工具函数；此前门面缺失导致 `import coapis.agents.memory` 整链 ImportError。
# 刻意放在 register_all_builtin_tools() 之后：_auto_register 只扫 sys.modules，
# 提前导入会改变 registry 的注册集合，放在后面可保持既有注册行为不变。
from .browser_control import browser_use
from .desktop_screenshot import desktop_screenshot
from .file_io import read_file
from .shell import execute_shell_command

__all__ = [
    "execute_python_code",
    "view_text_file",
    "write_text_file",
    "register_tool",
    "get_registered_tools",
    "get_tool_names",
    # 门面导出（见上方注释）
    "browser_use",
    "desktop_screenshot",
    "read_file",
    "execute_shell_command",
]
