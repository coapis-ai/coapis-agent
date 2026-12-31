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

"""Channel plugin descriptor — the metadata contract for channels.

Phase A of the channel-plugin plan (analysis/2026-12-31-QwenPaw频道升级
分析与CoApis借鉴方案.md).  A descriptor is the closed-object JSON document
(``channel.json``) that declares what a channel plugin is, what it needs,
what it can do, and which resources it claims exclusively.

Design rules borrowed from the QwenPaw channel descriptor contract:

* **Closed objects** — unknown keys are rejected, not ignored, so typos
  fail loudly at load time instead of silently changing behaviour.
* **Closed enums** — ``tier``, ``process_mode`` and ``capabilities`` come
  from fixed vocabularies; adding a value is a deliberate schema change.
* **Versioned** — ``schema_version`` is pinned; unknown versions are a
  hard error rather than a best-effort parse.

Phase A supports ``process_mode == "in_process"`` only.  ``runner_process``
is reserved for Phase B and is rejected here with an explicit message.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Tuple

# ── Contract vocabulary (closed sets) ──────────────────────────────────

DESCRIPTOR_SCHEMA_VERSION = 1

#: Trust tiers.  ``official`` = shipped in-repo / signed by the vendor,
#: ``community`` = third-party published, ``private`` = local custom.
TIERS: Tuple[str, ...] = ("official", "community", "private")

#: Process modes.  Phase A ships in-process only; runner_process is a
#: Phase B reservation and MUST be rejected with a clear error.
SUPPORTED_PROCESS_MODES: Tuple[str, ...] = ("in_process",)
RESERVED_PROCESS_MODES: Tuple[str, ...] = ("runner_process",)

#: Closed capability vocabulary.  Capabilities are declarations for the
#: console UI and dependency resolution; they are never guessed.
CAPABILITIES: frozenset = frozenset({
    "streaming",        # incremental reply streaming (_STREAMABLE_TYPES)
    "media",            # media_dir / file upload-download support
    "proactive_send",   # manager.send_text can reach this channel
    "commands",         # CommandRegistry control commands (/stop etc.)
    "qr_auth",          # QR-code login flow
    "cards",            # interactive card messages
    "webhook",          # inbound HTTP webhook endpoint
    "markdown",         # native markdown rendering
    "mention",          # @-mention gating
    "session_rotation",  # /new session switching
})

_CONFIG_FIELD_TYPES: frozenset = frozenset({
    "string", "bool", "int", "float", "list", "object",
})

_CONFIG_FIELD_KEYS: frozenset = frozenset({
    "type", "required", "secret", "default", "description",
})

_TOP_LEVEL_KEYS: frozenset = frozenset({
    "schema_version", "channel_key", "label", "description", "version",
    "tier", "process_mode", "capabilities", "entrypoint", "config_schema",
    "exclusive_resources", "requires",
})

_CHANNEL_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_NAMESPACE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


class DescriptorError(ValueError):
    """Raised when a channel.json descriptor fails validation."""


# ── Value objects ──────────────────────────────────────────────────────

@dataclass(frozen=True)
class ConfigFieldSpec:
    """One declarative config field of a channel plugin."""

    name: str
    type: str = "string"
    required: bool = False
    secret: bool = False
    default: Any = None
    description: str = ""

    @classmethod
    def from_dict(cls, name: str, raw: Any) -> "ConfigFieldSpec":
        if not isinstance(raw, dict):
            raise DescriptorError(
                f"config_schema.{name}: must be an object, "
                f"got {type(raw).__name__}",
            )
        unknown = set(raw) - _CONFIG_FIELD_KEYS
        if unknown:
            raise DescriptorError(
                f"config_schema.{name}: unknown keys {sorted(unknown)} "
                f"(closed object; allowed: {sorted(_CONFIG_FIELD_KEYS)})",
            )
        ftype = str(raw.get("type", "string"))
        if ftype not in _CONFIG_FIELD_TYPES:
            raise DescriptorError(
                f"config_schema.{name}: type {ftype!r} not in "
                f"{sorted(_CONFIG_FIELD_TYPES)}",
            )
        return cls(
            name=name,
            type=ftype,
            required=bool(raw.get("required", False)),
            secret=bool(raw.get("secret", False)),
            default=raw.get("default"),
            description=str(raw.get("description", "")),
        )


@dataclass(frozen=True)
class ExclusiveResource:
    """A resource identity this channel claims exclusively.

    ``fields`` are config field names whose values form the identity
    (e.g. wecom claims namespace ``wecom-bot`` on field ``bot_id``).
    Two enabled channels of the same namespace claiming the same value
    in different agents is a conflict — the pre-check reports it before
    any connection is attempted.
    """

    namespace: str
    fields: Tuple[str, ...]

    @classmethod
    def from_dict(cls, raw: Any) -> "ExclusiveResource":
        if not isinstance(raw, dict):
            raise DescriptorError(
                f"exclusive_resources entry: must be an object, "
                f"got {type(raw).__name__}",
            )
        unknown = set(raw) - {"namespace", "fields"}
        if unknown:
            raise DescriptorError(
                f"exclusive_resources entry: unknown keys {sorted(unknown)}",
            )
        namespace = str(raw.get("namespace", ""))
        if not _NAMESPACE_RE.match(namespace):
            raise DescriptorError(
                f"exclusive_resources entry: namespace {namespace!r} "
                f"invalid (want lowercase/digits/dashes)",
            )
        fields_raw = raw.get("fields")
        if not isinstance(fields_raw, list) or not fields_raw:
            raise DescriptorError(
                f"exclusive_resources entry [{namespace}]: "
                f"'fields' must be a non-empty list",
            )
        fields = tuple(str(f) for f in fields_raw)
        if len(set(fields)) != len(fields):
            raise DescriptorError(
                f"exclusive_resources entry [{namespace}]: duplicate fields",
            )
        return cls(namespace=namespace, fields=fields)


@dataclass(frozen=True)
class Entrypoint:
    """Where the channel class lives.

    ``module`` is relative to the ``coapis.app.channels`` package for
    built-ins (leading dot, e.g. ``.wecom``) or an absolute module path
    for custom plugins.
    """

    module: str
    qualname: str


@dataclass(frozen=True)
class ChannelPluginDescriptor:
    """Validated channel plugin descriptor (immutable)."""

    schema_version: int
    channel_key: str
    label: str
    version: str
    entrypoint: Entrypoint
    tier: str = "official"
    process_mode: str = "in_process"
    description: str = ""
    capabilities: Tuple[str, ...] = ()
    config_schema: Tuple[ConfigFieldSpec, ...] = ()
    exclusive_resources: Tuple[ExclusiveResource, ...] = ()
    requires: Tuple[str, ...] = ()

    # ── construction ──────────────────────────────────────────────

    @classmethod
    def from_dict(cls, raw: Any) -> "ChannelPluginDescriptor":
        if not isinstance(raw, dict):
            raise DescriptorError(
                f"descriptor: must be an object, got {type(raw).__name__}",
            )
        unknown = set(raw) - _TOP_LEVEL_KEYS
        if unknown:
            raise DescriptorError(
                f"descriptor: unknown top-level keys {sorted(unknown)} "
                f"(closed object; allowed: {sorted(_TOP_LEVEL_KEYS)})",
            )

        schema_version = raw.get("schema_version")
        if not isinstance(schema_version, int) or isinstance(schema_version, bool):
            raise DescriptorError(
                f"descriptor: schema_version must be an int, "
                f"got {schema_version!r}",
            )
        if schema_version != DESCRIPTOR_SCHEMA_VERSION:
            raise DescriptorError(
                f"descriptor: unsupported schema_version "
                f"{schema_version} (this build understands "
                f"{DESCRIPTOR_SCHEMA_VERSION})",
            )

        channel_key = str(raw.get("channel_key", ""))
        if not _CHANNEL_KEY_RE.match(channel_key):
            raise DescriptorError(
                f"descriptor: channel_key {channel_key!r} invalid "
                f"(want ^[a-z][a-z0-9_]{{0,63}}$)",
            )

        version = str(raw.get("version", ""))
        if not _VERSION_RE.match(version):
            raise DescriptorError(
                f"descriptor: version {version!r} invalid "
                f"(want X.Y.Z)",
            )

        tier = str(raw.get("tier", "official"))
        if tier not in TIERS:
            raise DescriptorError(
                f"descriptor[{channel_key}]: tier {tier!r} not in {TIERS}",
            )

        process_mode = str(raw.get("process_mode", "in_process"))
        if process_mode in RESERVED_PROCESS_MODES:
            raise DescriptorError(
                f"descriptor[{channel_key}]: process_mode "
                f"{process_mode!r} is not supported in this build "
                f"(Phase B reservation); supported: "
                f"{SUPPORTED_PROCESS_MODES}",
            )
        if process_mode not in SUPPORTED_PROCESS_MODES:
            raise DescriptorError(
                f"descriptor[{channel_key}]: process_mode {process_mode!r} "
                f"not in {SUPPORTED_PROCESS_MODES}",
            )

        caps_raw = raw.get("capabilities", [])
        if not isinstance(caps_raw, list):
            raise DescriptorError(
                f"descriptor[{channel_key}]: capabilities must be a list",
            )
        capabilities = tuple(str(c) for c in caps_raw)
        if len(set(capabilities)) != len(capabilities):
            raise DescriptorError(
                f"descriptor[{channel_key}]: duplicate capabilities",
            )
        bad_caps = [c for c in capabilities if c not in CAPABILITIES]
        if bad_caps:
            raise DescriptorError(
                f"descriptor[{channel_key}]: unknown capabilities "
                f"{bad_caps} (closed vocabulary: {sorted(CAPABILITIES)})",
            )

        entry_raw = raw.get("entrypoint")
        if not isinstance(entry_raw, dict):
            raise DescriptorError(
                f"descriptor[{channel_key}]: entrypoint must be an object",
            )
        ep_unknown = set(entry_raw) - {"module", "qualname"}
        if ep_unknown:
            raise DescriptorError(
                f"descriptor[{channel_key}]: entrypoint unknown keys "
                f"{sorted(ep_unknown)}",
            )
        module = str(entry_raw.get("module", ""))
        qualname = str(entry_raw.get("qualname", ""))
        if not module or not qualname:
            raise DescriptorError(
                f"descriptor[{channel_key}]: entrypoint needs non-empty "
                f"'module' and 'qualname'",
            )

        cfg_raw = raw.get("config_schema", {})
        if not isinstance(cfg_raw, dict):
            raise DescriptorError(
                f"descriptor[{channel_key}]: config_schema must be an object",
            )
        config_schema = tuple(
            ConfigFieldSpec.from_dict(name, spec)
            for name, spec in cfg_raw.items()
        )

        ex_raw = raw.get("exclusive_resources", [])
        if not isinstance(ex_raw, list):
            raise DescriptorError(
                f"descriptor[{channel_key}]: exclusive_resources "
                f"must be a list",
            )
        exclusive = tuple(ExclusiveResource.from_dict(e) for e in ex_raw)

        req_raw = raw.get("requires", [])
        if not isinstance(req_raw, list) or not all(
            isinstance(r, str) for r in req_raw
        ):
            raise DescriptorError(
                f"descriptor[{channel_key}]: requires must be a list of "
                f"strings",
            )

        return cls(
            schema_version=schema_version,
            channel_key=channel_key,
            label=str(raw.get("label", channel_key)),
            version=version,
            entrypoint=Entrypoint(module=module, qualname=qualname),
            tier=tier,
            process_mode=process_mode,
            description=str(raw.get("description", "")),
            capabilities=capabilities,
            config_schema=config_schema,
            exclusive_resources=exclusive,
            requires=tuple(req_raw),
        )

    @classmethod
    def from_json_file(cls, path: Any) -> "ChannelPluginDescriptor":
        import json
        from pathlib import Path

        p = Path(path)
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - report, never crash boot
            raise DescriptorError(f"{p}: unreadable descriptor: {exc}") from exc
        try:
            return cls.from_dict(raw)
        except DescriptorError as exc:
            raise DescriptorError(f"{p}: {exc}") from exc

    # ── queries ───────────────────────────────────────────────────

    def field_spec(self, name: str) -> ConfigFieldSpec | None:
        for spec in self.config_schema:
            if spec.name == name:
                return spec
        return None

    def secret_config_fields(self) -> Tuple[ConfigFieldSpec, ...]:
        return tuple(s for s in self.config_schema if s.secret)

    def required_config_fields(self) -> Tuple[ConfigFieldSpec, ...]:
        return tuple(s for s in self.config_schema if s.required)

    def resolve_class(self):
        """Import and return the channel class declared by this descriptor.

        Raises ``DescriptorError`` when the module cannot be imported or
        the object is not a ``BaseChannel`` subtype whose ``channel``
        attribute matches ``channel_key``.
        """
        import importlib

        from ..base import BaseChannel

        package = "coapis.app.channels"
        try:
            mod = importlib.import_module(
                self.entrypoint.module, package=package,
            )
        except Exception as exc:  # noqa: BLE001
            raise DescriptorError(
                f"descriptor[{self.channel_key}]: cannot import "
                f"{self.entrypoint.module!r}: {exc}",
            ) from exc
        cls = getattr(mod, self.entrypoint.qualname, None)
        if cls is None:
            raise DescriptorError(
                f"descriptor[{self.channel_key}]: module "
                f"{self.entrypoint.module!r} has no "
                f"{self.entrypoint.qualname!r}",
            )
        if not (
            isinstance(cls, type)
            and issubclass(cls, BaseChannel)
            and cls is not BaseChannel
        ):
            raise DescriptorError(
                f"descriptor[{self.channel_key}]: "
                f"{self.entrypoint.qualname} is not a BaseChannel subtype",
            )
        actual = getattr(cls, "channel", None)
        if actual != self.channel_key:
            raise DescriptorError(
                f"descriptor[{self.channel_key}]: class channel attribute "
                f"is {actual!r}, descriptor key mismatch",
            )
        return cls

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "channel_key": self.channel_key,
            "label": self.label,
            "description": self.description,
            "version": self.version,
            "tier": self.tier,
            "process_mode": self.process_mode,
            "capabilities": list(self.capabilities),
            "entrypoint": {
                "module": self.entrypoint.module,
                "qualname": self.entrypoint.qualname,
            },
            "config_schema": {
                s.name: {
                    "type": s.type,
                    "required": s.required,
                    "secret": s.secret,
                    **({"default": s.default} if s.default is not None else {}),
                    **({"description": s.description} if s.description else {}),
                }
                for s in self.config_schema
            },
            "exclusive_resources": [
                {"namespace": e.namespace, "fields": list(e.fields)}
                for e in self.exclusive_resources
            ],
            "requires": list(self.requires),
        }
