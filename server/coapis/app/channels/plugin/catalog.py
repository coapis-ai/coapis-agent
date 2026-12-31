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

"""Channel plugin catalog — descriptor discovery and lookup.

Discovery rules (Phase A):

* **Built-ins**: for every key in ``registry._BUILTIN_SPECS`` the catalog
  looks for a ``channel.json`` next to the channel package (e.g.
  ``channels/wecom/channel.json``).  Channels without a descriptor file
  still get a minimal auto-generated official descriptor so the catalog
  covers all 16 built-ins; their entrypoint comes from ``_BUILTIN_SPECS``
  (single source of truth — no duplicated class tables).
* **Custom**: ``CUSTOM_CHANNELS_DIR`` package directories containing a
  ``channel.json`` are loaded and validated.  Invalid descriptors are
  logged and skipped (fail-safe: a broken plugin never breaks boot).
  Bare ``.py`` custom channels keep working through the legacy registry
  path but have no descriptor until they add one.

The catalog is metadata only — it never imports channel modules at
discovery time.  ``resolve_class()`` on a descriptor does the import,
on demand.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Dict, Optional

from .descriptor import (
    ChannelPluginDescriptor,
    Entrypoint,
)

logger = logging.getLogger(__name__)

_CHANNELS_DIR = Path(__file__).resolve().parent.parent

_CATALOG_CACHE: Optional[Dict[str, ChannelPluginDescriptor]] = None
_CATALOG_LOCK = threading.Lock()


def _auto_descriptor(channel_key: str, module: str, qualname: str) -> ChannelPluginDescriptor:
    """Minimal official descriptor for a built-in without channel.json."""
    return ChannelPluginDescriptor(
        schema_version=1,
        channel_key=channel_key,
        label=channel_key,
        version="0.0.0",
        tier="official",
        process_mode="in_process",
        description="",
        capabilities=(),
        config_schema=(),
        exclusive_resources=(),
        requires=(),
        entrypoint=Entrypoint(module=module, qualname=qualname),
    )


def _load_builtin_descriptors() -> Dict[str, ChannelPluginDescriptor]:
    """Built-in descriptors: channel.json when present, auto otherwise."""
    from ..registry import _BUILTIN_SPECS

    out: Dict[str, ChannelPluginDescriptor] = {}
    for key, (module_name, class_name) in _BUILTIN_SPECS.items():
        stem = module_name.lstrip(".")
        json_path = _CHANNELS_DIR / stem / "channel.json"
        if json_path.is_file():
            try:
                desc = ChannelPluginDescriptor.from_json_file(json_path)
            except Exception as exc:  # noqa: BLE001 - fail-safe, never crash boot
                logger.warning(
                    "Built-in channel descriptor %s invalid, falling back "
                    "to auto descriptor: %s",
                    json_path, exc,
                )
                desc = None
            if desc is not None:
                if desc.channel_key != key:
                    logger.warning(
                        "Built-in descriptor %s declares channel_key %r "
                        "but lives in %r slot; using auto descriptor",
                        json_path, desc.channel_key, key,
                    )
                else:
                    out[key] = desc
                    continue
        out[key] = _auto_descriptor(key, module_name, class_name)
    return out


def _load_custom_descriptors() -> Dict[str, ChannelPluginDescriptor]:
    """Custom descriptors from CUSTOM_CHANNELS_DIR (read at call time)."""
    from .... import constant

    out: Dict[str, ChannelPluginDescriptor] = {}
    custom_dir = getattr(constant, "CUSTOM_CHANNELS_DIR", None)
    if custom_dir is None or not Path(custom_dir).is_dir():
        return out

    for path in sorted(Path(custom_dir).iterdir()):
        json_path = None
        if path.is_dir():
            candidate = path / "channel.json"
            if candidate.is_file():
                json_path = candidate
        if json_path is None:
            continue
        try:
            desc = ChannelPluginDescriptor.from_json_file(json_path)
        except Exception as exc:  # noqa: BLE001 - fail-safe, never crash boot
            logger.warning(
                "Custom channel descriptor skipped (%s): %s",
                json_path.name, exc,
            )
            continue
        if desc.channel_key in out:
            logger.warning(
                "Duplicate custom channel_key %r: %s keeps the first "
                "descriptor; later ones are ignored",
                desc.channel_key, json_path,
            )
            continue
        out[desc.channel_key] = desc
        logger.info(
            "Custom channel descriptor loaded: %s (tier=%s)",
            desc.channel_key, desc.tier,
        )
    return out


def get_catalog() -> Dict[str, ChannelPluginDescriptor]:
    """Merged catalog: built-ins + customs (customs win on key collision,
    mirroring ``registry.get_channel_registry()`` semantics)."""
    global _CATALOG_CACHE
    with _CATALOG_LOCK:
        if _CATALOG_CACHE is None:
            merged = _load_builtin_descriptors()
            merged.update(_load_custom_descriptors())
            _CATALOG_CACHE = merged
        return dict(_CATALOG_CACHE)


def get_descriptor(channel_key: str) -> Optional[ChannelPluginDescriptor]:
    return get_catalog().get(channel_key)


def clear_catalog_cache() -> None:
    """Reset the catalog cache.  Primarily for tests."""
    global _CATALOG_CACHE
    with _CATALOG_LOCK:
        _CATALOG_CACHE = None


def resolved_requires(descriptor: ChannelPluginDescriptor) -> list:
    """Effective dependency list for a descriptor.

    Phase A keeps ``CHANNEL_DEPENDENCIES`` (dependencies.py) as the
    single source of pip specs: a descriptor may declare extra
    ``requires``, otherwise the channel-key mapping is used.
    """
    from ..dependencies import get_channel_dependencies

    if descriptor.requires:
        return list(descriptor.requires)
    return get_channel_dependencies(descriptor.channel_key)
