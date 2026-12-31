# -*- coding: utf-8 -*-
# Copyright 2026 蜜蜂 & CoApis Contributors
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""Startup prewarm for user cron schedulers.

Root cause (2026-12-31 audit): user CronManagers were started lazily —
``load_default_agents()`` only *discovers* workspaces (lightweight objects,
runtime services explicitly NOT started), and the real ``workspace.start()``
(which registers the workspace CronManager with runner + channel_manager)
only ran when the user first hit an API/chat path. After a server restart
every scheduled job was silently dead until someone opened the cron page or
chatted, and missed fires are not backfilled (apscheduler misfire policy).

This module closes that gap at boot: scan ``WORKSPACES_DIR/*/crons/jobs.json``
and start the workspace for every user that has at least one *enabled* job.
Users without enabled jobs are skipped — starting a whole workspace (MCP,
channels, …) just for a disabled cron file would waste resources.

Escape hatch: ``COAPIS_CRON_PREWARM=0`` disables the whole thing.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Optional

from ...constant import WORKSPACES_DIR

logger = logging.getLogger(__name__)

# Per-user startup budget: workspace.start() touches MCP/channels and can
# hang on a bad network. One stuck user must not block the rest.
_PREWARM_TIMEOUT_SECONDS = 120


def _count_enabled_jobs(jobs_file: Path) -> Optional[int]:
    """Return the number of enabled jobs, or None when unreadable."""
    try:
        data = json.loads(jobs_file.read_text(encoding="utf-8"))
    except Exception:
        logger.warning(
            "Cron prewarm: unreadable jobs file %s", jobs_file, exc_info=True,
        )
        return None
    if not isinstance(data, dict):
        return None
    jobs = data.get("jobs")
    if not isinstance(jobs, list):
        return None
    # ``enabled`` defaults to True in CronJobSpec — mirror that here.
    return sum(
        1 for j in jobs
        if isinstance(j, dict) and j.get("enabled", True)
    )


async def prewarm_user_cron_schedulers(multi_agent_manager) -> int:
    """Start workspaces (and their cron schedulers) for users with enabled jobs.

    Returns the number of users prewarmed. Per-user errors are isolated so
    one broken workspace cannot take the whole prewarm (or boot) down.
    """
    if os.getenv("COAPIS_CRON_PREWARM", "1").strip().lower() in (
        "0", "false", "no",
    ):
        logger.info("Cron prewarm disabled via COAPIS_CRON_PREWARM=0")
        return 0
    if not WORKSPACES_DIR.exists():
        return 0

    started = 0
    failed = 0
    for user_dir in sorted(WORKSPACES_DIR.iterdir()):
        if not user_dir.is_dir() or user_dir.name.startswith("."):
            continue
        jobs_file = user_dir / "crons" / "jobs.json"
        if not jobs_file.exists():
            continue
        enabled = _count_enabled_jobs(jobs_file)
        if not enabled:
            # None = unreadable (already logged) or zero enabled jobs.
            continue
        username = user_dir.name
        try:
            ws = await asyncio.wait_for(
                multi_agent_manager.get_agent(
                    f"user:{username}", username=username,
                ),
                timeout=_PREWARM_TIMEOUT_SECONDS,
            )
            if ws is not None:
                started += 1
                logger.info(
                    "Cron prewarm: started scheduler for %s (%d enabled job(s))",
                    username,
                    enabled,
                )
        except Exception as exc:
            failed += 1
            logger.warning("Cron prewarm failed for %s: %s", username, exc)

    logger.info(
        "Cron prewarm complete: %d scheduler(s) started, %d failed",
        started,
        failed,
    )
    return started