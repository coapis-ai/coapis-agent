# -*- coding: utf-8 -*-
"""消息总线 —— 消息中心归集的唯一入口（foundation 层，零业务依赖）。

设计合同（2026-12-22 用户拍板，详见企业版
``docs/03-技术方案/消息系统现状分析与优化方案_定稿_20261222.md``）：

1. **消息中心是独立模块**：本文件只 import 标准库，绝不 import
   approvals / crons / channels 等业务模块。业务侧允许**单向** import
   本文件（生产者 → 消息中心）；消息中心**绝不反向调用**任何业务功能，
   需要"唤起现场"时只存 ``source_type`` + ``source_ref`` 锚点，由前端
   按映射表渲染「前往现场」跳转（如 approval → ``/chat/<session_id>``）。
2. **归集规范**：所有生产者一律走 ``publish_message`` / ``advance_message``
   两个入口，字段取值用下方冻结词表，不许另建表、不许裸 SQL 写入。
3. **社区版零侵入**：未注入 sink（纯社区版部署、或企业版注入失败）时
   全部调用退化为日志，**永不抛异常、永不阻断主链路**——与审批台账
   ``record_intent`` 同一条旁路纪律。

词表（冻结，扩词须同步企业版模型注释与前端映射）：

- ``business_type``: approval_request / ai_agent_task / system_notification /
  callback_notification / external_system_status
- ``status``:        pending_approval / processing / completed / rejected / failed
- ``priority``:      high / medium / low
- ``source_type``:   approval / cron / channel_send / backup / system
  （新场景扩词时：企业版 sink 原样落库，前端「前往现场」映射表加一行即可）
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# ---- 冻结词表（与 messages 表列注释一致；校验用，不强制拦截） ----
BUSINESS_TYPES = frozenset({
    "approval_request",
    "ai_agent_task",
    "system_notification",
    "callback_notification",
    "external_system_status",
})
STATUSES = frozenset({
    "pending_approval",
    "processing",
    "completed",
    "rejected",
    "failed",
})
PRIORITIES = frozenset({"high", "medium", "low"})
SOURCE_TYPES = frozenset({
    "approval",
    "cron",
    "channel_send",
    "backup",
    "system",
    # 2026-12-29 W3 扩词：工作流运行（source_ref=run_id → 运行历史抽屉；
    # 「前往现场」前端映射由企业版 W4 落地）
    "workflow",
})


@dataclass(frozen=True)
class MessageEvent:
    """一条归集消息的标准结构（生产者 → 消息中心的唯一契约）。

    - ``key``:     业务关联键（幂等锚点）。审批=request_id、备份=backup_id、
                  渠道发送=uuid4、定时任务=job_id:时间戳。落库到
                  ``related_workflow_id``，后续 ``advance_message`` 凭它找到
                  同一条消息做状态推进——**同一业务事项永远一条消息**，
                  这是「归集」与「刷列表」的分界线。
    - ``user``:    接收人**用户名**（不是存储主键）。用户名 → 用户 UUID 的
                  解析归企业版 sink（社区版无 users 表解析需求）。
    - ``source_ref``: 「前往现场」锚点，语义由 ``source_type`` 决定
                  （approval/channel_send 存会话 ID → 前端拼 ``/chat/<id>``；
                  cron/backup 存对象 ID → 前端跳对应管理页）。可空 = 无跳转。
    - ``extra``:   业务扩展字段，落 JSONB（approval_request 进 approval_info，
                  其余进 callback_info）。禁止放大对象，只放平铺标量。
    """

    key: str
    user: str
    title: str
    summary: str = ""
    content: str = ""
    business_type: str = "system_notification"
    status: str = "processing"
    priority: str = "medium"
    source_type: str = "system"
    source_ref: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)


class MessageSink:
    """消息存储后端接口。企业版注入 PG 实现；社区版保持 no-op。"""

    def publish(self, event: MessageEvent) -> Optional[str]:
        """落一条新消息（含首条时间线事件）。返回存储 ID，失败返回 None。"""
        raise NotImplementedError

    def advance(
        self,
        key: str,
        *,
        user: str,
        status: str,
        description: str,
        event_type: str = "status_update",
        operator: str = "",
    ) -> bool:
        """按 ``key`` 找到既有消息：推进 workflow_status + 追加时间线事件。"""
        raise NotImplementedError


class NoOpMessageSink(MessageSink):
    """默认空实现：只记日志。社区版部署时消息中心自然静默。"""

    _first_warned = False
    _lock = threading.Lock()

    def publish(self, event: MessageEvent) -> Optional[str]:
        self._log_dropped("publish", event.key, event.title)
        return None

    def advance(self, key: str, **kwargs: Any) -> bool:
        self._log_dropped("advance", key, kwargs.get("description", ""))
        return False

    @classmethod
    def _log_dropped(cls, op: str, key: str, title: str) -> None:
        # 首次 INFO 提醒「未接消息中心」，之后 DEBUG，避免刷日志。
        with cls._lock:
            first = not cls._first_warned
            cls._first_warned = True
        if first:
            logger.info(
                "Message sink not injected (%s dropped, e.g. key=%s title=%r); "
                "community edition stays silent by design.",
                op, key, title,
            )
        else:
            logger.debug("Message sink not injected; %s dropped (key=%s)", op, key)


_sink: MessageSink = NoOpMessageSink()


def set_sink(sink: MessageSink) -> None:
    """注入存储后端（企业版 register_plugin 调用；传 None 复位为 no-op）。"""
    global _sink
    _sink = sink if sink is not None else NoOpMessageSink()
    logger.info("Message sink injected: %s", type(sink).__name__ if sink else "NoOp")


def get_sink() -> MessageSink:
    return _sink


# ---------------------------------------------------------------------------
# 生产者入口（业务模块只 import 这两个函数；永不抛异常）
# ---------------------------------------------------------------------------

def _validate(event: MessageEvent) -> MessageEvent:
    """词表校验：越界只警告不拦截（归集规范靠约定 + 日志发现违规）。"""
    if event.business_type not in BUSINESS_TYPES:
        logger.warning(
            "message_bus: non-standard business_type %r (key=%s); "
            "extend the frozen vocabulary deliberately, don't typo it.",
            event.business_type, event.key,
        )
    if event.status not in STATUSES:
        logger.warning(
            "message_bus: non-standard status %r (key=%s)", event.status, event.key,
        )
    if event.priority not in PRIORITIES:
        logger.warning(
            "message_bus: non-standard priority %r (key=%s)", event.priority, event.key,
        )
    if event.source_type not in SOURCE_TYPES:
        logger.warning(
            "message_bus: non-standard source_type %r (key=%s); "
            "frontend 「前往现场」 will not know how to link it.",
            event.source_type, event.key,
        )
    return event


def publish_message(event: MessageEvent) -> Optional[str]:
    """归集一条新消息。任何失败都吞掉并记日志——绝不影响调用方主链路。"""
    try:
        if not event.key or not event.user or not event.title:
            logger.warning(
                "message_bus: publish skipped, key/user/title required (key=%r)",
                event.key,
            )
            return None
        _validate(event)
        return _sink.publish(event)
    except Exception as exc:  # noqa: BLE001 - 旁路纪律：消息中心永不阻断业务
        logger.warning("message_bus: publish failed (key=%s): %r", event.key, exc)
        return None


def advance_message(
    key: str,
    *,
    user: str,
    status: str,
    description: str,
    event_type: str = "status_update",
    operator: str = "",
) -> bool:
    """推进既有消息状态并追加时间线事件。找不到消息只记日志。"""
    try:
        if not key or not user:
            logger.warning("message_bus: advance skipped, key/user required")
            return False
        if status not in STATUSES:
            logger.warning("message_bus: advance with non-standard status %r", status)
        return _sink.advance(
            key,
            user=user,
            status=status,
            description=description,
            event_type=event_type,
            operator=operator,
        )
    except Exception as exc:  # noqa: BLE001 - 旁路纪律
        logger.warning("message_bus: advance failed (key=%s): %r", key, exc)
        return False