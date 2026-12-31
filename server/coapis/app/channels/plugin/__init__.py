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

"""Channel plugin contract layer (Phase A, 2026-12-31).

Borrowed from the QwenPaw channel-plugin architecture
(analysis/2026-12-31-QwenPaw频道升级分析与CoApis借鉴方案.md):

* ``descriptor`` — closed-object ``channel.json`` metadata contract
  (capabilities / config_schema / exclusive_resources / trust tier).
* ``sdk`` — delivery-semantics value types (three-state DeliveryState,
  definitive-vs-unknown ChannelDeliveryError, versioned ReplyTarget)
  plus ``ChannelPluginAdapter`` wrapping existing BaseChannel instances.
* ``catalog`` — descriptor discovery for built-ins and custom channels.
* ``conflict`` — descriptor-driven identity-conflict pre-check,
  generalising the wecom-only ``_WECOM_BOT_OWNER`` startup check.

Phase A is metadata + advisory only: channel creation, queues and the
consumer loop are untouched.  ``runner_process`` isolation lands in
Phase B on top of this contract.
"""

from .catalog import (
    clear_catalog_cache,
    get_catalog,
    get_descriptor,
    resolved_requires,
)
from .conflict import (
    ConflictReport,
    IdentityClaim,
    build_claims,
    clear_claim_registry,
    find_conflicts,
    preflight_channel_conflicts,
    register_claims,
)
from .descriptor import (
    CAPABILITIES,
    DESCRIPTOR_SCHEMA_VERSION,
    SUPPORTED_PROCESS_MODES,
    TIERS,
    ChannelPluginDescriptor,
    ConfigFieldSpec,
    DescriptorError,
    Entrypoint,
    ExclusiveResource,
)
from .sdk import (
    ChannelDeliveryError,
    ChannelMessage,
    ChannelPluginAdapter,
    DeliveryState,
    ReplyTarget,
    ResponsePolicy,
)

__all__ = [
    "CAPABILITIES",
    "DESCRIPTOR_SCHEMA_VERSION",
    "SUPPORTED_PROCESS_MODES",
    "TIERS",
    "ChannelDeliveryError",
    "ChannelMessage",
    "ChannelPluginAdapter",
    "ChannelPluginDescriptor",
    "ConfigFieldSpec",
    "ConflictReport",
    "DeliveryState",
    "DescriptorError",
    "Entrypoint",
    "ExclusiveResource",
    "IdentityClaim",
    "ReplyTarget",
    "ResponsePolicy",
    "build_claims",
    "clear_catalog_cache",
    "clear_claim_registry",
    "find_conflicts",
    "get_catalog",
    "get_descriptor",
    "preflight_channel_conflicts",
    "register_claims",
    "resolved_requires",
]
