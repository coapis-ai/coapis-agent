# -*- coding: utf-8 -*-
"""Security router skill-scanner handlers must read/write the APP CONFIG.

Regression for the 2026-12-30 audit finding: the page wrote an orphan
``DATA_DIR/config/security/skill_scanner.json`` while the runtime scanner
reads ``load_config().security.skill_scanner`` — every toggle looked saved
but was inert. The handlers now go through ``load_config``/``save_config``
(monkeypatched here to an in-memory fake, so no real config IO).
"""
from __future__ import annotations

import types

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from coapis.app.routers import security as sec_mod
from coapis.app.permissions.manager import PermissionManager
from coapis.config.config import SkillScannerConfig
from coapis.security.skill_scanner import is_skill_whitelisted


@pytest.fixture()
def env(monkeypatch):
    """Minimal app + in-memory app-config fake (no real config IO)."""
    app = FastAPI()

    @app.middleware("http")
    async def _identity(request: Request, call_next):
        request.state.username = "root"
        request.state.role = "admin"
        return await call_next(request)

    app.include_router(sec_mod.router)

    fake = types.SimpleNamespace(
        security=types.SimpleNamespace(
            skill_scanner=SkillScannerConfig(mode="warn", timeout=30, whitelist=[]),
        ),
    )
    saved: list = []
    monkeypatch.setattr(sec_mod, "load_config", lambda: fake)
    monkeypatch.setattr(sec_mod, "save_config", lambda cfg: saved.append(cfg))
    monkeypatch.setattr(
        PermissionManager, "_instance",
        types.SimpleNamespace(has_permission=lambda *a, **k: True),
    )
    yield TestClient(app), fake, saved


def test_get_reads_app_config(env):
    client, fake, _ = env
    fake.security.skill_scanner.mode = "off"
    r = client.get("/config/security/skill-scanner")
    assert r.status_code == 200
    assert r.json()["mode"] == "off"


def test_put_writes_app_config_and_runtime_sees_it(env):
    client, fake, saved = env
    r = client.put(
        "/config/security/skill-scanner",
        json={"mode": "off", "timeout": 60},
    )
    assert r.status_code == 200
    assert r.json()["mode"] == "off"
    # fake IS what load_config() returns -> the runtime reads the same object
    assert fake.security.skill_scanner.mode == "off"
    assert fake.security.skill_scanner.timeout == 60
    assert saved, "save_config must be called to persist"


def test_put_invalid_mode_rejected(env):
    client, fake, saved = env
    r = client.put("/config/security/skill-scanner", json={"mode": "bogus"})
    assert r.status_code == 400
    assert fake.security.skill_scanner.mode == "warn"  # unchanged
    assert not saved


def test_whitelist_add_visible_to_runtime_check(env):
    client, fake, saved = env
    r = client.post(
        "/config/security/skill-scanner/whitelist",
        json={"skill_name": "demo-skill"},
    )
    assert r.status_code == 200
    assert r.json()["whitelisted"] is True
    entry = fake.security.skill_scanner.whitelist[0]
    assert entry.skill_name == "demo-skill"
    assert entry.content_hash  # auto-derived when absent
    # runtime install-time check reads the same structure
    assert is_skill_whitelisted("demo-skill", cfg=fake.security.skill_scanner)


def test_whitelist_duplicate_is_noop(env):
    client, fake, _ = env
    client.post(
        "/config/security/skill-scanner/whitelist",
        json={"skill_name": "dup"},
    )
    r = client.post(
        "/config/security/skill-scanner/whitelist",
        json={"skill_name": "dup"},
    )
    assert r.json() == {"whitelisted": False, "skill_name": "dup"}
    assert len(fake.security.skill_scanner.whitelist) == 1


def test_whitelist_remove(env):
    client, fake, _ = env
    client.post(
        "/config/security/skill-scanner/whitelist",
        json={"skill_name": "rm-me"},
    )
    r = client.delete("/config/security/skill-scanner/whitelist/rm-me")
    assert r.json()["removed"] is True
    assert fake.security.skill_scanner.whitelist == []
    r2 = client.delete("/config/security/skill-scanner/whitelist/rm-me")
    assert r2.json()["removed"] is False


def test_whitelist_requires_skill_name(env):
    client, fake, _ = env
    r = client.post(
        "/config/security/skill-scanner/whitelist",
        json={"skill_name": "  "},
    )
    assert r.status_code == 400
