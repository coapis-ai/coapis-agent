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

"""Driver SDK value types — the delivery-semantics contract.

Phase A of the channel-plugin plan.  These types give every channel the
same vocabulary for *how far a send actually got*, which is the single
most dangerous thing channels get wrong today:

* ``DeliveryState.SENT`` / ``FAILED`` are **definitive** outcomes.
* ``DeliveryState.UNKNOWN`` must **stay** unknown — a send whose outcome
  could not be confirmed (timeout, connection drop mid-flight) is never
  promoted to success or failure by guessing.  This mirrors the
  QwenPaw delivery-contract semantics (SDK 1.2.0).

``ReplyTarget`` carries a versioned, credential-free handle for
proactive sends so callers never have to know channel-native id schemes.

``ChannelPluginAdapter`` wraps an existing ``BaseChannel`` instance so
the contract can be applied to the 16 in-repo channels **without
touching their code** (mechanical repackaging, Phase A).  Phase B
out-of-process drivers implement the same surface directly.
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Optional


# ── Delivery semantics ─────────────────────────────────────────────────

class DeliveryState(str, Enum):
    """Three-state delivery outcome.  UNKNOWN is a first-class state."""

    SENT = "sent"        # definitively delivered (platform ACKed)
    FAILED = "failed"    # definitively not delivered (safe to retry/report)
    UNKNOWN = "unknown"  # could not be confirmed — must stay unknown


class ChannelDeliveryError(Exception):
    """A send/reply failure with an explicit outcome classification.

    ``outcome`` is either ``"definitive"`` (the channel knows the message
    was not delivered — retry is safe) or ``"unknown"`` (the channel does
    not know — callers must NOT auto-retry blindly and must NOT report
    success).
    """

    def __init__(
        self,
        message: str,
        *,
        outcome: str = "unknown",
        state: Optional[DeliveryState] = None,
    ):
        if outcome not in ("definitive", "unknown"):
            raise ValueError(
                f"outcome must be 'definitive' or 'unknown', got {outcome!r}",
            )
        if state is None:
            state = (
                DeliveryState.FAILED
                if outcome == "definitive"
                else DeliveryState.UNKNOWN
            )
        super().__init__(message)
        self.message = message
        self.outcome = outcome
        self.state = state

    @classmethod
    def definitive(cls, message: str) -> "ChannelDeliveryError":
        """The platform rejected the send — failure is certain."""
        return cls(message, outcome="definitive")

    @classmethod
    def unknown(cls, message: str) -> "ChannelDeliveryError":
        """The send outcome could not be confirmed — stay unknown."""
        return cls(message, outcome="unknown")


# ── Versioned proactive-send target ────────────────────────────────────

class ReplyTarget:
    """Credential-free, versioned handle for proactive sends.

    Encoding borrows the QwenPaw ``coapis-target:v1:`` idea: a base64url
    JSON blob behind a versioned prefix, so (a) handles are opaque to
    callers, (b) the scheme can evolve without breaking old handles, and
    (c) no credentials ever travel inside a target string.
    """

    PREFIX = "coapis-target:v1:"

    def __init__(self, user_id: str, session_id: str = "", channel: str = ""):
        self.user_id = user_id
        self.session_id = session_id
        self.channel = channel

    def encode(self) -> str:
        payload = {
            "u": self.user_id,
            "s": self.session_id,
            "c": self.channel,
        }
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        b64 = base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")
        return f"{self.PREFIX}{b64}"

    @classmethod
    def decode(cls, handle: str) -> Optional["ReplyTarget"]:
        """Decode a handle; returns None on any prefix/version/parse error.

        Never raises: an undecodable handle is simply "not ours", and the
        caller falls back to its native routing.
        """
        if not isinstance(handle, str) or not handle.startswith(cls.PREFIX):
            return None
        body = handle[len(cls.PREFIX):]
        try:
            raw = base64.urlsafe_b64decode(body.encode("ascii")).decode("utf-8")
            data = json.loads(raw)
            if not isinstance(data, dict):
                return None
            user_id = data.get("u")
            if not isinstance(user_id, str):
                return None
            return cls(
                user_id=user_id,
                session_id=str(data.get("s", "") or ""),
                channel=str(data.get("c", "") or ""),
            )
        except Exception:  # noqa: BLE001 - decode is best-effort by contract
            return None

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, ReplyTarget):
            return NotImplemented
        return (
            self.user_id == other.user_id
            and self.session_id == other.session_id
            and self.channel == other.channel
        )

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return (
            f"ReplyTarget(user_id={self.user_id!r}, "
            f"session_id={self.session_id!r}, channel={self.channel!r})"
        )


# ── Reply policy & normalized inbound message ─────────────────────────

@dataclass(frozen=True)
class ResponsePolicy:
    """Per-channel reply behaviour, declared (not guessed) by the plugin.

    Phase A reads these as documentation + console hints; Phase B's
    runner_process driver loop will enforce them.
    """

    streaming: bool = False
    prefix: str = ""
    text_merge_delay_ms: int = 0


@dataclass
class ChannelMessage:
    """Normalized inbound message envelope (idempotency-ready).

    ``message_id`` is a stable idempotency key: redeliveries of the same
    native event carry the same ``message_id`` so consumers can dedupe.
    ``native`` keeps the original payload reference for channel-specific
    fields without forcing a lossy conversion.
    """

    message_id: str
    channel: str
    sender_id: str
    content: str = ""
    session_id: str = ""
    is_group: bool = False
    received_at: float = field(default_factory=time.time)
    native: Any = None


# ── Adapter: contract surface over existing BaseChannel instances ─────

class ChannelPluginAdapter:
    """Wrap an existing ``BaseChannel`` so it honours the plugin contract.

    This is the Phase A "mechanical repackaging" move: the wrapped channel
    keeps running exactly as before (queues, consumer loop, from_config
    all untouched); the adapter only adds the contract surface
    (descriptor metadata + delivery-semantics wrapping + target resolution)
    that governance, console and Phase B need.
    """

    def __init__(self, channel: Any, descriptor: Any):
        self._channel = channel
        self._descriptor = descriptor

    @property
    def channel(self) -> Any:
        return self._channel

    @property
    def descriptor(self) -> Any:
        return self._descriptor

    @property
    def channel_key(self) -> str:
        return self._descriptor.channel_key

    async def start(self) -> None:
        start = getattr(self._channel, "start", None)
        if callable(start):
            result = start()
            if hasattr(result, "__await__"):
                await result

    async def stop(self) -> None:
        stop = getattr(self._channel, "stop", None)
        if callable(stop):
            result = stop()
            if hasattr(result, "__await__"):
                await result

    async def send(
        self,
        to_handle: str,
        text: str,
        meta: Optional[Dict[str, Any]] = None,
    ) -> DeliveryState:
        """Send via the wrapped channel, classifying the outcome.

        Existing channels do not distinguish definitive from unknown
        failures, so the conservative default is ``UNKNOWN`` on any
        exception — better an honest unknown than a fabricated success.
        Channels that raise :class:`ChannelDeliveryError` keep their
        declared classification.
        """
        send = getattr(self._channel, "send", None)
        if not callable(send):
            raise ChannelDeliveryError.definitive(
                f"channel {self.channel_key!r} has no send()",
            )
        try:
            result = send(to_handle=to_handle, text=text, meta=meta)
            if hasattr(result, "__await__"):
                result = await result
            return DeliveryState.SENT
        except ChannelDeliveryError:
            raise
        except Exception as exc:  # noqa: BLE001 - classify, never fabricate
            raise ChannelDeliveryError.unknown(
                f"channel {self.channel_key!r} send outcome unknown: {exc}",
            ) from exc

    def resolve_target(self, user_id: str, session_id: str = "") -> str:
        """Resolve a proactive-send handle.

        Prefers the channel's own ``to_handle_from_target`` routing when
        present (battle-tested per-channel id schemes); otherwise encodes
        a versioned :class:`ReplyTarget`.
        """
        router = getattr(self._channel, "to_handle_from_target", None)
        if callable(router):
            try:
                handle = router(user_id=user_id, session_id=session_id or "")
                if handle:
                    return handle
            except Exception:  # noqa: BLE001 - fall through to encoding
                pass
        return ReplyTarget(
            user_id=user_id,
            session_id=session_id or "",
            channel=self.channel_key,
        ).encode()

    def response_policy(self) -> ResponsePolicy:
        """Derive the declared policy from descriptor capabilities."""
        return ResponsePolicy(
            streaming="streaming" in self._descriptor.capabilities,
        )
