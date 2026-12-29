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

from __future__ import annotations

import logging
import sys
import time

import click

from ..utils.stdio import ensure_standard_streams

# On Windows, force UTF-8 for stdout/stderr so cron and other commands
# can handle Chinese and other non-ASCII (Linux is UTF-8 by default).
if sys.platform == "win32":
    ensure_standard_streams()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass

# pylint: disable=wrong-import-position

logger = logging.getLogger(__name__)
# Store init timings so app_cmd can re-log after setting log level to debug.
_init_timings: list[tuple[str, float]] = []
_t0_main = time.perf_counter()
_init_timings.append(("main.py loaded", 0.0))


def _record(label: str, elapsed: float) -> None:
    _init_timings.append((label, elapsed))
    logger.debug("%.3fs %s", elapsed, label)


# Timed imports below: order and placement are intentional (E402/C0413).
_t = time.perf_counter()
from ..config.utils import read_last_api  # noqa: E402

_record("..config.utils", time.perf_counter() - _t)

_t = time.perf_counter()
from ..__version__ import __version__  # noqa: E402

_record("..__version__", time.perf_counter() - _t)

_total = time.perf_counter() - _t0_main
_init_timings.append(("(total imports)", _total))
logger.debug("%.3fs (total imports)", _total)


def log_init_timings() -> None:
    """Emit init timing debug lines after setup_logger(debug) in app_cmd."""
    for label, elapsed in _init_timings:
        logger.debug("%.3fs %s", elapsed, label)


class LazyGroup(click.Group):
    """Click group that supports lazy loading of subcommands."""

    def __init__(self, *args, lazy_subcommands=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.lazy_subcommands = lazy_subcommands or {}

    def list_commands(self, ctx):
        """Return all command names (both eager and lazy)."""
        base = super().list_commands(ctx)
        return sorted(set(base) | set(self.lazy_subcommands.keys()))

    def get_command(self, ctx, cmd_name):
        """Get command, loading lazily if needed."""
        # Try eager commands first
        cmd = super().get_command(ctx, cmd_name)
        if cmd is not None:
            return cmd

        # Try lazy commands
        if cmd_name in self.lazy_subcommands:
            module_path, attr_name, label = self.lazy_subcommands[cmd_name]
            _t = time.perf_counter()
            try:
                module = __import__(module_path, fromlist=[attr_name])
                cmd = getattr(module, attr_name)
                _record(label, time.perf_counter() - _t)
                # Cache for next time
                self.add_command(cmd, cmd_name)
                return cmd
            except Exception as e:
                logger.error(f"Failed to load command '{cmd_name}': {e}")
                return None

        return None


@click.group(
    cls=LazyGroup,
    context_settings={"help_option_names": ["-h", "--help"]},
    lazy_subcommands={
        "acp": ("coapis.cli.acp_cmd", "acp_cmd", ".acp_cmd"),
        "app": ("coapis.cli.app_cmd", "app_cmd", ".app_cmd"),
        "channels": (
            "coapis.cli.channels_cmd",
            "channels_group",
            ".channels_cmd",
        ),
        "channel": (
            "coapis.cli.channels_cmd",
            "channels_group",
            ".channels_cmd",
        ),
        "daemon": ("coapis.cli.daemon_cmd", "daemon_group", ".daemon_cmd"),
        "deps": ("coapis.cli.deps_cmd", "deps_group", ".deps_cmd"),
        "chats": ("coapis.cli.chats_cmd", "chats_group", ".chats_cmd"),
        "chat": ("coapis.cli.chats_cmd", "chats_group", ".chats_cmd"),
        "clean": ("coapis.cli.clean_cmd", "clean_cmd", ".clean_cmd"),
        "cron": ("coapis.cli.cron_cmd", "cron_group", ".cron_cmd"),
        "env": ("coapis.cli.env_cmd", "env_group", ".env_cmd"),
        "init": ("coapis.cli.init_cmd", "init_cmd", ".init_cmd"),
        "models": (
            "coapis.cli.providers_cmd",
            "models_group",
            ".providers_cmd",
        ),
        "skills": ("coapis.cli.skills_cmd", "skills_group", ".skills_cmd"),
        "uninstall": (
            "coapis.cli.uninstall_cmd",
            "uninstall_cmd",
            ".uninstall_cmd",
        ),
        "desktop": ("coapis.cli.desktop_cmd", "desktop_cmd", ".desktop_cmd"),
        "update": ("coapis.cli.update_cmd", "update_cmd", ".update_cmd"),
        "shutdown": (
            "coapis.cli.shutdown_cmd",
            "shutdown_cmd",
            ".shutdown_cmd",
        ),
        "auth": ("coapis.cli.auth_cmd", "auth_group", ".auth_cmd"),
        "agents": ("coapis.cli.agents_cmd", "agents_group", ".agents_cmd"),
        "agent": ("coapis.cli.agents_cmd", "agents_group", ".agents_cmd"),
        "plugin": (
            "coapis.cli.plugin_commands",
            "plugin",
            ".plugin_commands",
        ),
        "task": ("coapis.cli.task_cmd", "task_cmd", ".task_cmd"),
        "doctor": ("coapis.cli.doctor_cmd", "doctor_cmd", ".doctor_cmd"),
        "admin": ("coapis.cli.admin_cmd", "admin_group", ".admin_cmd"),
        "migrate": ("coapis.cli.migrate_cmd", "migrate_cmd", ".migrate_cmd"),
    },
)
@click.version_option(version=__version__, prog_name="CoApis")
@click.option("--host", default=None, help="API Host")
@click.option(
    "--port",
    default=None,
    type=int,
    help="API Port",
)
@click.pass_context
def cli(ctx: click.Context, host: str | None, port: int | None) -> None:
    """CoApis CLI."""
    # default from last run if not provided
    last = read_last_api()
    if host is None or port is None:
        if last:
            host = host or last[0]
            port = port or last[1]

    # final fallback
    host = host or "127.0.0.1"
    port = port or 8088

    ctx.ensure_object(dict)
    ctx.obj["host"] = host
    ctx.obj["port"] = port
