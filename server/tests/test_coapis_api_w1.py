# -*- coding: utf-8 -*-
"""W1 验收测试：coapis_api_keys 密钥体系 + 验 key 依赖 + 白名单契约.

验收口径（社区版执行方案 W1）：无 key/错 key/停用 key/过期 key → 401；
合法 key 通过依赖进入业务（占位端点 200）；密钥生成符合 §3.1 规范。
DB 访问通过 monkeypatch keys 模块函数隔离（mini-app + TestClient 惯例，
同 test_external_auth.py）。
"""

import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import coapis.constant as constant_mod
from coapis.app.coapis_api import keys as keys_mod
from coapis.app.coapis_api.router import router


class _FakeKey:
    def __init__(self, enabled=True, expires_at=None, map_users=False):
        self.id = "k1"
        self.name = "OA 智能客服"
        self.scene_id = "scene-1"
        self.owner_user = "svc_oa"
        self.map_users = map_users
        self.enabled = enabled
        self.expires_at = expires_at
        self.ip_whitelist = ""
        self.origin_whitelist = ""
        self.rate_limit_per_min = None


@pytest.fixture()
def client():
    app = FastAPI()
    app.include_router(router)
    # 与 _app.py 同一 handler（单一来源）：open 错误顶层 {"error": ...}
    from starlette.exceptions import HTTPException as StarletteHTTPException

    from coapis.app.coapis_api.deps import shaped_http_exception_handler

    app.add_exception_handler(StarletteHTTPException, shaped_http_exception_handler)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _stub_store(monkeypatch):
    """默认：store 返回合法启用 key；touch  no-op。各用例按需覆写."""
    monkeypatch.setattr(keys_mod, "get_by_plain", lambda plain: _FakeKey())
    monkeypatch.setattr(keys_mod, "touch_last_used", lambda key_id: None)


def test_missing_key_401(client):
    r = client.get("/coapisapi/v1/scene")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_api_key"


def test_invalid_key_401(client, monkeypatch):
    monkeypatch.setattr(keys_mod, "get_by_plain", lambda plain: None)
    r = client.get("/coapisapi/v1/scene", headers={"X-API-Key": "cak-deadbeef"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_api_key"


def test_disabled_key_401(client, monkeypatch):
    monkeypatch.setattr(keys_mod, "get_by_plain", lambda plain: _FakeKey(enabled=False))
    r = client.get("/coapisapi/v1/scene", headers={"X-API-Key": "cak-x"})
    assert r.status_code == 401


def test_expired_key_401(client, monkeypatch):
    monkeypatch.setattr(
        keys_mod, "get_by_plain", lambda plain: _FakeKey(expires_at=time.time() - 10)
    )
    r = client.get("/coapisapi/v1/scene", headers={"X-API-Key": "cak-x"})
    assert r.status_code == 401


def test_valid_key_passes_dependency(client):
    r = client.get("/coapisapi/v1/scene", headers={"X-API-Key": "cak-valid"})
    assert r.status_code == 200
    body = r.json()
    assert body["scene_id"] == "scene-1"
    assert body["key_name"] == "OA 智能客服"


def test_generate_key_format():
    plain, key_hash, prefix, row_id = keys_mod.generate_api_key()
    assert plain.startswith("cak-")
    assert len(plain) == 4 + keys_mod.KEY_BODY_LEN == 47
    assert key_hash == keys_mod.sha256_hex(plain)
    assert len(key_hash) == 64
    assert prefix == plain[:8]
    assert row_id


def test_generate_key_random():
    a = keys_mod.generate_api_key()[0]
    b = keys_mod.generate_api_key()[0]
    assert a != b


def test_whitelist_contract():
    """/api/coapisapi/v1 必须在 PUBLIC_PREFIXES（中间件放行，认证由路由依赖负责）."""
    assert "/api/coapisapi/v1" in constant_mod.PUBLIC_PREFIXES


def test_router_prefix_contract():
    paths = {r.path for r in router.routes}
    assert "/coapisapi/v1/scene" in paths