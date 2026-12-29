"""Fail-closed locks for inbound SSO secret resolution (2026-12-29 P1-1).

Baseline: before the fix, resolve_login_secret fell back to a published dev
default secret when nothing was configured — anyone knowing the public default
could forge inbound login signatures.
"""
import pytest

from coapis.app import external_identity
from coapis.app import external_login_core as core


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("COAPIS_SSO_SECRET", raising=False)
    monkeypatch.delenv("EXTERNAL_SSO_SECRET", raising=False)


def test_legacy_scheme_raises_when_unconfigured(monkeypatch):
    monkeypatch.setattr(
        core, "EXTERNAL_SSO_SECRET", "default_secret_key_community")
    with pytest.raises(core.LoginSecretNotConfigured):
        core.resolve_login_secret(None, "legacy")


def test_model_a_scheme_raises_when_unconfigured(monkeypatch):
    monkeypatch.setattr(
        core, "EXTERNAL_SSO_SECRET", "default_secret_key_community")
    with pytest.raises(core.LoginSecretNotConfigured):
        core.resolve_login_secret(None, "model_a")


def test_system_shared_secret_wins(monkeypatch):
    monkeypatch.setattr(
        core, "EXTERNAL_SSO_SECRET", "default_secret_key_community")
    secret, source = core.resolve_login_secret(
        {"shared_secret": "s3cret"}, "legacy")
    assert secret == "s3cret"
    assert source == "system_shared_secret"


def test_env_secret_legacy(monkeypatch):
    monkeypatch.setattr(
        core, "EXTERNAL_SSO_SECRET", "default_secret_key_community")
    monkeypatch.setenv("COAPIS_SSO_SECRET", "env-secret")
    secret, source = core.resolve_login_secret(None, "legacy")
    assert secret == "env-secret"
    assert source == "env_COAPIS_SSO_SECRET"


def test_global_env_secret_model_a(monkeypatch):
    monkeypatch.setattr(core, "EXTERNAL_SSO_SECRET", "global-secret")
    secret, source = core.resolve_login_secret(None, "model_a")
    assert secret == "global-secret"
    assert source == "env_global"


def test_identity_resolve_secret_fail_closed(monkeypatch):
    monkeypatch.setattr(
        external_identity, "EXTERNAL_SSO_SECRET",
        "default_secret_key_community")
    with pytest.raises(core.LoginSecretNotConfigured):
        external_identity.resolve_secret({})


def test_identity_resolve_secret_per_system_ok(monkeypatch):
    monkeypatch.setattr(
        external_identity, "EXTERNAL_SSO_SECRET",
        "default_secret_key_community")
    assert external_identity.resolve_secret(
        {"shared_secret": "per-system"}) == "per-system"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))