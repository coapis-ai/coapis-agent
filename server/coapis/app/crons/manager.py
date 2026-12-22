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

import asyncio
import os
from pathlib import Path
from typing import Any

try:  # POSIX 文件锁；非 POSIX 平台退化为「无选举」
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore
import logging
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Union

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from coapis.compat.runtime_exceptions import ConfigurationException
from coapis.foundation.message_bus import MessageEvent, publish_message

from ...config import get_dream_cron

from ..console_push_store import append as push_store_append
from .executor import CronExecutor
from .heartbeat import (
    is_cron_expression,
    parse_heartbeat_cron,
    parse_heartbeat_every,
    run_heartbeat_once,
)
from .models import CronExecutionRecord, CronJobSpec, CronJobState
from .repo.base import BaseJobRepository

HEARTBEAT_JOB_ID = "_heartbeat"
DREAM_JOB_ID = "_dream"
CLEANUP_JOB_ID = "_cleanup"

logger = logging.getLogger(__name__)


@dataclass
class _Runtime:
    sem: asyncio.Semaphore


class CronManager:
    def __init__(
        self,
        *,
        repo: BaseJobRepository,
        runner: Any,
        channel_manager: Any,
        timezone: str = "UTC",  # pylint: disable=redefined-outer-name
        agent_id: Optional[str] = None,
        owner_user_id: Optional[str] = None,
    ):
        self._repo = repo
        self._runner = runner
        self._channel_manager = channel_manager
        self._agent_id = agent_id
        self._owner_user_id = owner_user_id
        self._scheduler = AsyncIOScheduler(timezone=timezone)
        self._executor = CronExecutor(
            runner=runner,
            channel_manager=channel_manager,
            owner_user_id=owner_user_id,
        )

        self._lock = asyncio.Lock()
        self._states: Dict[str, CronJobState] = {}
        self._rt: Dict[str, _Runtime] = {}
        self._started = False
        # Per-job execution history (bounded deque, max 50 per job)
        self._history: Dict[str, deque] = {}
        self._history_max = 50
        # 调度器选举锁句柄（POSIX flock），随进程退出由系统释放
        self._scheduler_lock: Any = None

    def _load_heartbeat_config(self) -> Dict[str, Any]:
        """Load heartbeat config from heartbeat.json for this agent."""
        from ..heartbeat import get_heartbeat_repo
        key = f"{self._owner_user_id}:{self._agent_id}" if self._owner_user_id else self._agent_id or ""
        return get_heartbeat_repo().get(key)

    def _acquire_scheduler_lock(self) -> bool:
        """Elect exactly one scheduler owner for this job store via a file lock.

        Returns True when this process may register jobs — either the lock was
        acquired, or the repository opted out of election (database-backed
        stores that share state across hosts). Returns False when another live
        process already holds the lock.
        """
        if fcntl is None:
            return True
        try:
            lock_path = self._repo.scheduler_lock_path()
        except Exception:  # pylint: disable=broad-except
            return True
        if lock_path is None:
            return True
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(lock_path, "a+", encoding="utf-8")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            handle.seek(0)
            handle.truncate(0)
            handle.write(str(os.getpid()))
            handle.flush()
            self._scheduler_lock = handle
            return True
        except OSError:
            return False

    async def start(self) -> None:
        async with self._lock:
            if self._started:
                return

            # 单调度器选举：同一份任务库只允许一个进程持有调度注册权。
            # 抢锁失败说明已有存活进程在调度这批任务——本进程照常提供接口，
            # 但不再注册任何 job，从根上杜绝同一任务被多进程重复触发
            # （uvicorn --reload 的重启窗口、多 worker、共享挂载目录的多容器
            # 都会踩到这个坑）。锁由操作系统随进程退出自动释放。
            if not self._acquire_scheduler_lock():
                logger.warning(
                    "CronManager: scheduling owned by another process for "
                    "agent_id=%s user_id=%s; serving API only, no jobs registered",
                    self._agent_id,
                    self._owner_user_id,
                )
                self._started = True
                return

            jobs_file = await self._repo.load()

            self._scheduler.start()
            for job in jobs_file.jobs:
                try:
                    await self._register_or_update(job)
                except Exception as e:  # pylint: disable=broad-except
                    logger.warning(
                        "Skipping invalid cron job during startup: "
                        "job_id=%s name=%s cron=%s error=%s",
                        job.id,
                        job.name,
                        job.schedule.cron,
                        repr(e),
                    )
                    if job.enabled:
                        disabled_job = job.model_copy(
                            update={"enabled": False},
                        )
                        await self._repo.upsert_job(disabled_job)
                        logger.warning(
                            "Auto-disabled invalid cron job: "
                            "job_id=%s name=%s",
                            job.id,
                            job.name,
                        )

            # Heartbeat: scheduled job when enabled in config
            hb = self._load_heartbeat_config()
            if hb.get("enabled", False):
                interval = hb.get("interval_seconds", 3600)
                trigger = IntervalTrigger(seconds=interval)
                self._scheduler.add_job(
                    self._heartbeat_callback,
                    trigger=trigger,
                    id=HEARTBEAT_JOB_ID,
                    replace_existing=True,
                )
                logger.info(
                    "Heartbeat job scheduled for agent %s: interval=%ss",
                    self._agent_id,
                    interval,
                )

            # Dream-based memory optimization: cron job from config
            dream_cron = get_dream_cron(self._agent_id)
            if dream_cron:
                try:
                    trigger = CronTrigger.from_crontab(
                        dream_cron,
                        timezone=self._scheduler.timezone,
                    )
                    self._scheduler.add_job(
                        self._dream_callback,
                        trigger=trigger,
                        id=DREAM_JOB_ID,
                        replace_existing=True,
                    )
                    logger.info(
                        f"Dream-based memory optimization job scheduled for "
                        f"agent {self._agent_id}: cron={dream_cron}",
                    )
                except Exception as e:  # pylint: disable=broad-except
                    logger.error(
                        f"Failed to schedule dream-based memory optimization"
                        f"for  agent {self._agent_id}: error={repr(e)}",
                    )

            # Scheduled data cleanup: runs daily at 2:00 AM (system-level only)
            if self._agent_id and "default" in self._agent_id.lower():
                try:
                    cleanup_cron = "0 2 * * *"  # 2:00 AM daily
                    trigger = CronTrigger.from_crontab(
                        cleanup_cron,
                        timezone=self._scheduler.timezone,
                    )
                    self._scheduler.add_job(
                        self._cleanup_callback,
                        trigger=trigger,
                        id=CLEANUP_JOB_ID,
                        replace_existing=True,
                    )
                    logger.info(
                        "Scheduled data cleanup job: agent=%s cron=%s",
                        self._agent_id,
                        cleanup_cron,
                    )
                except Exception as e:  # pylint: disable=broad-except
                    logger.error(
                        "Failed to schedule cleanup job for agent %s: %s",
                        self._agent_id,
                        repr(e),
                    )

            self._started = True

    async def stop(self) -> None:
        async with self._lock:
            if not self._started:
                return
            # 抢锁失败的进程只提供接口，调度器从未 start；此时调用 shutdown
            # 会抛 SchedulerNotRunningError，必须跳过。
            if getattr(self._scheduler, "running", False):
                try:
                    self._scheduler.shutdown(wait=False)
                except Exception:  # pylint: disable=broad-except
                    logger.debug("CronManager: scheduler shutdown skipped", exc_info=True)
            self._started = False

    # ----- read/state -----

    async def list_jobs(self) -> list[CronJobSpec]:
        return await self._repo.list_jobs()

    async def get_job(self, job_id: str) -> Optional[CronJobSpec]:
        return await self._repo.get_job(job_id)

    def get_state(self, job_id: str) -> CronJobState:
        return self._states.get(job_id, CronJobState())

    # ----- write/control -----

    async def create_or_replace_job(self, spec: CronJobSpec) -> None:
        async with self._lock:
            await self._repo.upsert_job(spec)
            if self._started:
                await self._register_or_update(spec)

    async def delete_job(self, job_id: str) -> bool:
        async with self._lock:
            if self._started and self._scheduler.get_job(job_id):
                self._scheduler.remove_job(job_id)
            self._states.pop(job_id, None)
            self._rt.pop(job_id, None)
            return await self._repo.delete_job(job_id)

    async def pause_job(self, job_id: str) -> None:
        async with self._lock:
            self._scheduler.pause_job(job_id)

    async def resume_job(self, job_id: str) -> None:
        async with self._lock:
            self._scheduler.resume_job(job_id)

    async def reschedule_heartbeat(self) -> None:
        """Reload heartbeat config and update or remove the heartbeat job.

        Note: CronManager should always be started during workspace
        initialization, so this method assumes self._started is True.
        """
        async with self._lock:
            if not self._started:
                logger.warning(
                    f"CronManager not started for agent {self._agent_id}, "
                    f"cannot reschedule heartbeat. This should not happen.",
                )
                return

            hb = self._load_heartbeat_config()

            # Remove existing heartbeat job if present
            if self._scheduler.get_job(HEARTBEAT_JOB_ID):
                self._scheduler.remove_job(HEARTBEAT_JOB_ID)

            # Add heartbeat job if enabled
            if hb.get("enabled", False):
                interval = hb.get("interval_seconds", 3600)
                trigger = IntervalTrigger(seconds=interval)
                self._scheduler.add_job(
                    self._heartbeat_callback,
                    trigger=trigger,
                    id=HEARTBEAT_JOB_ID,
                    replace_existing=True,
                )
                logger.info(
                    "heartbeat rescheduled: interval=%ss",
                    hb.get("interval_seconds", 3600),
                )
            else:
                logger.info("heartbeat disabled, job removed")

    async def reschedule_dream(self) -> None:
        """Reschedule the dream-based memory optimization job based on
        configuration.

        Note: CronManager should always be started during workspace
        initialization, so this method assumes self._started is True.
        """
        async with self._lock:
            if not self._started:
                logger.warning(
                    f"CronManager not started for agent {self._agent_id}, "
                    "cannot reschedule dream-based memory optimization."
                    "This should not happen.",
                )
                return

            # Check if dream-based memory optimization is enabled in config
            dream_cron = get_dream_cron(self._agent_id)

            # Remove existing job if any
            if self._scheduler.get_job(DREAM_JOB_ID):
                self._scheduler.remove_job(DREAM_JOB_ID)
                logger.info(
                    "Dream-based memory optimization job removed for "
                    f"agent {self._agent_id}",
                )

            # Add new job if cron expression is valid
            if dream_cron:
                try:
                    trigger = CronTrigger.from_crontab(
                        dream_cron,
                        timezone=self._scheduler.timezone,
                    )
                    self._scheduler.add_job(
                        self._dream_callback,
                        trigger=trigger,
                        id=DREAM_JOB_ID,
                        replace_existing=True,
                    )
                    logger.info(
                        "Dream-based memory optimization job rescheduled"
                        f"for agent {self._agent_id}: cron={dream_cron}",
                    )
                except Exception as e:  # pylint: disable=broad-except
                    logger.error(
                        "Failed to reschedule dream-based memory  "
                        f"optimization for agent {self._agent_id}: "
                        f"error={repr(e)}",
                    )
            else:
                logger.info(
                    "dream-based memory optimization disabled, job removed",
                )

    async def run_job(self, job_id: str) -> None:
        """Trigger a job to run in the background (fire-and-forget).

        Raises KeyError if the job does not exist.
        The actual execution happens asynchronously; errors are logged
        and reflected in the job state but NOT propagated to the caller.
        """
        job = await self._repo.get_job(job_id)
        if not job:
            raise KeyError(f"Job not found: {job_id}")
        logger.info(
            "cron run_job (async): job_id=%s channel=%s task_type=%s "
            "target_user_id=%s target_session_id=%s",
            job_id,
            job.dispatch.channel,
            job.task_type,
            (job.dispatch.target.user_id or "")[:40],
            (job.dispatch.target.session_id or "")[:40],
        )
        task = asyncio.create_task(
            self._execute_once(job, trigger_type="manual"),
            name=f"cron-run-{job_id}",
        )
        task.add_done_callback(lambda t: self._task_done_cb(t, job))

    async def run_job_once(self, job_id: str) -> dict:
        """Trigger immediate execution and return result.

        Used by the /run API endpoint for immediate (non-scheduled) execution.
        Returns a dict with execution status.
        """
        job = await self._repo.get_job(job_id)
        if not job:
            raise KeyError(f"Job not found: {job_id}")
        logger.info(
            "cron run_job_once (immediate): job_id=%s channel=%s task_type=%s",
            job_id,
            job.dispatch.channel,
            job.task_type,
        )
        try:
            await self._execute_once(job, trigger_type="manual")
            return {"status": "success", "job_id": job_id, "message": "Job executed successfully"}
        except Exception as e:
            logger.warning("cron run_job_once failed: job_id=%s error=%s", job_id, repr(e))
            return {"status": "error", "job_id": job_id, "error": repr(e)}

    # ----- callbacks -----

    def _task_done_cb(self, task: asyncio.Task, job: CronJobSpec) -> None:
        """Suppress and log exceptions from fire-and-forget tasks.

        On failure, push an error message to the console push store so
        the frontend can display it.
        """
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "cron background task %s failed: %s",
                task.get_name(),
                repr(exc),
            )
            # Push error to isolated cron session (not main chat)
            target_session_id = job.dispatch.target.session_id
            if target_session_id:
                import time
                cron_session_id = f"cron:{job.id}:{int(time.time())}"
                error_text = f"❌ Cron job [{job.name}] failed: {exc}"
                asyncio.ensure_future(
                    push_store_append(cron_session_id, error_text),
                )
            # 消息中心归集（2026-12-22 W2）：失败是用户不在现场也想知道的
            # 事，归集一条高优先级消息。console_push_store 原样保留——消息
            # 中心是独立模块，两条管道互不依赖。
            # 注意：本函数内有函数级 `import time`，此处一律用模块级
            # datetime 取时间戳，避免 UnboundLocalError。
            _run_tag = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
            publish_message(
                MessageEvent(
                    key=f"{job.id}:fail:{_run_tag}",
                    user=job.dispatch.target.user_id or "",
                    title=f"定时任务失败：{job.name}",
                    summary=repr(exc)[:200],
                    content=(
                        f"任务 ID：{job.id}\n"
                        f"智能体：{job.agent_id or 'default'}\n"
                        f"错误：{exc!r}"
                    ),
                    business_type="ai_agent_task",
                    status="failed",
                    priority="high",
                    source_type="cron",
                    source_ref=job.id or "",
                    extra={
                        "job_id": job.id,
                        "job_name": job.name,
                        "agent_id": job.agent_id,
                    },
                )
            )
        elif job.meta.get("notify_on_success"):
            # 成功归集默认关闭、任务元数据显式开启才归集：定时任务高频
            # 运行，全量归集会刷爆消息中心——归集规范：只归集值得回看的。
            _run_tag = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
            publish_message(
                MessageEvent(
                    key=f"{job.id}:done:{_run_tag}",
                    user=job.dispatch.target.user_id or "",
                    title=f"定时任务完成：{job.name}",
                    summary=f"定时任务 [{job.name}] 执行成功",
                    business_type="ai_agent_task",
                    status="completed",
                    priority="low",
                    source_type="cron",
                    source_ref=job.id or "",
                    extra={
                        "job_id": job.id,
                        "job_name": job.name,
                        "agent_id": job.agent_id,
                    },
                )
            )

    # ----- internal -----

    async def _register_or_update(self, spec: CronJobSpec) -> None:
        # Enforce owner_user_id: all jobs must target the owning user
        if (
            self._owner_user_id
            and spec.dispatch
            and spec.dispatch.target
            and spec.dispatch.target.user_id
            and spec.dispatch.target.user_id != self._owner_user_id
        ):
            logger.warning(
                "Cron job user_id mismatch: job_id=%s name=%s "
                "expected_owner=%s got=%s, auto-correcting",
                spec.id,
                spec.name,
                self._owner_user_id,
                spec.dispatch.target.user_id,
            )
            spec.dispatch.target.user_id = self._owner_user_id

        # Validate and build trigger first. If cron is invalid, fail fast
        # without mutating scheduler/runtime state.
        assert spec.id is not None, "Job must have an id"
        trigger = self._build_trigger(spec)

        # per-job concurrency semaphore
        self._rt[spec.id] = _Runtime(
            sem=asyncio.Semaphore(spec.runtime.max_concurrency),
        )

        # replace existing
        if self._scheduler.get_job(spec.id):
            self._scheduler.remove_job(spec.id)

        self._scheduler.add_job(
            self._scheduled_callback,
            trigger=trigger,
            id=spec.id,
            args=[spec.id],
            misfire_grace_time=spec.runtime.misfire_grace_seconds,
            replace_existing=True,
        )

        if not spec.enabled:
            self._scheduler.pause_job(spec.id)

        # update next_run
        aps_job = self._scheduler.get_job(spec.id)
        st = self._states.get(spec.id, CronJobState())
        st.next_run_at = aps_job.next_run_time if aps_job else None
        self._states[spec.id] = st

    def _build_trigger(self, spec: CronJobSpec) -> CronTrigger:
        # enforce 5 fields (no seconds)
        parts = [p for p in spec.schedule.cron.split() if p]
        if len(parts) != 5:
            raise ConfigurationException(
                message=(
                    f"cron must have 5 fields, "
                    f"got {len(parts)}: {spec.schedule.cron}"
                ),
            )

        minute, hour, day, month, day_of_week = parts
        return CronTrigger(
            minute=minute,
            hour=hour,
            day=day,
            month=month,
            day_of_week=day_of_week,
            timezone=spec.schedule.timezone,
        )

    def _build_heartbeat_trigger(
        self,
        every: str,
    ) -> Union[CronTrigger, IntervalTrigger]:
        """Build a trigger from the heartbeat *every* value.

        Returns CronTrigger for cron expressions,
        IntervalTrigger for interval strings.
        """
        if is_cron_expression(every):
            minute, hour, day, month, day_of_week = parse_heartbeat_cron(every)
            return CronTrigger(
                minute=minute,
                hour=hour,
                day=day,
                month=month,
                day_of_week=day_of_week,
            )
        interval_seconds = parse_heartbeat_every(every)
        return IntervalTrigger(seconds=interval_seconds)

    async def _scheduled_callback(self, job_id: str) -> None:
        job = await self._repo.get_job(job_id)
        if not job:
            return

        await self._execute_once(job)

        # refresh next_run
        aps_job = self._scheduler.get_job(job_id)
        st = self._states.get(job_id, CronJobState())
        st.next_run_at = aps_job.next_run_time if aps_job else None
        self._states[job_id] = st

    async def _heartbeat_callback(self) -> None:
        """Run one heartbeat (HEARTBEAT.md as query, optional dispatch)."""
        try:
            # Get workspace_dir from runner if available
            workspace_dir = None
            if hasattr(self._runner, "workspace_dir"):
                workspace_dir = self._runner.workspace_dir

            await run_heartbeat_once(
                runner=self._runner,
                channel_manager=self._channel_manager,
                agent_id=self._agent_id,
                workspace_dir=workspace_dir,
            )
        except asyncio.CancelledError:
            logger.info("heartbeat cancelled")
            raise
        except Exception:  # pylint: disable=broad-except
            logger.exception("heartbeat run failed")

    async def _dream_callback(self) -> None:
        """Nightly dream: four-step memory integration pipeline.

        1. Consolidate (L3) — the registry-backed ``memory_backend``
           (ReMeLightMemoryManager) consolidates AND records its own
           outcome row in the long-term ledger, so this callback must
           NOT record it again (duplicate row per night).
        2. Scan recent sessions for signals → memory_timelines
        3. Promote high-importance memories (≥0.9) → memory_timelines
        4. Maintenance: prune timeline rows older than 90 days

        Runs on the event loop thread (scheduler fires callbacks on the
        loop), so step 1 is awaited directly. Steps 2-4 are best-effort:
        a failure in any of them is logged and swallowed so the scheduler
        keeps firing (design: tech_docs/记忆系统整合设计方案.md §5.2).
        """
        user_id = self._owner_user_id or ""
        agent_id = self._agent_id
        t0 = time.monotonic()
        status = "error"

        # ── Step 1: consolidate ──
        try:
            mm = getattr(self._runner, "memory_backend", None)
            if mm is None or not callable(getattr(mm, "dream", None)):
                mm = self._runner.memory_manager
            if not callable(getattr(mm, "dream", None)):
                logger.error(
                    "Dream step1 skipped: no memory manager with dream() "
                    "(agent=%s user=%s)",
                    agent_id, user_id,
                )
            else:
                result = await mm.dream()
                status = result if isinstance(result, str) else "ok"
        except asyncio.CancelledError:
            logger.info("Dream task was cancelled")
            raise
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f"Dream step1 failed: {e}", exc_info=True)
            status = "error"

        # ── Step 2: signal scan ──
        signals = 0
        try:
            signals = self._promote_signals(user_id, agent_id)
        except Exception:
            logger.exception("Dream step2 (signal scan) failed: user=%s", user_id)

        # ── Step 3: promote high-importance memories ──
        promoted_memories = 0
        try:
            promoted_memories = self._promote_timeline_events(user_id, agent_id)
        except Exception:
            logger.exception(
                "Dream step3 (memory promotion) failed: user=%s", user_id
            )

        # ── Step 4: maintenance (90-day retention) ──
        pruned = 0
        try:
            from ...foundation.repository_factory import RepositoryFactory

            pruned = RepositoryFactory.get_memory_timeline_repository().maintain(
                retention_days=90
            )
        except Exception:
            logger.exception("Dream step4 (maintenance) failed: user=%s", user_id)

        dur_ms = int((time.monotonic() - t0) * 1000)
        logger.info(
            "Dream done: user=%s agent=%s status=%s signals=%d "
            "memories_promoted=%d pruned=%d (%d ms)",
            user_id, agent_id, status, signals, promoted_memories, pruned, dur_ms,
        )

    def _promote_signals(self, user_id: str, agent_id: str | None) -> int:
        """Dream step 3: scan recent session files, promote signals."""
        if not user_id:
            return 0
        from ...agents.memory.signal_extractor import extract_signals_from_session
        from ...constant import WORKSPACES_DIR
        from ...foundation.memory_timeline import TimelineEntry
        from ...foundation.repository_factory import RepositoryFactory

        sess_dir = WORKSPACES_DIR / user_id / "sessions"
        if not sess_dir.is_dir():
            return 0
        # Most recently touched transcripts first; cap the nightly workload.
        files = sorted(
            (p for p in sess_dir.rglob("*.json")),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:20]
        tl = RepositoryFactory.get_memory_timeline_repository()
        n = 0
        for f in files:
            for cand in extract_signals_from_session(f):
                tl.append(TimelineEntry(
                    user_id=user_id,
                    agent_id=agent_id,
                    session_id=f.stem,
                    signal_type=cand["signal_type"],
                    content=cand["content"],
                    source="dream_signal_scan",
                    importance=0.7,
                ))
                n += 1
        return n

    def _promote_timeline_events(self, user_id: str, agent_id: str | None) -> int:
        """Dream step 4: promote timeline events to memories (design section 6).

        Candidates: signal_type in {decision, preference, goal},
        importance >= ``KNOWLEDGE_PROMOTE_MIN_IMPORTANCE``, created within
        ``KNOWLEDGE_PROMOTE_DAYS`` days, promoted_at IS NULL.
        Each is written into the ledger with source="timeline"; successful
        rows are stamped ``promoted_at`` — the sole basis for promotion
        de-duplication (repeated dream runs never re-promote).
        """
        if not user_id:
            return 0
        from types import SimpleNamespace

        from ...agents.memory.signal_extractor import signal_to_category
        from ...foundation.hash_similarity import (
            PROMOTE_SIM_THRESHOLD,
            cosine_similarity,
            feature_vector,
        )
        from ...foundation.memory_repository import MemoryEntry
        from ...foundation.repository_factory import RepositoryFactory

        mem_repo = RepositoryFactory.get_memory_repository()
        tl = RepositoryFactory.get_memory_timeline_repository()
        # 准入尺子走 constant（COAPIS_KNOWLEDGE_PROMOTE_MIN_IMPORTANCE /
        # _DAYS），不拿仓库默认值当现状——历史上这两个数硬编码在 timeline 默认
        # 参数里，环境变量形同虚设。
        from ...constant import KNOWLEDGE_PROMOTE_DAYS, KNOWLEDGE_PROMOTE_MIN_IMPORTANCE

        candidates = tl.promotion_candidates(
            user_id=user_id,
            min_importance=KNOWLEDGE_PROMOTE_MIN_IMPORTANCE,
            max_age_days=KNOWLEDGE_PROMOTE_DAYS,
        )

        # Existing same-user memory pool for near-duplicate detection
        # (batch 3 weak semantics; D2 threshold 0.85).
        try:
            pool = mem_repo.list_entries(scope="user", user_id=user_id, limit=300)
        except Exception:
            logger.debug(
                "Similarity pool load failed (promotion continues): user=%s",
                user_id, exc_info=True,
            )
            pool = []
        pool_vecs = [
            (m, feature_vector(f"{m.title or ''} {m.content or ''}")) for m in pool
        ]

        ok_ids = []
        reinforced = 0
        for c in candidates:
            content = (c.get("content") or "").strip()
            if not content:
                continue
            title = content[:50]
            imp = min(1.0, max(0.0, float(c.get("importance") or 0.6)))

            # Near-duplicate check: reinforce existing entry, no new row.
            cand_vec = feature_vector(f"{title} {content}")
            best_m = None
            best_sim = 0.0
            for m, mv in pool_vecs:
                sim = cosine_similarity(cand_vec, mv)
                if sim > best_sim:
                    best_sim, best_m = sim, m
            if best_m is not None and best_sim >= PROMOTE_SIM_THRESHOLD:
                try:
                    mem_repo.update_importance(
                        best_m.id,
                        max(float(best_m.importance or 0.0), imp),
                    )
                    reinforced += 1
                except Exception:
                    logger.warning(
                        "Failed to reinforce memory %s: user=%s",
                        getattr(best_m, "id", "?"), user_id, exc_info=True,
                    )
                ok_ids.append(int(c["id"]))
                continue

            mem_repo.add(MemoryEntry(
                scope="user",
                user_id=user_id,
                agent_id=c.get("agent_id") or agent_id,
                category=signal_to_category(c.get("signal_type")),
                title=title,
                content=content,
                source="timeline",
                importance=imp,
                session_id=c.get("session_id"),
            ))
            ok_ids.append(int(c["id"]))
            # Track the freshly-added row so later candidates can dedupe.
            pool_vecs.append((SimpleNamespace(
                id=-1, title=title, content=content, importance=imp,
            ), cand_vec))
        if ok_ids:
            tl.mark_promoted(ok_ids, time.time())
            # 晋升落库后的收尾（方案 v3）：刷新文件投影 + 高分条目进共享层。
            # 历史缺口：晋升 100% 停在 scope=user，共享层 0 行 —— 平台宣传的
            # "共同进化"从来没有共享层；文件台账与 DB 也从未对齐。
            self._after_memory_promotion()
        if reinforced:
            logger.info(
                "Promotion reinforced %d near-duplicate(s) for user=%s",
                reinforced, user_id,
            )
        return len(ok_ids)

    def _after_memory_promotion(self) -> None:
        """晋升落库后的收尾：刷新文件投影 + 高分条目晋升到共享层。"""
        try:
            from ...foundation import knowledge_export

            stats = knowledge_export.export_from_db()
            logger.debug("Knowledge projection: %s", stats)
            shared = knowledge_export.promote_to_shared()
            logger.info("Shared-layer promotion: %s", shared)
        except Exception:
            logger.warning("post-promotion knowledge hook failed", exc_info=True)

    async def _cleanup_callback(self) -> None:
        """Run scheduled data cleanup — hot→warm→cold lifecycle for all users."""
        try:
            from ..cleanup import CleanupEngine
            from ...constant import WORKSPACES_DIR, WORKING_DIR

            workspaces_root = WORKSPACES_DIR
            data_root = WORKING_DIR

            total_archived = 0
            total_deleted = 0

            if workspaces_root.exists():
                for user_dir in sorted(workspaces_root.iterdir()):
                    if not user_dir.is_dir():
                        continue
                    try:
                        engine = CleanupEngine(workspace_dir=user_dir)
                        results = engine.run_full_cleanup(user_id=user_dir.name)
                        for stat in results:
                            total_archived += stat.items_archived
                            total_deleted += stat.items_deleted
                    except Exception as e:  # pylint: disable=broad-except
                        logger.warning(
                            "Cleanup failed for user %s: %s",
                            user_dir.name,
                            repr(e),
                        )

            logger.info(
                "Scheduled cleanup completed: users_archived=%d users_deleted=%d",
                total_archived,
                total_deleted,
            )

            # --- Heartbeat session cleanup ---
            # Keep only the most recent 10 heartbeat sessions per agent,
            # and delete any older than 7 days.
            self._cleanup_heartbeat_sessions(data_root)

        except asyncio.CancelledError:
            logger.info("Cleanup task was cancelled")
            raise
        except Exception as e:  # pylint: disable=broad-except
            logger.error(f"Scheduled cleanup failed: {e}", exc_info=True)

    def _cleanup_heartbeat_sessions(self, data_root: Path) -> None:
        """Clean up old heartbeat session files from tmp/heartbeat/.

        v0.5.2: Heartbeat sessions are now stored under tmp/heartbeat/{agent_id}/
        (or workspaces/{user}/chat/ for user-scoped heartbeats, which are
        cleaned by ChatManager). This method only cleans the tmp/ fallback path.

        Strategy:
        - Scan tmp/heartbeat/{agent_id}/ directories
        - Sort by timestamp (extracted from filename)
        - Keep the 10 most recent files per agent
        - Delete files older than 7 days
        """
        import time

        KEEP_RECENT = 10
        MAX_AGE_DAYS = 7
        max_age_ts = time.time() - (MAX_AGE_DAYS * 86400)

        tmp_heartbeat_dir = data_root / "tmp" / "heartbeat"
        if not tmp_heartbeat_dir.exists():
            return

        total_deleted = 0
        for agent_dir in tmp_heartbeat_dir.iterdir():
            if not agent_dir.is_dir():
                continue

            hb_files = list(agent_dir.glob("*_heartbeat--*.json"))
            if not hb_files:
                continue

            def _extract_ts(path: Path) -> float:
                name = path.stem
                try:
                    return float(name.rsplit("--", 1)[-1])
                except (ValueError, IndexError):
                    return path.stat().st_mtime

            hb_files.sort(key=_extract_ts, reverse=True)

            deleted = 0
            for i, f in enumerate(hb_files):
                ts = _extract_ts(f)
                if i < KEEP_RECENT:
                    continue
                if ts < max_age_ts:
                    try:
                        f.unlink()
                        deleted += 1
                    except OSError as e:
                        logger.warning("Failed to delete heartbeat session %s: %s", f, e)

            if deleted > 0:
                logger.info(
                    "Cleaned %d heartbeat sessions in %s",
                    deleted,
                    agent_dir,
                )
                total_deleted += deleted

        # Remove empty agent directories
        for agent_dir in tmp_heartbeat_dir.iterdir():
            if agent_dir.is_dir() and not any(agent_dir.iterdir()):
                agent_dir.rmdir()

        if total_deleted > 0:
            logger.info("Total heartbeat sessions cleaned: %d", total_deleted)

    # ----- execution history -----

    def _record_execution(
        self,
        job_id: str,
        status: str,
        duration_seconds: float,
        error: Optional[str] = None,
        trigger_type: str = "cron",
        task_type: str = "agent",
        dispatch_channel: Optional[str] = None,
    ) -> None:
        """Record one execution into the bounded per-job history deque."""
        record = CronExecutionRecord(
            job_id=job_id,
            run_at=datetime.now(timezone.utc),
            status=status,
            duration_seconds=round(duration_seconds, 3),
            error=error,
            trigger_type=trigger_type,
            task_type=task_type,
            dispatch_channel=dispatch_channel,
        )
        dq = self._history.get(job_id)
        if dq is None:
            dq = deque(maxlen=self._history_max)
            self._history[job_id] = dq
        dq.append(record)

    def get_history(
        self,
        job_id: str,
        limit: int = 20,
    ) -> List[CronExecutionRecord]:
        """Return the most recent execution records for a job."""
        dq = self._history.get(job_id)
        if not dq:
            return []
        items = list(dq)
        return items[-limit:]

    # ----- internal -----

    async def _execute_once(
        self,
        job: CronJobSpec,
        trigger_type: str = "cron",
    ) -> None:
        assert job.id is not None, "Job must have an id"
        rt = self._rt.get(job.id)
        if not rt:
            rt = _Runtime(sem=asyncio.Semaphore(job.runtime.max_concurrency))
            self._rt[job.id] = rt

        async with rt.sem:
            st = self._states.get(job.id, CronJobState())
            st.last_status = "running"
            self._states[job.id] = st
            _t0 = time.monotonic()

            try:
                await self._executor.execute(job)
                _elapsed = time.monotonic() - _t0
                st.last_status = "success"
                st.last_error = None
                self._record_execution(
                    job.id,
                    "success",
                    _elapsed,
                    trigger_type=trigger_type,
                    task_type=job.task_type,
                    dispatch_channel=job.dispatch.channel,
                )
                logger.info(
                    "cron _execute_once: job_id=%s status=success duration=%.2fs",
                    job.id,
                    _elapsed,
                )
            except asyncio.CancelledError:
                _elapsed = time.monotonic() - _t0
                st.last_status = "cancelled"
                st.last_error = "Job was cancelled"
                self._record_execution(
                    job.id,
                    "cancelled",
                    _elapsed,
                    error="Job was cancelled",
                    trigger_type=trigger_type,
                    task_type=job.task_type,
                    dispatch_channel=job.dispatch.channel,
                )
                logger.info(
                    "cron _execute_once: job_id=%s status=cancelled",
                    job.id,
                )
                raise
            except Exception as e:  # pylint: disable=broad-except
                _elapsed = time.monotonic() - _t0
                st.last_status = "error"
                st.last_error = repr(e)
                self._record_execution(
                    job.id,
                    "error",
                    _elapsed,
                    error=repr(e),
                    trigger_type=trigger_type,
                    task_type=job.task_type,
                    dispatch_channel=job.dispatch.channel,
                )
                logger.warning(
                    "cron _execute_once: job_id=%s status=error error=%s",
                    job.id,
                    repr(e),
                )
                raise
            finally:
                st.last_run_at = datetime.now(timezone.utc)
                self._states[job.id] = st
