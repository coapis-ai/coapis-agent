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

"""Generic channel identity-conflict pre-check.

Generalises the wecom-only ``_WECOM_BOT_OWNER`` startup check into a
descriptor-driven mechanism: channels declare ``exclusive_resources``
in their ``channel.json`` (wecom → ``bot_id``, dingtalk → ``client_id``,
feishu → ``app_id``), and the pre-check compares the claims of all
agents in this process before any connection is attempted.

**Advisory by design (Phase A).**  The pre-check logs and registers
claims; it never blocks channel creation.  Runtime conflict handling
(still owned by each channel's ``from_config``) is untouched.  This
keeps the change purely additive.

Claim lifecycle note: claims live for the process lifetime, mirroring
``_WECOM_BOT_OWNER``.  After a workspace eviction + rebuild the same
agent re-registers its claims (replaced, never self-conflicting).
Stale claims from evicted agents can produce false-positive *warnings*
until the process restarts — acceptable for an advisory log, and
Phase B ties claim lifecycle to channel start/stop properly.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .catalog import get_catalog
from .descriptor import ChannelPluginDescriptor

# (channel_key, namespace) -> claims registered across agents
_REGISTRY: Dict[Tuple[str, str], List["IdentityClaim"]] = {}
_REGISTRY_LOCK = threading.Lock()


def _mask(value: str) -> str:
    """Mask an identity value for logs (identifiers, never full secrets)."""
    if not value:
        return ""
    if len(value) <= 8:
        return "***"
    return f"{value[:4]}***{value[-2:]}"


@dataclass(frozen=True)
class IdentityClaim:
    """One agent's claim on one exclusive resource."""

    channel_key: str
    namespace: str
    agent_id: str
    values: Dict[str, str]  # field name -> raw value (process-local only)
    masked: Dict[str, str] = field(default_factory=dict)

    @property
    def value_key(self) -> Tuple[Tuple[str, str], ...]:
        return tuple(sorted(self.values.items()))


@dataclass(frozen=True)
class ConflictReport:
    """A conflict found by the pre-check (advisory)."""

    channel_key: str
    namespace: str
    agent_id: str
    other_agent_id: str
    masked_values: Dict[str, str]

    def message(self) -> str:
        vals = ", ".join(f"{k}={v}" for k, v in self.masked_values.items())
        return (
            f"[{self.channel_key}] {self.namespace} identity {vals} is "
            f"already claimed by agent {self.other_agent_id!r}; this agent "
            f"{self.agent_id!r} claims the same identity — the channel may "
            f"fail to start or fight for the connection"
        )


def build_claims(
    agent_channels: Dict[str, Any],
    agent_id: str,
) -> List[IdentityClaim]:
    """Build identity claims from an agent's enabled channel configs.

    A claim is only built when every identity field of an
    ``exclusive_resources`` entry is present and non-empty in the
    channel config; partial configs are skipped (the channel's own
    ``from_config`` validation owns that failure mode).
    """
    catalog = get_catalog()
    claims: List[IdentityClaim] = []
    for channel_key, cfg in (agent_channels or {}).items():
        if not isinstance(cfg, dict) or not cfg.get("enabled", False):
            continue
        desc: Optional[ChannelPluginDescriptor] = catalog.get(channel_key)
        if desc is None or not desc.exclusive_resources:
            continue
        for res in desc.exclusive_resources:
            values: Dict[str, str] = {}
            complete = True
            for fname in res.fields:
                raw = cfg.get(fname)
                if not isinstance(raw, str) or not raw.strip():
                    complete = False
                    break
                values[fname] = raw.strip()
            if not complete:
                continue
            claims.append(
                IdentityClaim(
                    channel_key=channel_key,
                    namespace=res.namespace,
                    agent_id=agent_id,
                    values=values,
                    masked={k: _mask(v) for k, v in values.items()},
                ),
            )
    return claims


def find_conflicts(
    claims: List[IdentityClaim],
) -> List[ConflictReport]:
    """Compare claims against the process registry (other agents only)."""
    reports: List[ConflictReport] = []
    with _REGISTRY_LOCK:
        for claim in claims:
            bucket = _REGISTRY.get((claim.channel_key, claim.namespace), [])
            for other in bucket:
                if other.agent_id == claim.agent_id:
                    continue  # self — rebuilds replace, never conflict
                if other.value_key == claim.value_key:
                    reports.append(
                        ConflictReport(
                            channel_key=claim.channel_key,
                            namespace=claim.namespace,
                            agent_id=claim.agent_id,
                            other_agent_id=other.agent_id,
                            masked_values=dict(claim.masked),
                        ),
                    )
    return reports


def register_claims(claims: List[IdentityClaim]) -> None:
    """Register claims, replacing any previous claims of the same agent."""
    with _REGISTRY_LOCK:
        for claim in claims:
            key = (claim.channel_key, claim.namespace)
            bucket = _REGISTRY.setdefault(key, [])
            bucket[:] = [
                c for c in bucket if c.agent_id != claim.agent_id
            ]
            bucket.append(claim)


def preflight_channel_conflicts(
    agent_channels: Dict[str, Any],
    agent_id: str,
) -> List[ConflictReport]:
    """Full pre-check: build claims → find conflicts → register claims.

    Returns conflict reports (empty when clean).  Never raises for
    malformed configs — a broken claim is simply not claimable.
    """
    try:
        claims = build_claims(agent_channels, agent_id)
    except Exception:  # noqa: BLE001 - advisory path must never break boot
        return []
    reports = find_conflicts(claims)
    register_claims(claims)
    return reports


def clear_claim_registry() -> None:
    """Reset the process-wide claim registry.  Primarily for tests."""
    with _REGISTRY_LOCK:
        _REGISTRY.clear()
