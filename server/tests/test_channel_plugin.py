# -*- coding: utf-8 -*-
"""Tests for the channel plugin contract layer (Phase A).

Covers: descriptor closed-object validation, builtin/custom catalog
discovery, pilot channel.json descriptors (wecom/dingtalk/feishu/console),
identity-conflict pre-check, and the driver-SDK value types.
"""

import pytest

from coapis.app.channels.plugin import (
    CAPABILITIES,
    DESCRIPTOR_SCHEMA_VERSION,
    ChannelDeliveryError,
    ChannelMessage,
    ChannelPluginAdapter,
    ChannelPluginDescriptor,
    DescriptorError,
    DeliveryState,
    ReplyTarget,
    ResponsePolicy,
    build_claims,
    clear_catalog_cache,
    clear_claim_registry,
    get_catalog,
    get_descriptor,
    preflight_channel_conflicts,
    resolved_requires,
)
from coapis.app.channels.plugin.catalog import _auto_descriptor
from coapis.app.channels.dependencies import get_channel_dependencies
from coapis.app.channels.registry import BUILTIN_CHANNEL_KEYS, _BUILTIN_SPECS


@pytest.fixture(autouse=True)
def _clean_state():
    clear_catalog_cache()
    clear_claim_registry()
    yield
    clear_catalog_cache()
    clear_claim_registry()


def _valid_raw(**overrides):
    raw = {
        "schema_version": DESCRIPTOR_SCHEMA_VERSION,
        "channel_key": "demo_chan",
        "label": "Demo",
        "version": "1.0.0",
        "tier": "private",
        "process_mode": "in_process",
        "capabilities": ["commands"],
        "entrypoint": {"module": ".demo", "qualname": "DemoChannel"},
        "config_schema": {},
        "exclusive_resources": [],
        "requires": [],
    }
    raw.update(overrides)
    return raw


# ── Descriptor validation (closed object / closed enums) ──────────────


class TestDescriptorValidation:
    def test_valid_roundtrip(self):
        desc = ChannelPluginDescriptor.from_dict(_valid_raw())
        assert desc.channel_key == "demo_chan"
        assert desc.tier == "private"
        again = ChannelPluginDescriptor.from_dict(desc.to_dict())
        assert again.to_dict() == desc.to_dict()

    def test_unknown_top_level_key_rejected(self):
        with pytest.raises(DescriptorError, match="unknown top-level keys"):
            ChannelPluginDescriptor.from_dict(_valid_raw(extra=1))

    def test_unknown_config_field_key_rejected(self):
        raw = _valid_raw(config_schema={"x": {"type": "string", "bogus": 1}})
        with pytest.raises(DescriptorError, match="unknown keys"):
            ChannelPluginDescriptor.from_dict(raw)

    def test_bad_config_field_type_rejected(self):
        raw = _valid_raw(config_schema={"x": {"type": "datetime"}})
        with pytest.raises(DescriptorError, match="not in"):
            ChannelPluginDescriptor.from_dict(raw)

    def test_unsupported_schema_version_rejected(self):
        with pytest.raises(DescriptorError, match="unsupported schema_version"):
            ChannelPluginDescriptor.from_dict(_valid_raw(schema_version=2))

    def test_runner_process_rejected_with_phase_b_hint(self):
        with pytest.raises(DescriptorError, match="Phase B"):
            ChannelPluginDescriptor.from_dict(
                _valid_raw(process_mode="runner_process"),
            )

    @pytest.mark.parametrize("key", ["Wecom", "we-com", "", "1abc", "a" * 65])
    def test_bad_channel_key_rejected(self, key):
        with pytest.raises(DescriptorError, match="channel_key"):
            ChannelPluginDescriptor.from_dict(_valid_raw(channel_key=key))

    @pytest.mark.parametrize("version", ["1.0", "v1.0.0", "abc", ""])
    def test_bad_version_rejected(self, version):
        with pytest.raises(DescriptorError, match="version"):
            ChannelPluginDescriptor.from_dict(_valid_raw(version=version))

    def test_unknown_tier_rejected(self):
        with pytest.raises(DescriptorError, match="tier"):
            ChannelPluginDescriptor.from_dict(_valid_raw(tier="trusted"))

    def test_unknown_capability_rejected(self):
        with pytest.raises(DescriptorError, match="unknown capabilities"):
            ChannelPluginDescriptor.from_dict(
                _valid_raw(capabilities=["teleportation"]),
            )

    def test_duplicate_capability_rejected(self):
        with pytest.raises(DescriptorError, match="duplicate"):
            ChannelPluginDescriptor.from_dict(
                _valid_raw(capabilities=["commands", "commands"]),
            )

    def test_capabilities_vocabulary_is_closed(self):
        assert "streaming" in CAPABILITIES
        assert "proactive_send" in CAPABILITIES

    def test_empty_exclusive_fields_rejected(self):
        with pytest.raises(DescriptorError, match="non-empty list"):
            ChannelPluginDescriptor.from_dict(
                _valid_raw(
                    exclusive_resources=[{"namespace": "x", "fields": []}],
                ),
            )

    def test_bad_namespace_rejected(self):
        with pytest.raises(DescriptorError, match="namespace"):
            ChannelPluginDescriptor.from_dict(
                _valid_raw(
                    exclusive_resources=[
                        {"namespace": "Bad_Ns", "fields": ["a"]},
                    ],
                ),
            )

    def test_entrypoint_requires_module_and_qualname(self):
        with pytest.raises(DescriptorError, match="entrypoint"):
            ChannelPluginDescriptor.from_dict(
                _valid_raw(entrypoint={"module": ".demo", "qualname": ""}),
            )

    def test_secret_and_required_flags(self):
        raw = _valid_raw(
            config_schema={
                "token": {"type": "string", "required": True, "secret": True},
                "mode": {"type": "string"},
            },
        )
        desc = ChannelPluginDescriptor.from_dict(raw)
        assert [s.name for s in desc.required_config_fields()] == ["token"]
        assert [s.name for s in desc.secret_config_fields()] == ["token"]


# ── Builtin catalog ────────────────────────────────────────────────────


class TestBuiltinCatalog:
    def test_catalog_covers_all_builtin_specs(self):
        catalog = get_catalog()
        assert set(_BUILTIN_SPECS.keys()) <= set(catalog.keys())

    def test_builtin_keys_unchanged(self):
        # Regression lock: Phase A must not alter the built-in set.
        assert BUILTIN_CHANNEL_KEYS == frozenset(_BUILTIN_SPECS.keys())
        assert "console" in BUILTIN_CHANNEL_KEYS

    @pytest.mark.parametrize("key", ["wecom", "dingtalk", "feishu", "console"])
    def test_pilot_descriptor_loaded_from_channel_json(self, key):
        desc = get_descriptor(key)
        assert desc is not None, f"{key} missing from catalog"
        assert desc.version == "1.0.0"
        assert desc.tier == "official"
        assert desc.process_mode == "in_process"
        assert desc.config_schema, f"{key} channel.json has no config_schema"
        assert desc.channel_key == key

    def test_pilot_entrypoints_match_builtin_specs(self):
        for key in ("wecom", "dingtalk", "feishu", "console"):
            desc = get_descriptor(key)
            module, qualname = _BUILTIN_SPECS[key]
            assert desc.entrypoint.module == module
            assert desc.entrypoint.qualname == qualname

    def test_non_pilot_gets_auto_descriptor(self):
        desc = get_descriptor("telegram")
        assert desc is not None
        assert desc.version == "0.0.0"
        assert desc.tier == "official"
        module, qualname = _BUILTIN_SPECS["telegram"]
        assert desc.entrypoint.module == module
        assert desc.entrypoint.qualname == qualname

    def test_auto_descriptor_shape(self):
        desc = _auto_descriptor("mqtt", ".mqtt", "MQTTChannel")
        assert desc.channel_key == "mqtt"
        assert desc.capabilities == ()
        assert desc.exclusive_resources == ()

    def test_console_resolve_class(self):
        # console is dependency-free; safe to actually import.
        desc = get_descriptor("console")
        cls = desc.resolve_class()
        assert cls.channel == "console"

    def test_resolve_class_rejects_wrong_qualname(self):
        bad = ChannelPluginDescriptor.from_dict(
            _valid_raw(
                entrypoint={"module": ".console", "qualname": "NoSuchChannel"},
            ),
        )
        with pytest.raises(DescriptorError, match="has no"):
            bad.resolve_class()

    def test_resolved_requires_matches_dependencies(self):
        for key in ("wecom", "dingtalk", "feishu", "console"):
            desc = get_descriptor(key)
            assert resolved_requires(desc) == get_channel_dependencies(key)


class TestPilotDescriptorContent:
    def test_wecom_identity_and_secret(self):
        desc = get_descriptor("wecom")
        bot_id = desc.field_spec("bot_id")
        secret = desc.field_spec("secret")
        assert bot_id.required and not bot_id.secret
        assert secret.required and secret.secret
        assert [(e.namespace, e.fields) for e in desc.exclusive_resources] == [
            ("wecom-bot", ("bot_id",)),
        ]
        assert "streaming" in desc.capabilities

    def test_dingtalk_identity_and_secret(self):
        desc = get_descriptor("dingtalk")
        assert desc.field_spec("client_id").required
        assert desc.field_spec("client_secret").secret
        assert [(e.namespace, e.fields) for e in desc.exclusive_resources] == [
            ("dingtalk-app", ("client_id",)),
        ]
        assert "cards" in desc.capabilities

    def test_feishu_identity_and_secret(self):
        desc = get_descriptor("feishu")
        assert desc.field_spec("app_id").required
        assert desc.field_spec("app_secret").secret
        assert desc.field_spec("encrypt_key").secret
        assert [(e.namespace, e.fields) for e in desc.exclusive_resources] == [
            ("feishu-app", ("app_id",)),
        ]

    def test_console_has_no_exclusive_resource(self):
        desc = get_descriptor("console")
        assert desc.exclusive_resources == ()


# ── Conflict pre-check ─────────────────────────────────────────────────


class TestConflictPreflight:
    def _dingtalk_cfg(self, client_id, enabled=True):
        return {"dingtalk": {"enabled": enabled, "client_id": client_id}}

    def test_clean_first_agent(self):
        reports = preflight_channel_conflicts(
            self._dingtalk_cfg("ding-aaa"), "agent-a",
        )
        assert reports == []

    def test_same_identity_two_agents_conflicts(self):
        preflight_channel_conflicts(self._dingtalk_cfg("ding-aaa"), "agent-a")
        reports = preflight_channel_conflicts(
            self._dingtalk_cfg("ding-aaa"), "agent-b",
        )
        assert len(reports) == 1
        report = reports[0]
        assert report.channel_key == "dingtalk"
        assert report.namespace == "dingtalk-app"
        assert report.agent_id == "agent-b"
        assert report.other_agent_id == "agent-a"

    def test_different_identities_no_conflict(self):
        preflight_channel_conflicts(self._dingtalk_cfg("ding-aaa"), "agent-a")
        reports = preflight_channel_conflicts(
            self._dingtalk_cfg("ding-bbb"), "agent-b",
        )
        assert reports == []

    def test_same_agent_reregister_does_not_self_conflict(self):
        preflight_channel_conflicts(self._dingtalk_cfg("ding-aaa"), "agent-a")
        reports = preflight_channel_conflicts(
            self._dingtalk_cfg("ding-aaa"), "agent-a",
        )
        assert reports == []

    def test_wecom_bot_id_conflict(self):
        cfg = {"wecom": {"enabled": True, "bot_id": "bot-123456789"}}
        preflight_channel_conflicts(cfg, "agent-a")
        reports = preflight_channel_conflicts(cfg, "agent-b")
        assert len(reports) == 1
        assert reports[0].namespace == "wecom-bot"

    def test_disabled_channel_not_claimed(self):
        cfg = {"dingtalk": {"enabled": False, "client_id": "ding-aaa"}}
        preflight_channel_conflicts(cfg, "agent-a")
        reports = preflight_channel_conflicts(
            self._dingtalk_cfg("ding-aaa"), "agent-b",
        )
        assert reports == []

    def test_missing_identity_field_skipped(self):
        cfg = {"dingtalk": {"enabled": True}}  # no client_id
        assert build_claims(cfg, "agent-a") == []
        reports = preflight_channel_conflicts(cfg, "agent-a")
        assert reports == []

    def test_conflict_message_masks_identity(self):
        preflight_channel_conflicts(
            {"wecom": {"enabled": True, "bot_id": "bot-SECRET-1234567890"}},
            "agent-a",
        )
        reports = preflight_channel_conflicts(
            {"wecom": {"enabled": True, "bot_id": "bot-SECRET-1234567890"}},
            "agent-b",
        )
        msg = reports[0].message()
        assert "bot-SECRET-1234567890" not in msg
        assert "agent-a" in msg

    def test_malformed_config_never_raises(self):
        reports = preflight_channel_conflicts(
            {"wecom": "not-a-dict", "dingtalk": None}, "agent-a",
        )
        assert reports == []


# ── Custom channel.json discovery ──────────────────────────────────────


class TestCustomChannelJson:
    def test_valid_custom_descriptor_discovered(self, tmp_path, monkeypatch):
        from coapis import constant

        pkg = tmp_path / "demo_plugin"
        pkg.mkdir()
        (pkg / "channel.json").write_text(
            __import__("json").dumps(_valid_raw(channel_key="demo_custom")),
            encoding="utf-8",
        )
        monkeypatch.setattr(constant, "CUSTOM_CHANNELS_DIR", tmp_path)
        clear_catalog_cache()
        desc = get_descriptor("demo_custom")
        assert desc is not None
        assert desc.tier == "private"

    def test_invalid_custom_descriptor_skipped(self, tmp_path, monkeypatch):
        from coapis import constant

        pkg = tmp_path / "bad_plugin"
        pkg.mkdir()
        (pkg / "channel.json").write_text(
            __import__("json").dumps(
                _valid_raw(channel_key="bad_chan", process_mode="runner_process"),
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(constant, "CUSTOM_CHANNELS_DIR", tmp_path)
        clear_catalog_cache()
        # Broken plugin must not break the catalog or boot.
        assert get_descriptor("bad_chan") is None
        assert "telegram" in get_catalog()

    def test_missing_custom_dir_is_fine(self, tmp_path, monkeypatch):
        from coapis import constant

        monkeypatch.setattr(constant, "CUSTOM_CHANNELS_DIR", tmp_path / "nope")
        clear_catalog_cache()
        assert "console" in get_catalog()


# ── Driver SDK value types ─────────────────────────────────────────────


class TestSDK:
    def test_delivery_state_values(self):
        assert DeliveryState.SENT == "sent"
        assert DeliveryState.FAILED == "failed"
        assert DeliveryState.UNKNOWN == "unknown"

    def test_definitive_error(self):
        err = ChannelDeliveryError.definitive("rejected by platform")
        assert err.outcome == "definitive"
        assert err.state == DeliveryState.FAILED

    def test_unknown_error_stays_unknown(self):
        err = ChannelDeliveryError.unknown("timeout mid-flight")
        assert err.outcome == "unknown"
        assert err.state == DeliveryState.UNKNOWN

    def test_invalid_outcome_rejected(self):
        with pytest.raises(ValueError):
            ChannelDeliveryError("x", outcome="maybe")

    def test_reply_target_roundtrip(self):
        target = ReplyTarget(user_id="u-1", session_id="s-1", channel="wecom")
        decoded = ReplyTarget.decode(target.encode())
        assert decoded == target

    def test_reply_target_decode_garbage_returns_none(self):
        assert ReplyTarget.decode("not-a-target") is None
        assert ReplyTarget.decode("") is None
        assert ReplyTarget.decode(None) is None

    def test_reply_target_unknown_version_returns_none(self):
        assert ReplyTarget.decode("coapis-target:v2:abc") is None

    def test_response_policy_defaults(self):
        policy = ResponsePolicy()
        assert policy.streaming is False
        assert policy.prefix == ""
        assert policy.text_merge_delay_ms == 0

    def test_channel_message_defaults(self):
        msg = ChannelMessage(message_id="m1", channel="console", sender_id="u")
        assert msg.content == ""
        assert msg.is_group is False
        assert msg.received_at > 0
        assert msg.native is None


class _FakeChannel:
    channel = "fake"

    def __init__(self, send_error=None, to_handle=None):
        self._send_error = send_error
        self._to_handle = to_handle
        self.sent = []

    async def send(self, to_handle, text, meta=None):
        if self._send_error:
            raise self._send_error
        self.sent.append((to_handle, text))

    def to_handle_from_target(self, user_id, session_id=""):
        if self._to_handle is None:
            raise AttributeError
        return self._to_handle


class TestAdapter:
    def _desc(self, **kw):
        return ChannelPluginDescriptor.from_dict(_valid_raw(**kw))

    @pytest.mark.asyncio
    async def test_send_success_returns_sent(self):
        fake = _FakeChannel()
        adapter = ChannelPluginAdapter(fake, self._desc())
        state = await adapter.send("h", "hi")
        assert state == DeliveryState.SENT
        assert fake.sent == [("h", "hi")]

    @pytest.mark.asyncio
    async def test_send_error_is_unknown_not_definitive(self):
        fake = _FakeChannel(send_error=RuntimeError("boom"))
        adapter = ChannelPluginAdapter(fake, self._desc())
        with pytest.raises(ChannelDeliveryError) as ei:
            await adapter.send("h", "hi")
        # Existing channels cannot confirm delivery state -> stay unknown.
        assert ei.value.outcome == "unknown"
        assert ei.value.state == DeliveryState.UNKNOWN

    @pytest.mark.asyncio
    async def test_send_keeps_declared_classification(self):
        fake = _FakeChannel(
            send_error=ChannelDeliveryError.definitive("rejected"),
        )
        adapter = ChannelPluginAdapter(fake, self._desc())
        with pytest.raises(ChannelDeliveryError) as ei:
            await adapter.send("h", "hi")
        assert ei.value.outcome == "definitive"

    def test_resolve_target_prefers_channel_router(self):
        fake = _FakeChannel(to_handle="wecom:group:abc")
        adapter = ChannelPluginAdapter(fake, self._desc())
        assert adapter.resolve_target("u", "s") == "wecom:group:abc"

    def test_resolve_target_falls_back_to_encoded(self):
        fake = _FakeChannel()  # router raises AttributeError
        adapter = ChannelPluginAdapter(fake, self._desc())
        handle = adapter.resolve_target("u-1", "s-1")
        assert handle.startswith(ReplyTarget.PREFIX)
        decoded = ReplyTarget.decode(handle)
        assert decoded.user_id == "u-1"
        assert decoded.channel == "demo_chan"

    def test_response_policy_from_capabilities(self):
        desc = self._desc(capabilities=["streaming", "commands"])
        adapter = ChannelPluginAdapter(_FakeChannel(), desc)
        assert adapter.response_policy().streaming is True
