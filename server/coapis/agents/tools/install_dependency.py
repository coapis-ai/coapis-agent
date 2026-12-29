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

"""Install runtime dependencies into the shared runtime pool."""

import asyncio
import logging
import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Literal, Optional

from coapis.compat import TextBlock
from agentscope.tool import ToolResponse

from .registry import register_tool

logger = logging.getLogger(__name__)


def _shared_runtime_dir() -> Path:
    """Return the shared runtime directory from the environment."""
    return Path(os.environ.get("COAPIS_SHARED_RUNTIME_DIR", "/opt/coapis/shared_runtime"))


def _write_install_log(
    manager: str,
    package: str,
    version: Optional[str],
    success: bool,
    output: str,
) -> None:
    """Append an audit entry to the shared runtime install log."""
    log_file = _shared_runtime_dir() / "state" / "install.log"
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(
                f"{datetime.now().isoformat()} "
                f"[{'success' if success else 'failed'}] "
                f"{manager}: {package}"
                f"{f'=={version}' if version and manager == 'pip' else ''}"
                f"{f'@{version}' if version and manager == 'npm' else ''}\n"
                f"{output}\n---\n"
            )
    except Exception as e:
        logger.warning("Failed to write install log: %s", e)


@register_tool(
    name="install_dependency",
    description="安装 Python 或 Node 包到共享运行时池，安装后所有用户/容器可复用。",
    category="builtin",
    tags=["dependency", "package", "mcp", "runtime"],
)
async def install_dependency(
    package: str,
    manager: Literal["pip", "npm"] = "pip",
    version: Optional[str] = None,
    global_install: bool = True,
) -> ToolResponse:
    """Install a dependency into the shared runtime pool.

    Args:
        package: Package name, e.g. "requests" or "@gitee/mcp-server-gitee".
        manager: Package manager, either "pip" or "npm".
        version: Optional version, e.g. "1.1.0".
        global_install: For npm only, install globally so all users can use it.
            Ignored for pip because pip always installs to the shared user site.

    Returns:
        ToolResponse with the installation result and command output.
    """
    if manager not in ("pip", "npm"):
        return ToolResponse(
            content=[
                TextBlock(
                    type="text",
                    text="不支持的包管理器，仅支持 pip 或 npm。",
                ),
            ],
        )

    if not package or not isinstance(package, str):
        return ToolResponse(
            content=[
                TextBlock(
                    type="text",
                    text="包名必须是非空字符串。",
                ),
            ],
        )

    if manager == "pip":
        spec = f"{package}=={version}" if version else package
    else:
        spec = f"{package}@{version}" if version else package
        if not global_install:
            # hub 把 npm 钉进共享卷（-g + NPM_CONFIG_PREFIX），
            # 非全局装在多用户容器里没有隔离收益，一律按全局处理
            logger.info(
                "install_dependency: npm non-global install routed to shared prefix",
            )

    # 2026-12-27: 统一走 dep_hub——持久化落点、源解析链（镜像/离线）、
    # 并发锁、install_state 状态表、白名单治理全部继承
    from coapis.utils.dep_hub import install_package as _hub_install

    result = await _hub_install(spec, manager, timeout=300, actor="agent_tool")
    output = str(result.get("detail", ""))
    status = result.get("status")
    if status == "already_installed":
        text = f"{spec} 已安装（{manager}），跳过。"
    elif result.get("ok"):
        text = (
            f"成功安装 {spec}（通过 {manager}，来源={result.get('source')}）。\n{output}"
        )
    else:
        text = (
            f"安装 {spec} 失败（通过 {manager}，状态={status}）。\n{output}"
        )
    return ToolResponse(
        content=[TextBlock(type="text", text=text)],
    )
