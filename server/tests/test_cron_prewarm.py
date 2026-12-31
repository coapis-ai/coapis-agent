# -*- coding: utf-8 -*-
"""Startup cron prewarm tests (2026-12-31).

Root cause being locked: after a restart, user CronManagers only started on
first API/chat touch, so every scheduled job was silently dead until then
(missed fires are not backfilled). Prewarm must start schedulers for all
users with enabled jobs, skip everyone else, and isolate per-user failures.
"""
from __future__ import annotations

import json

import pytest

from coapis.app.crons import prewarm


class _FakeMAM:
    """Minimal MultiAgentManager stand-in recording get_agent calls."""

    def __init__(self, fail_for=()):
        self.requested = []
        self.fail_for = set(fail_for)

    async def get_agent(self, agent_id, username=None):
        self.requested.append((agent_id, username))
        if username in self.fail_for:
            raise RuntimeError("boom")
        return object()


def _write_jobs(root, username, jobs):
    d = root / username / "crons"
    d.mkdir(parents=True)
    (d / "jobs.json").write_text(
        json.dumps({"version": 1, "jobs": jobs}), encoding="utf-8"
    )


@pytest.mark.asyncio
async def test_starts_users_with_enabled_jobs(tmp_path, monkeypatch):
    monkeypatch.setattr(prewarm, "WORKSPACES_DIR", tmp_path)
    monkeypatch.delenv("COAPIS_CRON_PREWARM", raising=False)
    _write_jobs(tmp_path, "alice", [{"id": "j1", "enabled": True}])
    _write_jobs(tmp_path, "bob", [{"id": "j2", "enabled": False}])
    # ``enabled`` omitted → defaults to True (mirrors CronJobSpec).
    _write_jobs(tmp_path, "carol", [{"id": "j3"}])
    mam = _FakeMAM()
    started = await prewarm.prewarm_user_cron_schedulers(mam)
    assert started == 2
    assert {u for _, u in mam.requested} == {"alice", "carol"}
    assert ("user:alice", "alice") in mam.requested


@pytest.mark.asyncio
async def test_kill_switch(tmp_path, monkeypatch):
    monkeypatch.setattr(prewarm, "WORKSPACES_DIR", tmp_path)
    monkeypatch.setenv("COAPIS_CRON_PREWARM", "0")
    _write_jobs(tmp_path, "alice", [{"id": "j1", "enabled": True}])
    mam = _FakeMAM()
    assert await prewarm.prewarm_user_cron_schedulers(mam) == 0
    assert mam.requested == []


@pytest.mark.asyncio
async def test_per_user_failure_isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(prewarm, "WORKSPACES_DIR", tmp_path)
    monkeypatch.delenv("COAPIS_CRON_PREWARM", raising=False)
    _write_jobs(tmp_path, "alice", [{"id": "j1", "enabled": True}])
    _write_jobs(tmp_path, "bob", [{"id": "j2", "enabled": True}])
    mam = _FakeMAM(fail_for={"alice"})
    started = await prewarm.prewarm_user_cron_schedulers(mam)
    assert started == 1
    assert {u for _, u in mam.requested} == {"alice", "bob"}


@pytest.mark.asyncio
async def test_corrupt_jobs_file_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(prewarm, "WORKSPACES_DIR", tmp_path)
    monkeypatch.delenv("COAPIS_CRON_PREWARM", raising=False)
    d = tmp_path / "dave" / "crons"
    d.mkdir(parents=True)
    (d / "jobs.json").write_text("{not json", encoding="utf-8")
    mam = _FakeMAM()
    assert await prewarm.prewarm_user_cron_schedulers(mam) == 0
    assert mam.requested == []


@pytest.mark.asyncio
async def test_users_without_jobs_file_ignored(tmp_path, monkeypatch):
    monkeypatch.setattr(prewarm, "WORKSPACES_DIR", tmp_path)
    monkeypatch.delenv("COAPIS_CRON_PREWARM", raising=False)
    (tmp_path / "erin").mkdir()  # workspace dir but no crons/jobs.json
    mam = _FakeMAM()
    assert await prewarm.prewarm_user_cron_schedulers(mam) == 0
    assert mam.requested == []