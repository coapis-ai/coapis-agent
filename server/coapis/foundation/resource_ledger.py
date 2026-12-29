# -*- coding: utf-8 -*-
"""Resource ledger (R1, 清单面).

State table + reference table for the resource contract. See
``db/models/resources.py`` for why this is **not** merged into
``file_records`` (event stream vs. state table) and why ``resource_key``
carries the owner component.

Design rules (same as ``file_ledger``):

* **Fire-and-forget** — every public method swallows its own exceptions; a
  broken ledger must never break the message path.
* **Counts are derived** — reference counts come from ``resource_refs`` only;
  there is no stored counter.
* **Sweep is one-way (FS → DB)** — the sweep may mark ``fs_present`` and move
  statuses, it **never deletes filesystem files**. A reverse sweep would let
  the database delete user files, which is unacceptable.

Lifecycle (frozen, §6 of the contract):

    draft ──(用户确认/交付)──► official
      │                          │
      │                          ├──(会话删除 → refs 清空)──► orphan
      ├──(refs 空 + FS 存在)────► orphan
      └──(归档)─────────────────► archived
    orphan ──(被重新引用)────────► draft
    任意 ──(软删)────────────────► deleted (deleted_at 置位，FS 不动)
"""

from __future__ import annotations

import logging
import time
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from sqlalchemy import and_, func, or_, select, update

from ..constant import WORKSPACES_DIR
from .db.engine import get_session
from .db.models.resources import (
    VALID_KINDS,
    VALID_OWNER_SCOPES,
    VALID_REFERRER_KINDS,
    VALID_ROLES,
    VALID_STATUSES,
    Resource,
    ResourceRef,
    make_resource_key,
)
from .resource_category import (
    DELIVERABLE_ROOTS,
    NOISE_DIR_PARTS,
    is_system_path,
    resolve_category,
)
from .db.models.user import User

logger = logging.getLogger(__name__)

#: 噪音目录（``.trash``/``.temp``/``.git``/…）的定义已上移到
#: ``resource_category.NOISE_DIR_PARTS``（v26 · F1）：它既是巡检排除项，也是
#: "系统路径"判据的一条，两处必须同一把尺子。这里 re-export 保持
#: ``file_service``/``file_adapter`` 的既有导入不动。

#: 工作区根下从来不是用户的目录（系统产物）。评测沙箱、agent 工作区、已删除
#: 账号的残留由 ``_known_usernames()`` 判定，这里只硬挡系统目录。
NON_USER_WORKSPACE_DIRS = frozenset({"system"})

#: 归位（散文件搬家，v20 · W6 · 拍板 D4）不许碰的工作区根目录：代码与日志、
#: 系统沙箱。点开头目录（``.memory`` / ``.trash`` / ``.temp`` …）由
#: ``move_to_inbox`` 里的"点开头一律拒"规则覆盖，不必在这里枚举。
#: 治理动作的输入来自前端勾选，**必须**假定它可以被恶意构造。
NON_MOVABLE_ROOT_DIRS = frozenset({"scripts", "logs", "system"})

#: 单次补扫最多登记多少个文件（防止一次巡检写爆数据库）。
BACKFILL_CAP = 5000

#: 台账行"文件已消失"多久后软删（秒）。
#:
#: v26 · F4（拍板 D6）：**36h → 2h**。旧值是跟着"巡检每天 03:00 跑一次"
#: 定的（两个巡检周期），于是幽灵行最长要在资源条里挂 36 小时才消失——
#: 小蜜蜂 2026-11-10 看到的"显示不存在/未生成"就是这段时间。巡检改为
#: 30 分钟一轮（见 ``file_ledger.start_file_ledger_maintenance``），尺子
#: 跟着改成 2h ≈ 4 轮：一轮看不见可能只是文件正在被移动/写入中途，连续
#: 4 轮都看不见才算真没了。软删只写 ``deleted_at``，**永不删 FS 文件**。
LEDGER_MISSING_TTL_SEC = 2 * 3600

#: 清理动作的**扫描**上限（v26 · F3 补，2026-11-11 实测逼出来的）。
#: 巡检里几个清理函数原先共用 `cap`（`sweep` 传的是**报告**上限 200）当扫描
#: 上限：实测 dev 台账 323 条可见 file 行，8 条系统路径行全排在第 272–322
#: 位，`limit(200)` 根本扫不到 → 巡检报 `system_expired: 0`，存量永远清不掉
#: （报告口径当扫描口径用 = 尾部盲区）。清理是纯内存判据、不碰 FS，扫全表
#: 只多一次 SELECT；报告列表仍按 `cap` 截断，两头各自分寸。
LEDGER_SCAN_CAP = 5000


def title_from_path(kind: str, path: str) -> str:
    """``kind=file`` 的兜底标题 = 文件名。

    台账钩子（``file_ledger._sync_resource``）登记时不传标题，实测 dev 347 行里
    94 行 ``title`` 为空 → 前端资源条只能退化成显示整条路径
    （``files/2026-10/2026-10-22_任务/报告.docx``）。标题是纯展示字段，文件名
    就是最诚实的默认值，不需要 LLM 起名。
    """
    if str(kind) != "file":
        return ""
    name = PurePosixPath(str(path or "").replace("\\", "/")).name
    return name.strip()


def canonical_file_path(path: str, *, form: str = "workspace") -> str:
    """``kind=file`` 的规范路径：**相对用户工作区根**（``workspaces/{user}``）。

    台账历史上只有一条写入路径（文件台账钩子 + 巡检补扫），口径是 **files 根**
    相对路径（``report.md``、``media/x.png``）；会话资源采集器（B1）按对外契约
    写的是 **工作区**相对（``files/report.md``）。两种口径算出两个 key，同一个
    文件在台账里分裂成两行——前端资源条出现「同一文件两条、其中一条显示已删除」。
    统一以工作区相对为准（它同时是前端与回答正文链接的口径），旧口径在唯一的
    写入口换算，采集器与钩子从此同键。
    """
    p = str(path or "").replace("\\", "/").strip().strip("/")
    if not p:
        return ""
    if form == "files_root":
        return p if p.startswith("files/") else f"files/{p}"
    return p


#: 已带工作区分类前缀的路径。v26 · F1：名单由 ``resource_category.
#: DELIVERABLE_ROOTS`` 提供——前端分桶、补扫口径、系统路径尺子**同一份**。
#: 带尾斜杠是给 ``startswith`` 用的：不带斜杠会把 ``filesystem/x.md``
#: 认成 ``files`` 桶。
WS_TOP_DIRS = tuple(f"{d}/" for d in sorted(DELIVERABLE_ROOTS))


def workspace_relative_path(path: str, owner_dir: Optional[Path] = None) -> str:
    """台账存储口径 → 对外契约口径（工作区相对）。

    规范口径本身就是工作区相对，这里主要给**存量裸路径**（files 根相对的历史行）
    兜底：文件真实落在 ``files/`` 下时补前缀。前端 ``toMyfilesParams`` 按首段决定
    走哪个分类，裸路径 ``report.md`` 会被当成 media 而 404。
    """
    p = str(path or "").replace("\\", "/").strip().strip("/")
    if not p:
        return ""
    if p.startswith(WS_TOP_DIRS):
        return p
    if owner_dir is not None:
        try:
            if (owner_dir / p).is_file():
                return p
        except OSError:  # pragma: no cover - defensive
            pass
        return f"files/{p}"
    return f"files/{p}"



#: v17 · F7（拍板 D4-A）：会话资源表可排序的列 → (取键函数, 是否倒序)。
#: 默认口径**保持 last_seen_at 倒序**（本会话最近引用的排前面）——前端不传
#: sort_by 时行为与旧版一字不差，只有表头被点击才换尺子。取键全走这张表，
#: 传非法值自动回落默认，不给「传个 size 整表空」的机会。
_CHAT_SORT_KEYS: dict[str, tuple] = {
    "updated_at": (lambda r: float(r.get("updated_at") or 0), True),
    "last_seen_at": (lambda r: float(r.get("last_seen_at") or 0), True),
    "name": (lambda r: str(r.get("title") or r.get("path") or "").lower(), False),
    "size": (lambda r: int(r.get("size") or r.get("size_bytes") or 0), True),
    "version": (lambda r: int(r.get("version") or 1), True),
}
_CHAT_SORT_DEFAULT = _CHAT_SORT_KEYS["last_seen_at"]


def epoch_ms(value: object) -> int | None:
    """把台账里的 Float 秒 / 已是毫秒的数 / ISO 串统一成 **epoch 毫秒**。

    v17 · F5 的出参口径函数。秒与毫秒用「是否越过 1e11」判别：1e11 秒是
    公元 5138 年，1e11 毫秒是 2001 年 —— 现实时间戳不会跨过这条线，判别安全。
    认不出来返回 None（前端显示 `-`），**不抛错**：台账读侧任何异常都不
    能连累聊天。
    """
    import datetime as _dt

    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        n = float(value)
        if n <= 0:
            return None
        return int(n * 1000) if n < 1e11 else int(n)
    if isinstance(value, _dt.datetime):
        return int(value.timestamp() * 1000)
    text = str(value).strip()
    if not text:
        return None
    try:
        n = float(text)
        if n > 0:
            return int(n * 1000) if n < 1e11 else int(n)
    except ValueError:
        pass
    try:
        return int(_dt.datetime.fromisoformat(text).timestamp() * 1000)
    except ValueError:
        return None


def _source_match(source: str):
    """来源筛选（v20 · W2 管理页）：整词命中，或按 ``X:`` 前缀命中带后缀的来源。

    台账里产出类来源写作 ``turn:msg_abc``，管理页的「本轮产出」只传 ``turn``：
    精确相等会让这一档**永远筛出空列表**——正是"筛选条件一加，列表莫名变空"
    那个反复返工的坑。所以口径定为：等于 ``X``，或以 ``X:`` 开头，都算命中。
    LIKE 里的 ``%`` / ``_`` 先转义，防用户输入把匹配范围放大。
    """
    esc = str(source).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return or_(
        Resource.source == source,
        Resource.source.like(f"{esc}:%", escape="\\"),
    )


class ResourceLedger:
    def __init__(self, workspaces_dir: Optional[Path] = None) -> None:
        self._ws = Path(workspaces_dir) if workspaces_dir else WORKSPACES_DIR

    # ── internals ─────────────────────────────────────────────────────

    def _files_root(self, owner_id: str) -> Path:
        """Absolute root a ``kind=file`` path is relative to.

        Only ``user`` owners have a workspace files root; agent/workspace
        scoped resources keep their path as given and are not FS-verified.
        """
        return self._ws / owner_id / "files"

    def _resolve_file_path(self, owner_id: str, path: str) -> Path:
        """台账里的 file 路径 → 绝对路径（两种历史口径都能解析）。

        规范口径是工作区相对；存量数据里还有 files 根相对的裸路径（``x.md``），
        按存在性回退，避免把真实存在的文件误判成「已删除」。
        """
        cand = self._ws / owner_id / path
        if cand.is_file():
            return cand
        alt = self._files_root(owner_id) / path
        if alt.is_file():
            return alt
        return cand

    def _abs_path(self, res: Resource) -> Optional[Path]:
        if res.kind != "file" or res.owner_scope != "user":
            return None
        return self._resolve_file_path(res.owner_id, res.path)

    def resolve_file_path(self, owner_id: str, path: str) -> Optional[Path]:
        """台账路径 → 存在的绝对路径；不存在返回 ``None``。

        给「会话资源列表」这类出口用：存在性判断必须与台账同一口径，
        否则前端会把真实存在的文件显示成「已删除」。
        """
        owner_id = str(owner_id or "").strip()
        path = str(path or "").strip()
        if not owner_id or not path:
            return None
        resolved = self._resolve_file_path(owner_id, path)
        return resolved if resolved.is_file() else None

    def _count_refs(self, s, resource_key: str) -> int:
        return s.execute(
            select(func.count())
            .select_from(ResourceRef)
            .where(ResourceRef.resource_key == resource_key)
        ).scalar_one()

    # ── write ─────────────────────────────────────────────────────────

    def register(
        self,
        *,
        owner_scope: str,
        owner_id: str,
        kind: str,
        path: str,
        title: Optional[str] = None,
        source: str = "hook",
        path_form: str = "files_root",
    ) -> str:
        """Register (or re-see) a resource; returns ``resource_key``.

        Idempotent: re-registering the same owner/kind/path refreshes
        ``last_seen_at`` / ``size_bytes`` and never creates a second row.
        Never raises — returns ``""`` on failure.

        ``path_form`` 声明调用方用的是哪种口径：文件台账钩子/巡检补扫传
        ``"files_root"``（相对 ``workspaces/{user}/files``），会话资源采集器传
        ``"workspace"``（相对 ``workspaces/{user}``）。两者都换算成工作区相对后
        才参与 key 计算，同一文件只会有一行。
        """
        try:
            if owner_scope not in VALID_OWNER_SCOPES or kind not in VALID_KINDS:
                return ""
            owner_id = (owner_id or "").strip()
            path = (path or "").strip()
            if kind == "file":
                # 统一口径后再算 key：采集器的 ``files/x`` 与钩子的 ``x`` 必须
                # 落到同一行，否则同一文件在台账里分裂成两条记录。
                path = canonical_file_path(path, form=path_form)
                # 写入侧闸门（v26 · F1 收口，2026-11-11 dev 实测逼出来的）：
                # 读面装了筛子，登记入口没闸——平台自己的写动作（会话目录锁
                # ``files/.session_dirs.json``、启动标记 ``files/.bootstrap_
                # completed``、心跳/记忆文件 ``files/MEMORY.md``…）照样把行
                # 造出来，巡检刚软删完，下次启动 ``register`` 命中同一
                # ``resource_key`` 又把 ``deleted_at`` 抹回 None（**复活**）。
                # 实测 dev：08:47 清掉的 8 行在 08:53 重启后全部复活。尺子只
                # 装在读面 = 一边清一边造。闸门装在这个唯一的登记入口，系统
                # 路径进不了台账，读面那道筛子退化成兜底。
                if is_system_path(path, kind="file", bare_top_file_ok=True):
                    return ""
            if not owner_id or not path:
                return ""
            key = make_resource_key(owner_scope, owner_id, kind, path)
            now = time.time()
            # 标题兜底：调用方没给标题时用文件名（见 title_from_path）。
            title_in = (title or "").strip() or title_from_path(kind, path)
            with get_session() as s:
                res = s.execute(
                    select(Resource).where(Resource.resource_key == key)
                ).scalar_one_or_none()
                if res is None:
                    size = 0
                    mtime = None
                    p = self._abs_path_kind(kind, owner_id, path)
                    if p is not None and p.exists():
                        _st0 = p.stat()
                        size = int(_st0.st_size)
                        mtime = float(_st0.st_mtime)
                    # v17 · F5（拍板 D5-A）：``updated_at`` 存**文件真实
                    # mtime**（库内秒制）。文件此刻不存在 → 用登记时刻兜底；
                    # 网页类没有 mtime，登记时刻即「首次引用时间」，这正是
                    # 前端「更新时间」列要显示的口径。
                    s.add(
                        Resource(
                            resource_key=key,
                            owner_scope=owner_scope,
                            owner_id=owner_id,
                            kind=kind,
                            category=resolve_category(kind, path),
                            path=path,
                            title=title_in or None,
                            status="draft",
                            size_bytes=size,
                            version=1,
                            source=source or "hook",
                            fs_present=1,
                            first_seen_at=now,
                            last_seen_at=now,
                            updated_at=mtime if mtime is not None else now,
                        )
                    )
                else:
                    # v17 · F5 + F6（拍板 D5-A / D6-A）· 两条口径一起立：
                    #
                    # ① ``updated_at`` **只跟随文件真实 mtime**——被多引用一次
                    #    不该跳到当下（实测台账 21 行里 18 行 updated_at 恰等于
                    #    登记时刻）。刷新只动 ``last_seen_at``。
                    # ② 版本推进 = **大小或 mtime** 变了（同一次 stat 就够，
                    #    零额外 IO、不用加列）。旧实现只有「大小变了」一个判据，
                    #    且取大小的那行是**坏的**：``self._resolve(abs_path,
                    #    owner_id)`` 这个方法和变量都不存在 → 每次必抛 → size
                    #    恒 None → 版本与大小**永远不更新**（实测 30/34 行
                    #    version=1，xlsx 重存后仍显示 v1 → 小蜜蜂第 2 条）。
                    res.last_seen_at = now
                    # v20 · W1：存量行 category 懒补（迁移 0024 未跑、或行比
                    # 列老时现场换算一次）。换算失败保持原值，不影响主流程。
                    try:
                        if not getattr(res, "category", None):
                            res.category = resolve_category(kind, path)
                    except Exception:  # pragma: no cover - defensive
                        pass
                    fs_size = None
                    fs_mtime = None
                    if kind == "file":
                        try:
                            _p = self._abs_path_kind(kind, owner_id, path)
                            if _p is not None and _p.is_file():
                                _st = _p.stat()
                                fs_size = int(_st.st_size)
                                fs_mtime = float(_st.st_mtime)
                        except Exception:  # pragma: no cover - defensive
                            fs_size = None
                            fs_mtime = None
                    _prev_updated = float(res.updated_at or 0)
                    if fs_size is not None and int(fs_size) != int(res.size_bytes or 0):
                        res.version = int(res.version or 1) + 1
                        res.size_bytes = int(fs_size)
                    if fs_mtime is not None:
                        # mtime 换了 = 内容被重写过，字节数一样也是新版。
                        if _prev_updated and abs(fs_mtime - _prev_updated) > 1.0:
                            res.version = int(res.version or 1) + 1
                        res.updated_at = fs_mtime
                    elif res.first_seen_at:
                        res.updated_at = res.first_seen_at
                    if title:
                        res.title = title
                    elif not res.title and title_in:
                        # 只补空标题，不把采集器给过的真实标题（网页标题等）降级成文件名。
                        res.title = title_in
                    if res.status == "deleted":
                        # Soft-deleted rows are resurrected on re-registration.
                        res.deleted_at = None
                        res.status = "draft"
            return key
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("resource ledger register failed (ignored): %s", exc)
            return ""

    def _abs_path_kind(self, kind: str, owner_id: str, path: str) -> Optional[Path]:
        if kind == "file" and owner_id:
            return self._resolve_file_path(owner_id, path)
        return None

    def attach_ref(
        self,
        *,
        resource_key: str,
        referrer_kind: str,
        referrer_id: str,
        role: str = "reference",
        turn_id: str = "",
    ) -> bool:
        """Attach a referrer. Idempotent (unique key). Never raises.

        ``turn_id``（v26 · F5）：chat 引用带轮号，「本轮」面按轮筛。引用行
        有唯一键（资源×引用者），同一文件在一个会话里只有一行——所以
        turn_id 记的是**最近触及**它的那一轮（2026-12-25 拍板：新增、
        修改都要显示）；后轮改写旧文件时轮号更新到最近一轮。唯一键不变，
        不做"每轮一行"的膨胀。
        """
        try:
            if referrer_kind not in VALID_REFERRER_KINDS or role not in VALID_ROLES:
                return False
            if not resource_key or not referrer_id:
                return False
            tid = str(turn_id or "").strip()
            with get_session() as s:
                res = s.execute(
                    select(Resource).where(Resource.resource_key == resource_key)
                ).scalar_one_or_none()
                if res is None:
                    return False
                existing = s.execute(
                    select(ResourceRef)
                    .where(ResourceRef.resource_key == resource_key)
                    .where(ResourceRef.referrer_kind == referrer_kind)
                    .where(ResourceRef.referrer_id == referrer_id)
                ).scalar_one_or_none()
                if existing is None:
                    s.add(
                        ResourceRef(
                            resource_key=resource_key,
                            referrer_kind=referrer_kind,
                            referrer_id=referrer_id,
                            role=role,
                            turn_id=tid or None,
                            created_at=time.time(),
                        )
                    )
                else:
                    upgraded = False
                    if role == "producer" and existing.role != "producer":
                        # 口径只升不降：同一文件先被引用、后被本会话写出时，
                        # 这条引用就是「产出」。降口径会把已交付的产物说成引用。
                        existing.role = "producer"
                        upgraded = True
                    # 轮号取最近触及（2026-12-25 小蜜蜂拍板：新增、修改都要
                    # 显示资源卡片）。旧口径"只补空"把后轮改写的文件永远挂在
                    # 首次触及轮，本轮资源卡片对"修改旧文件"恒空
                    # （dev 会话 82e06431 第 4 轮实证）。
                    if tid and existing.turn_id != tid:
                        existing.turn_id = tid
                        upgraded = True
                    if not upgraded:
                        pass
                # orphan → draft on re-reference (frozen lifecycle).
                if res.status == "orphan":
                    res.status = "draft"
                    res.updated_at = time.time()
            return True
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("resource ledger attach_ref failed (ignored): %s", exc)
            return False

    def detach_ref(
        self,
        *,
        resource_key: str,
        referrer_kind: str,
        referrer_id: str,
    ) -> bool:
        """Remove one referrer; moves the resource to ``orphan`` if refs empty.

        Unlike the file ledger, DELETE is allowed here: a reference is a
        relation, not an append-only event. The resource row itself is never
        deleted (soft delete only).
        """
        try:
            with get_session() as s:
                row = s.execute(
                    select(ResourceRef)
                    .where(ResourceRef.resource_key == resource_key)
                    .where(ResourceRef.referrer_kind == referrer_kind)
                    .where(ResourceRef.referrer_id == referrer_id)
                ).scalar_one_or_none()
                if row is None:
                    return False
                s.delete(row)
                # 必须 flush 再计数：同一 session 里 DELETE 尚未下发到 DB，
                # 直接 count 会把刚删掉的行算进去，refs 清空也判不出 orphan。
                s.flush()
                remaining = self._count_refs(s, resource_key)
                if remaining == 0:
                    res = s.execute(
                        select(Resource).where(Resource.resource_key == resource_key)
                    ).scalar_one_or_none()
                    if res is not None and res.status in ("draft", "official"):
                        res.status = "orphan"
                        res.updated_at = time.time()
            return True
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("resource ledger detach_ref failed (ignored): %s", exc)
            return False

    def detach_refs_by_referrer(self, referrer_kind: str, referrer_id: str) -> int:
        """R2: release **all** refs of one referrer (a deleted chat/session).

        Returns the number of refs removed. Every resource left with zero refs
        moves to ``orphan`` (frozen lifecycle: 会话删除 → refs 清空 → orphan).
        Resource rows are never deleted here — only the relation goes away.
        Never raises.
        """
        if referrer_kind not in VALID_REFERRER_KINDS or not referrer_id:
            return 0
        try:
            with get_session() as s:
                rows = s.execute(
                    select(ResourceRef)
                    .where(ResourceRef.referrer_kind == referrer_kind)
                    .where(ResourceRef.referrer_id == referrer_id)
                ).scalars().all()
                if not rows:
                    return 0
                keys = {r.resource_key for r in rows}
                for r in rows:
                    s.delete(r)
                s.flush()  # DELETE must reach the DB before counting
                for key in keys:
                    if self._count_refs(s, key) == 0:
                        res = s.execute(
                            select(Resource).where(Resource.resource_key == key)
                        ).scalar_one_or_none()
                        if res is not None and res.status in ("draft", "official"):
                            res.status = "orphan"
                            res.updated_at = time.time()
                return len(rows)
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("resource ledger detach_refs failed (ignored): %s", exc)
            return 0

    def mark_status(self, resource_key: str, status: str) -> bool:
        """Move a resource to ``status``. Never raises."""
        try:
            if status not in VALID_STATUSES:
                return False
            with get_session() as s:
                res = s.execute(
                    select(Resource).where(Resource.resource_key == resource_key)
                ).scalar_one_or_none()
                if res is None:
                    return False
                res.status = status
                res.updated_at = time.time()
                if status == "deleted":
                    res.deleted_at = time.time()
            return True
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("resource ledger mark_status failed (ignored): %s", exc)
            return False

    # ── 治理写面（v20 · W3/W6 · 拍板 D1/D5）──────────────────────────
    # 端点只准调这里，不准在 router 里摸 FS/摸列——尺子留在 ledger。

    def list_owned(
        self, *, resource_key: str, owner_scope: str, owner_id: str
    ) -> list[Resource]:
        """同一资源的全部台账行（双 key 历史行一并返回，治理操作要一起改）。"""
        with get_session() as s:
            rows = s.execute(
                select(Resource)
                .where(Resource.owner_scope == owner_scope)
                .where(Resource.owner_id == owner_id)
                .where(
                    Resource.resource_key.in_(
                        self._sibling_keys(s, resource_key, owner_scope, owner_id)
                    )
                )
            ).scalars().all()
            return list(rows)

    def _sibling_keys(
        self, s, resource_key: str, owner_scope: str, owner_id: str
    ) -> list[str]:
        """同一 (owner, kind, 规范路径) 的所有 key。

        台账存量里同一文件可能有 ``files/x`` 与 ``x`` 两种口径的两行（合并
        规则见 _chat_resource_rows 注释）——治理操作只改一行会让另一行变成
        指向已不存在路径的幽灵行。按 (owner, kind, 工作区相对路径) 归拢。
        """
        base = s.execute(
            select(Resource).where(Resource.resource_key == resource_key)
        ).scalar_one_or_none()
        if base is None:
            return [resource_key]
        owner_dir = self._ws / owner_id
        norm = (
            workspace_relative_path(base.path, owner_dir)
            if base.kind == "file"
            else base.path
        )
        rows = s.execute(
            select(Resource).where(
                Resource.owner_scope == owner_scope,
                Resource.owner_id == owner_id,
                Resource.kind == base.kind,
            )
        ).scalars().all()
        keys = []
        for r in rows:
            rn = (
                workspace_relative_path(r.path, owner_dir)
                if r.kind == "file"
                else r.path
            )
            if rn == norm:
                keys.append(r.resource_key)
        keys.append(resource_key)
        return sorted(set(keys))

    def soft_delete(
        self, *, resource_key: str, owner_scope: str, owner_id: str
    ) -> dict:
        """软删台账行（**永不碰文件系统**，拍板 D1）。同资源所有兄弟行一起软删。"""
        try:
            now = time.time()
            with get_session() as s:
                rows = s.execute(
                    select(Resource)
                    .where(Resource.owner_scope == owner_scope)
                    .where(Resource.owner_id == owner_id)
                    .where(
                        Resource.resource_key.in_(
                            self._sibling_keys(
                                s, resource_key, owner_scope, owner_id
                            )
                        )
                    )
                ).scalars().all()
                if not rows:
                    return {"ok": False, "reason": "资源不存在"}
                for r in rows:
                    r.status = "deleted"
                    r.deleted_at = now
                return {"ok": True, "rows": len(rows)}
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("resource soft_delete failed (ignored): %s", exc)
            return {"ok": False, "reason": "内部错误"}

    def set_status_guarded(
        self,
        *,
        resource_key: str,
        owner_scope: str,
        owner_id: str,
        status: str,
    ) -> dict:
        """带 owner 校验的状态流转（转正式/转草稿/归档）。

        端点直接调 mark_status 是不行的：resource_key 是可猜的 sha256，
        治理端点必须证明"这行是你的"。兄弟行一起改，理由同 _sibling_keys。
        """
        try:
            if status not in VALID_STATUSES:
                return {"ok": False, "reason": "状态不合法"}
            with get_session() as s:
                rows = s.execute(
                    select(Resource)
                    .where(Resource.owner_scope == owner_scope)
                    .where(Resource.owner_id == owner_id)
                    .where(
                        Resource.resource_key.in_(
                            self._sibling_keys(
                                s, resource_key, owner_scope, owner_id
                            )
                        )
                    )
                ).scalars().all()
                if not rows:
                    return {"ok": False, "reason": "资源不存在"}
                for r in rows:
                    r.status = status
                    r.updated_at = time.time()
                    if status == "deleted":
                        r.deleted_at = time.time()
                    elif status != "deleted":
                        # 转正式/转草稿把软删恢复（与 register 复活逻辑一致）。
                        r.deleted_at = None
                return {"ok": True, "rows": len(rows), "status": status}
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("resource set_status_guarded failed (ignored): %s", exc)
            return {"ok": False, "reason": "内部错误"}

    def move_to_files(
        self, *, resource_key: str, owner_scope: str, owner_id: str
    ) -> dict:
        """把 media/ 下的文件**物理移到 files/**（拍板 D5：允许移动，永不删除）。

        安全边界（全部在 ledger 里守，端点不碰 FS）：
          - 只动 file 类；路径必须落在**本人工作区**内（_resolve_file_path
            带越界防护），且当前口径在 ``media/``（工作区相对）；
          - 目标名冲突加 ``(n)`` 后缀，不覆盖任何既有文件；
          - 兄弟台账行一起换 path；FS 移动失败 → 台账不动（两边不分叉）。
        """
        try:
            if owner_scope != "user" or not owner_id:
                return {"ok": False, "reason": "只支持用户资源"}
            with get_session() as s:
                rows = s.execute(
                    select(Resource)
                    .where(Resource.owner_scope == owner_scope)
                    .where(Resource.owner_id == owner_id)
                    .where(
                        Resource.resource_key.in_(
                            self._sibling_keys(
                                s, resource_key, owner_scope, owner_id
                            )
                        )
                    )
                ).scalars().all()
                file_rows = [r for r in rows if r.kind == "file"]
                if not file_rows:
                    return {"ok": False, "reason": "只有文件可以移动"}
                owner_dir = self._ws / owner_id
                rels = [
                    workspace_relative_path(r.path, owner_dir) for r in file_rows
                ]
                if not all(str(x).startswith("media/") for x in rels):
                    return {"ok": False, "reason": "只有聊天生成的媒体文件可以移动"}
                rel = rels[0]
                src = self._resolve_file_path(owner_id, rel)
                if src is None or not src.is_file():
                    return {"ok": False, "reason": "文件已不存在"}
                # 越界防护：_resolve_file_path 是存在性回退解析，不做包含性
                # 校验——这里必须自证源文件真在本人工作区内，否则 media/ 前缀
                # 配上 ../ 就能把别人的文件搬进我的工作区。
                try:
                    src.resolve().relative_to(owner_dir.resolve())
                except ValueError:
                    return {"ok": False, "reason": "路径越界"}
                name = src.name.replace("/", "").replace("\\", "")
                stem, dot, suffix = name.partition(".")
                files_dir = owner_dir / "files"
                files_dir.mkdir(parents=True, exist_ok=True)
                target = files_dir / name
                n = 1
                while target.exists():
                    n += 1
                    target = files_dir / (f"{stem}({n}){dot}{suffix}" if dot else f"{name}({n})")
                try:
                    import shutil

                    shutil.move(str(src), str(target))
                except Exception as exc:  # pragma: no cover - defensive
                    logger.debug("resource move_to_files FS failed: %s", exc)
                    return {"ok": False, "reason": "移动失败"}
                new_rel = "files/" + target.name
                new_key = make_resource_key(owner_scope, owner_id, "file", new_rel)
                for r in file_rows:
                    r.path = new_rel
                    r.category = resolve_category("file", new_rel)
                    r.updated_at = time.time()
                    r.last_seen_at = time.time()
                return {
                    "ok": True,
                    "path": new_rel,
                    "resource_key": new_key,
                    "rows": len(file_rows),
                }
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("resource move_to_files failed (ignored): %s", exc)
            return {"ok": False, "reason": "内部错误"}

    # ── v20 · W6：散文件治理（归位到 files/_inbox/，拍板 D4） ──────────

    def _has_live_row(self, owner_id: str, path: str) -> bool:
        """该归属者是否已有一条**活**台账记录指向这个路径（files/ 口径）。

        归位要分清两种文件：「散文件」（工作区根下、没有 files/ 位置）与「已在位
        登记的文件」。后者归位无事可做——它是聊天正在引用的活资源，被前端勾一下
        就搬家等于**把引用源挪了位置**（用户视角=文件凭空消失）。
        """
        try:
            with get_session() as session:
                row = (
                    session.query(Resource.resource_key)
                    .filter(
                        and_(
                            Resource.owner_scope == "user",
                            Resource.owner_id == (owner_id or ""),
                            Resource.path == str(path),
                            Resource.status != "deleted",
                        )
                    )
                    .first()
                )
                return row is not None
        except Exception as exc:  # 不许静默：查不到就报，别让"在位文件"被搬走
            logger.warning("resource in-place 检查失败: %s", exc)
            return False

    def move_to_inbox(self, *, owner_id: str, paths: list[str]) -> dict:
        """把工作区里的**散文件**归位到 ``files/_inbox/``，台账与引用跟着搬家。

        拍板 D4：目标目录 ``files/_inbox/``（不新建目录、不进 media）；散文件来源
        是工作区根与 media/ 之外的目录。巡检只报告不搬（铁律"永不删除 FS 文件"），
        搬是用户在管理页上的**显式动作**。

        台账口径（与 ``_relocate_missing`` 一字同，不新造语义）：``resource_key``
        含路径，路径一变 key 就变，所以搬家时**迁 refs**——只改 path 不迁 refs
        等于把这条资源的会话引用全清空。新位置已有台账行时**合并**（refs 迁过去、
        重复引用丢弃、旧行删除），保证"同一文件在台账里永远只有一行"。台账里
        本来没有这行（纯散文件）就按巡检口径补登记（``source='reconcile'``）。

        安全边界：永不删除文件内容；只在**本人工作区**内移动（拒绝绝对路径与
        ``..`` 越界）；``.trash`` 等系统目录不碰；已在 ``files/_inbox/`` 的不
        重复搬；目录不搬；目标重名加 ``(n)`` 后缀，绝不覆盖既有文件；FS 移动
        失败就完全不动台账（两边不分叉）。永不抛错（异常一律进 ``failed``）。
        """
        out: dict = {"moved": [], "skipped": [], "failed": []}
        try:
            owner_id = str(owner_id or "").strip()
            if not owner_id:
                return {"ok": False, "reason": "缺少归属用户"}
            owner_dir = self._ws / owner_id
            if not owner_dir.is_dir():
                return {"ok": False, "reason": "工作区不存在"}
            inbox = owner_dir / "files" / "_inbox"
            for raw in list(paths or []):
                rel = str(raw or "").strip().lstrip("/")
                if not rel:
                    out["failed"].append({"path": raw, "reason": "空路径"})
                    continue
                if rel.startswith("files/_inbox/"):
                    out["skipped"].append({"path": rel, "reason": "已在收件箱"})
                    continue
                src = self._resolve_file_path(owner_id, rel)
                if src is None:
                    out["failed"].append({"path": raw, "reason": "路径越界"})
                    continue
                if not src.is_file():
                    # 巡检报告里的路径是 **files/ 相对的**（"notes.md" 指的就是
                    # files/notes.md），管理页要能直接把报告喂进来：两种写法都收，
                    # 按存在性判定，不做猜。
                    alt = self._resolve_file_path(owner_id, f"files/{rel}")
                    if alt is not None and alt.is_file():
                        rel = f"files/{rel}"
                        src = alt
                try:
                    relp = src.resolve().relative_to(owner_dir.resolve())
                except ValueError:
                    out["failed"].append({"path": rel, "reason": "越出工作区"})
                    continue
                if any(p in NOISE_DIR_PARTS for p in relp.parts):
                    out["skipped"].append(
                        {"path": rel, "reason": "系统目录(.trash/.temp)"}
                    )
                    continue
                # 系统目录硬挡（拍板 D4）：`.memory` 这类系统产物不在
                # NOISE_DIR_PARTS 里，同样绝不许被扫进收件箱——归位只针对
                # "用户散落的文件"，不针对系统数据。点开头的目录一并拒。
                head = relp.parts[0]
                if head.startswith(".") or head in NON_MOVABLE_ROOT_DIRS:
                    out["failed"].append({"path": rel, "reason": "系统目录不许动"})
                    continue
                # 已经在 files/ 里登记着的文件不是散文件：它在位，归位无事可做。
                # 工作区根下的登记文件**是**归位对象——那正是"散文件"的定义。
                # 判据用**台账路径**（files/ 口径），不看输入怎么写。
                if relp.parts[0] == "files" and relp.parts[:2] != ("files", "_inbox"):
                    if self._has_live_row(owner_id, str(relp)):
                        out["skipped"].append(
                            {"path": rel, "reason": "已在 files/ 登记，不是散文件"}
                        )
                        continue
                if relp.parts[:2] == ("files", "_inbox"):
                    # 已经在收件箱里（巡检报告写的是 files/ 相对路径时也会走到这）
                    out["skipped"].append({"path": rel, "reason": "已在收件箱"})
                    continue
                if not src.is_file():
                    out["failed"].append({"path": rel, "reason": "文件不存在"})
                    continue
                name = src.name.replace("/", "").replace("\\", "")
                if not name:
                    out["failed"].append({"path": rel, "reason": "文件名非法"})
                    continue
                stem, dot, suffix = name.partition(".")
                try:
                    inbox.mkdir(parents=True, exist_ok=True)
                    target = inbox / name
                    n = 1
                    while target.exists():
                        n += 1
                        target = inbox / (
                            f"{stem}({n}){dot}{suffix}" if dot else f"{name}({n})"
                        )
                    import shutil

                    shutil.move(str(src), str(target))
                except Exception as exc:  # pragma: no cover - defensive
                    out["failed"].append(
                        {"path": rel, "reason": f"移动失败: {str(exc)[:120]}"}
                    )
                    continue
                new_rel = f"files/_inbox/{target.name}"
                ledger_state = self._reledger_moved_file(
                    owner_id=owner_id,
                    old_rel=str(relp).replace("\\", "/"),
                    src_abs=src,
                    new_rel=new_rel,
                )
                out["moved"].append(
                    {"path": rel, "to": new_rel, "ledger": ledger_state}
                )
            out["ok"] = True
            out["moved_count"] = len(out["moved"])
            return out
        except Exception as exc:  # noqa: BLE001
            logger.debug("resource move_to_inbox failed: %s", exc)
            return {"ok": False, "reason": str(exc)[:200]}

    def _reledger_moved_file(
        self,
        *,
        owner_id: str,
        old_rel: str,
        src_abs,
        new_rel: str,
    ) -> str:
        """搬家后台账怎么跟着走：``merged`` / ``moved`` / ``registered`` / ``none``。

        全部口径复用 ``_relocate_missing``（key 含路径 → 迁 refs；同位置已有行
        就合并成一行），台账里没有这行就按巡检口径补登记（reconcile）。
        """
        try:
            old_path = canonical_file_path(old_rel, form="workspace")
            new_path = canonical_file_path(new_rel, form="workspace")
            old_key = make_resource_key("user", owner_id, "file", old_path)
            new_key = make_resource_key("user", owner_id, "file", new_path)
            size = 0
            mtime = time.time()
            try:
                stat = Path(new_rel and (self._ws / owner_id / new_rel))
                if stat.is_file():
                    st = stat.stat()
                    size = int(st.st_size)
                    mtime = st.st_mtime
            except Exception:  # noqa: BLE001
                pass
            now = time.time()
            with get_session() as s:
                old_row = s.execute(
                    select(Resource).where(Resource.resource_key == old_key)
                ).scalar_one_or_none()
                if old_row is None:
                    # 台账里本来没有：按巡检口径补登记（不新造语义）。
                    try:
                        from .file_ledger import get_file_ledger

                        get_file_ledger()._sync_reconciled_files(owner_id, [new_rel])
                        return "registered"
                    except Exception:  # noqa: BLE001
                        return "none"
                new_row = s.execute(
                    select(Resource).where(Resource.resource_key == new_key)
                ).scalar_one_or_none()
                old_refs = list(
                    s.execute(
                        select(ResourceRef).where(
                            ResourceRef.resource_key == old_key
                        )
                    ).scalars().all()
                )
                if new_row is not None:
                    # 合并：旧行 refs 迁到新行（同 referrer+role 去重），旧行删除。
                    taken = {
                        (r.referrer_kind, r.referrer_id, r.role)
                        for r in s.execute(
                            select(ResourceRef).where(
                                ResourceRef.resource_key == new_key
                            )
                        ).scalars().all()
                    }
                    for ref in old_refs:
                        if (ref.referrer_kind, ref.referrer_id, ref.role) in taken:
                            continue
                        taken.add((ref.referrer_kind, ref.referrer_id, ref.role))
                        s.add(ResourceRef(
                            resource_key=new_key,
                            referrer_kind=ref.referrer_kind,
                            referrer_id=ref.referrer_id,
                            role=ref.role,
                            created_at=ref.created_at,
                        ))
                    s.delete(new_row)
                    s.flush()
                    old_row.resource_key = new_key
                    target_row = old_row
                    state = "merged"
                else:
                    for ref in old_refs:
                        ref.resource_key = new_key
                    target_row = old_row
                    # key 含路径：行本体也必须换 key，否则 refs 迁到了一个没有行的
                    # key 上（引用变孤儿）。与 _relocate_missing 一字同。
                    target_row.resource_key = new_key
                    state = "moved"
                target_row.path = new_path
                target_row.title = Path(new_path).name
                target_row.category = resolve_category("file", new_path)
                target_row.size_bytes = size
                target_row.fs_present = 1
                target_row.version = int(target_row.version or 1) + 1
                target_row.updated_at = now
                target_row.last_seen_at = mtime
                if target_row.deleted_at is not None:
                    target_row.deleted_at = None
                return state
        except Exception as exc:  # noqa: BLE001
            logger.debug("resource 搬家后台账跟进失败: %s", exc)
            return "none"


    def backfill_chat_session(
        self, *, chat_id: str, username: str, recent_seconds: float = 3600.0
    ) -> int:
        """会话收尾补扫（v20 · W4）：把工作区里**新出现、没登记过**的文件补进
        台账并挂到本会话。

        为什么需要：登记钩子只认**白名单工具**的出入参，技能脚本 / MCP 工具 /
        子代理在 shell 里生成的文件走不到钩子（v17 实测引用面 64% 隐形）；
        每日全量 sweep 在夜里才跑——用户当时就要看到。会话收尾扫一遍本人
        工作区、只认 ``recent_seconds`` 内 mtime 的新文件，成本 O(新文件)。

        纪律：
          - **只登记，永不删除/移动**——扫描发现不了"该删"，删除是治理动作；
          - 去抖：同一会话 ``_SESSION_BACKFILL_COOLDOWN`` 秒内只跑一次（连续
            多条消息不重复扫盘）；
          - 上限 ``_SESSION_BACKFILL_CAP`` 个文件，防止一次扫爆；
          - 全程 try/except——补扫失败绝不影响 completed 事件透出。
        """
        try:
            if not chat_id or not username:
                return 0
            now = time.time()
            last = _SESSION_BACKFILL_AT.get(chat_id, 0.0)
            if now - last < _SESSION_BACKFILL_COOLDOWN:
                return 0
            _SESSION_BACKFILL_AT[chat_id] = now
            root = self._ws / username
            if not root.is_dir():
                return 0
            registered = 0
            scanned = 0
            try:
                files = list(root.rglob("*"))
            except OSError:
                return 0
            for f in files:
                if scanned >= _SESSION_BACKFILL_CAP:
                    break
                try:
                    if not f.is_file():
                        continue
                    rel = f.relative_to(root).as_posix()
                    parts = PurePosixPath(rel).parts
                    if parts and NOISE_DIR_PARTS.intersection(parts[:-1]):
                        continue
                    # 只认本轮时间窗内的新文件（会话收尾语义）。
                    if now - float(f.stat().st_mtime) > recent_seconds:
                        continue
                except OSError:
                    continue
                scanned += 1
                ws_rel = workspace_relative_path(rel, root)
                # v26 · F2（拍板 D1/D2）：**补扫只认交付目录**。
                #
                # 旧口径是"工作区根下 rglob 全扫 + 噪音目录之外全收"，于是
                # ``HEARTBEAT.md``（平台心跳文件）、``memory/2026-11-08.md``
                # （每日笔记）、``.skills/*/SKILL.md``（技能定义）都会入账，
                # 还一律挂 producer（实测 dev：source=backfill 的"产出"308 行，
                # 其中 .temp/probe_*.py 81 行）。会话收尾把"最近一小时被改动
                # 过的文件"当产出，等于拿文件系统当证据——智能体读过的平台
                # 文件、跑过的探针，全成了"给你的文件"。
                #
                # 尺子（``is_system_path``，全仓唯一）在这一道闸门生效：
                # 交付目录（files//media//output//downloads//uploads）之外、
                # 噪音目录之内，一律不补扫。
                if is_system_path(ws_rel):
                    continue
                key = make_resource_key("user", username, "file", ws_rel)
                with get_session() as s:
                    exists = s.execute(
                        select(Resource.resource_key)
                        .where(Resource.resource_key == key)
                    ).scalar_one_or_none()
                if exists is not None:
                    continue
                k = self.register(
                    owner_scope="user",
                    owner_id=username,
                    kind="file",
                    path=ws_rel,
                    source="sweep",
                    path_form="workspace",
                )
                if not k:
                    continue
                self.attach_ref(
                    resource_key=k,
                    referrer_kind="chat",
                    referrer_id=chat_id,
                    role="producer",
                )
                registered += 1
            return registered
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug(
                "session backfill skipped for chat %s: %s", chat_id[:16], exc
            )
            return 0

    def _files_root_index(self, owner_id: str) -> dict:
        """``basename → [(rel, abs, size, mtime)]``：该用户 files 根下所有可当"新位置"的文件。

        扫描口径与巡检主循环一致（files 根相对路径），返回的 rel 经
        ``canonical_file_path(..., form="files_root")`` 换算后即台账口径。
        排除 ``NOISE_DIR_PARTS``（回收站/暂存/git…）——把文件移进回收站是**删除**，
        不是换位置，资源条指向 ``.trash/...`` 也根本下载不到（前端分类只认
        ``files/``/``media/``）。这类行交给 ``_expire_missing`` 软删。
        """
        index: dict[str, list[tuple[str, Path, int, float]]] = {}
        root = self._files_root(owner_id)
        if not root.is_dir():
            return index
        try:
            found = list(root.rglob("*"))
        except OSError:
            return index
        for f in found:
            try:
                if not f.is_file():
                    continue
                rel = f.relative_to(root).as_posix()
                if NOISE_DIR_PARTS.intersection(PurePosixPath(rel).parts):
                    continue
                st = f.stat()
            except OSError:
                continue
            index.setdefault(f.name, []).append((rel, f, st.st_size, st.st_mtime))
        return index

    @staticmethod
    def _pick_relocate_target(
        cands: list[tuple[str, Path, int, float]], size_hint: int
    ) -> Optional[tuple[str, Path, int, float]]:
        """同名候选里选一个；判不准就返回 ``None``（宁留旧行也不猜）。"""
        if not cands:
            return None
        if len(cands) == 1:
            return cands[0]
        pool = [c for c in cands if size_hint and c[2] == size_hint] or cands
        pool.sort(key=lambda c: (-c[3], len(c[0].split("/")), c[0]))
        best, second = pool[0], pool[1]
        if best[2] == second[2] and best[3] == second[3]:
            return None  # 大小与 mtime 全同 → 无法判定是哪一个
        return best

    def _relocate_missing(self, cap: int = 200) -> dict:
        """台账跟随移动：文件在工作区里换了位置 → 台账行改指新位置。

        为什么必须迁 ``resource_refs``：``resource_key`` 含路径，路径一变 key 就变，
        而会话资源条/采集器全靠 refs 找资源。只改 path 不迁 refs，等于把整条会话的
        资源引用清空（顺带还会被孤儿判定打上 orphan）。

        新位置已有台账行时**合并**：refs 迁过去（同 referrer+role 去重），旧行删除
        —— 同一文件在台账里永远只有一行，这是 key 口径统一后必须守住的不变量。
        """
        relocated: list[dict] = []
        now = time.time()
        with get_session() as s:
            rows = s.execute(
                select(Resource)
                .where(
                    Resource.kind == "file",
                    Resource.owner_scope == "user",
                    Resource.fs_present == 0,
                    Resource.deleted_at.is_(None),
                )
                .limit(LEDGER_SCAN_CAP)
            ).scalars().all()
            indices: dict[str, dict] = {}
            for res in rows:
                name = PurePosixPath(str(res.path)).name
                if not name:
                    continue
                owner = res.owner_id
                if owner not in indices:
                    indices[owner] = self._files_root_index(owner)
                cands = indices[owner].get(name) or []
                target = self._pick_relocate_target(cands, int(res.size_bytes or 0))
                if target is None:
                    continue
                new_rel, abs_p, size, mtime = target
                new_path = canonical_file_path(new_rel, form="files_root")
                new_key = make_resource_key(
                    res.owner_scope, res.owner_id, res.kind, new_path
                )
                old_key = res.resource_key
                old_path = str(res.path)
                if new_key == old_key:
                    continue
                existing = s.execute(
                    select(Resource).where(Resource.resource_key == new_key)
                ).scalar_one_or_none()
                old_refs = list(
                    s.execute(
                        select(ResourceRef).where(ResourceRef.resource_key == old_key)
                    ).scalars().all()
                )
                if existing is not None:
                    # 合并：旧行的 refs 迁到新行，重复引用直接丢。
                    for ref in old_refs:
                        dup = s.execute(
                            select(ResourceRef)
                            .where(
                                ResourceRef.resource_key == new_key,
                                ResourceRef.referrer_kind == ref.referrer_kind,
                                ResourceRef.referrer_id == ref.referrer_id,
                                ResourceRef.role == ref.role,
                            )
                            .limit(1)
                        ).scalar_one_or_none()
                        if dup is not None:
                            s.delete(ref)
                        else:
                            ref.resource_key = new_key
                    s.delete(res)
                    s.flush()
                    keep = existing
                else:
                    if old_refs:
                        s.execute(
                            update(ResourceRef)
                            .where(ResourceRef.resource_key == old_key)
                            .values(resource_key=new_key)
                        )
                    res.resource_key = new_key
                    res.path = new_path
                    keep = res
                keep.fs_present = 1
                keep.size_bytes = int(size)
                keep.last_seen_at = now
                keep.updated_at = now
                if keep.status == "orphan":
                    keep.status = "draft"
                if not keep.title:
                    keep.title = title_from_path("file", new_path)
                relocated.append(
                    {
                        "owner_id": owner,
                        "from": old_path,
                        "to": new_path,
                        "merged": existing is not None,
                    }
                )
                if len(relocated) >= cap:
                    break
        return {
            "relocated": len(relocated),
            "relocated_list": relocated[:50],
        }

    def _expire_missing(
        self, ttl_sec: float = LEDGER_MISSING_TTL_SEC, cap: int = 500
    ) -> dict:
        """确认消失（连续两个巡检周期看不见）→ 软删台账行，资源条不再挂死链。

        ``updated_at`` 天然就是"第一次发现缺失"的时刻：缺失行不在扫描可见集里，
        之后的巡检不会再刷它（``fs_present`` 已是 0，标记循环跳过），所以不需要
        额外的"缺失起始时间"列。首轮发现只起表，超过 TTL 才软删。
        """
        expired: list[dict] = []
        now = time.time()
        with get_session() as s:
            rows = s.execute(
                select(Resource)
                .where(
                    Resource.kind == "file",
                    Resource.owner_scope == "user",
                    Resource.fs_present == 0,
                    Resource.deleted_at.is_(None),
                )
                .limit(LEDGER_SCAN_CAP)
            ).scalars().all()
            for res in rows:
                if res.updated_at is None:
                    res.updated_at = now  # 起表：这一轮开始计时
                    continue
                if now - float(res.updated_at) < ttl_sec:
                    continue
                res.deleted_at = now
                res.status = "deleted"
                res.updated_at = now
                expired.append(
                    {
                        "owner_id": res.owner_id,
                        "path": res.path,
                        "missing_days": round((now - float(res.updated_at)) / 86400, 2),
                    }
                )
        return {"expired": len(expired), "expired_list": expired[:50]}

    def _expire_system_paths(self, *, cap: int = 500) -> dict:
        """把"根本不是用户资源"的台账行软删（v26 · F3，拍板 D1）。

        起因：台账里存量着大量这类行（实测 dev 113 条可见行里只有 46% 合格）——
        ``/var/log/….log`` 52 行、``/tmp/probe_*.py`` 11 行、``HEARTBEAT.md``
        8 行、``.skills/*/SKILL.md`` 16 行、``.temp/probe_*.py`` 81 行。
        ``_expire_missing`` 抓不到它们：判据是 ``fs_present=0``，而这些文件
        **FS 真实存在**（心跳文件、技能定义就在盘上），巡检查不出幽灵。

        所以判据换成正本：``resource_category.is_system_path``（F1 那把尺子）。
        动作只软删（``deleted_at`` 置位、``status='deleted'``），**永不删 FS
        文件**；台账历史行保留在库（管理面带 ``include_deleted=True`` 可见），
        会话/本轮清单不再出现。

        只动 ``kind='file'`` 且 ``owner_scope='user'`` 的行——web/db/kb/mcp
        四类不是文件，交给各自口径（拍板 D2）。
        """
        expired: list[dict] = []
        now = time.time()
        with get_session() as s:
            rows = s.execute(
                select(Resource)
                .where(
                    Resource.kind == "file",
                    Resource.owner_scope == "user",
                    Resource.deleted_at.is_(None),
                )
                .limit(LEDGER_SCAN_CAP)
            ).scalars().all()
            for res in rows:
                # 与读面同一把尺子：存量裸路径先换算成工作区相对形式再判
                # （裸路径 "x.md" 的文件在 files/ 里 → files/x.md，合格）。
                owner_dir = self._ws / str(res.owner_id)
                norm = workspace_relative_path(str(res.path), owner_dir)
                if not is_system_path(norm):
                    continue
                res.deleted_at = now
                res.status = "deleted"
                res.updated_at = now
                expired.append(
                    {
                        "owner_id": res.owner_id,
                        "path": norm,
                        "fs_present": int(res.fs_present or 0),
                    }
                )
        return {"system_expired": len(expired), "system_expired_list": expired[:50]}

    def _backfill_titles(self, cap: int = 5000) -> int:
        """给存量空标题补文件名（实测 dev 347 行里 94 行标题为空）。"""
        titled = 0
        with get_session() as s:
            rows = s.execute(
                select(Resource)
                .where(
                    Resource.kind == "file",
                    Resource.deleted_at.is_(None),
                    or_(Resource.title.is_(None), Resource.title == ""),
                )
                .limit(cap)
            ).scalars().all()
            for res in rows:
                name = title_from_path("file", res.path)
                if name:
                    res.title = name
                    titled += 1
        return titled


    def sweep(
        self,
        *,
        full: bool = False,
        backfill: bool = False,
        relocate: bool = True,
        titles: bool = True,
        expire_after: Optional[float] = None,
    ) -> dict:
        """Reconcile the ledger against the filesystem. **Never deletes files.**

        Report keys:
        * ``fs_missing`` — ledger rows whose file is gone (``fs_present=0``)
        * ``fs_present`` — rows verified present
        * ``relocated`` — fs_missing 行其实是**被移动**了：台账改指工作区里的新位置，
          ``resource_refs`` 一起迁（``relocate=False`` 关闭）
        * ``expired`` — fs_missing 行超过 ``expire_after`` 秒（默认两个巡检周期）
          仍看不见 → 软删台账行，资源条不再挂死链；**永不删 FS 文件**
        * ``system_expired`` — 路径根本不是用户资源的行（交付目录之外/噪音目录
          之内/绝对路径，判据 ``is_system_path``，v26 · F3）→ 软删台账行。
          这类行 ``fs_present=1``，``expired`` 那一条抓不到它们
        * ``titles``（参数）— 关掉标题补齐：30 分钟一轮的轻量巡检用
          （补标题要读文件正文前几行，是巡检里最重的一段，留给每日全量轮）
        * ``titled`` — 空标题补上文件名的行数（钩子登记不传标题的存量）
        * ``orphans`` — resources with zero refs (status moved to orphan)
        * ``unledgered`` — files on FS with no ledger row **and a real user owner**
        * ``unowned`` — files under a workspace dir that is not a known user
          (agent workspace、评测沙箱、已删除账号的残留)。只报告、**不补登记**：
          凭空造一个 owner 会把别人的文件挂到不存在的用户名下。
        * ``noise_skipped`` — 落在 ``NOISE_DIR_PARTS`` 里的文件（软删归档/暂存）
        * ``backfilled`` — ``backfill=True`` 时实际新建的台账行数
        * ``fs_missing_list`` / ``orphan_list`` / ``unledgered_list`` /
          ``unowned_list`` — the lists the contract requires the report to be
          able to *enumerate* (§6), capped at ``report_cap`` entries so the
          response stays bounded.
        """
        report = {
            "fs_missing": 0,
            "fs_present": 0,
            "relocated": 0,
            "expired": 0,
            "titled": 0,
            "orphans": 0,
            "unledgered": 0,
            "unowned": 0,
            "noise_skipped": 0,
            "backfilled": 0,
            "fs_missing_list": [],
            "relocated_list": [],
            "expired_list": [],
            "orphan_list": [],
            "unledgered_list": [],
            "unowned_list": [],
        }
        cap = 200
        pending: list[tuple[str, str]] = []
        try:
            with get_session() as s:
                rows = s.execute(
                    select(Resource)
                    .where(Resource.kind == "file")
                    .where(Resource.owner_scope == "user")
                    .where(Resource.deleted_at.is_(None))
                ).scalars().all()
                seen: dict[str, set[str]] = {}
                for res in rows:
                    p = self._abs_path(res)
                    present = p is not None and p.exists()
                    flag = 1 if present else 0
                    if res.fs_present != flag:
                        res.fs_present = flag
                        res.updated_at = time.time()
                    if present:
                        report["fs_present"] += 1
                        seen.setdefault(res.owner_id, set()).add(res.path)
                    else:
                        report["fs_missing"] += 1
                        if len(report["fs_missing_list"]) < cap:
                            report["fs_missing_list"].append(
                                {"owner_id": res.owner_id, "path": res.path,
                                 "resource_key": res.resource_key}
                            )
                    if self._count_refs(s, res.resource_key) == 0:
                        if res.status in ("draft", "official"):
                            res.status = "orphan"
                            res.updated_at = time.time()
                        report["orphans"] += 1
                        if len(report["orphan_list"]) < cap:
                            report["orphan_list"].append(
                                {"owner_id": res.owner_id, "path": res.path,
                                 "status": res.status,
                                 "resource_key": res.resource_key}
                            )

                if full:
                    users = self._known_usernames()
                    for owner_id, root in self._user_file_roots():
                        if not root.exists():
                            continue
                        known = seen.get(owner_id, set())
                        # 台账统一口径是工作区相对（``files/x``），巡检扫的是 files 根
                        # （``x``）。比对必须先换算，否则每轮巡检都把已登记的文件当成
                        # 未入账、重复走一遍补登记。
                        known = {
                            canonical_file_path(k, form="workspace") for k in known
                        }
                        # users 表读不到时 users=None，退回旧口径（全部算 unledgered），
                        # 不能因为查不到用户就把真用户的文件划成无主。
                        unowned_owner = users is not None and owner_id not in users
                        for f in root.rglob("*"):
                            if not f.is_file():
                                continue
                            rel = f.relative_to(root).as_posix()
                            if NOISE_DIR_PARTS.intersection(
                                f.relative_to(root).parts
                            ):
                                report["noise_skipped"] += 1
                                continue
                            # 台账存量行有两种口径：规范的工作区相对
                            # （``files/x.md``）与历史的 files 根相对裸路径
                            # （``x.md``）。判"已登记"必须两种都认，否则补扫
                            # 每轮都把同一批老文件重新登记一遍。
                            if rel in known or canonical_file_path(
                                rel, form="files_root"
                            ) in known:
                                continue
                            if unowned_owner:
                                report["unowned"] += 1
                                if len(report["unowned_list"]) < cap:
                                    report["unowned_list"].append(
                                        {"owner_id": owner_id, "path": rel}
                                    )
                                continue
                            report["unledgered"] += 1
                            if len(report["unledgered_list"]) < cap:
                                report["unledgered_list"].append(
                                    {"owner_id": owner_id, "path": rel}
                                )
                            if backfill and len(pending) < BACKFILL_CAP:
                                pending.append((owner_id, rel))

            # ── 台账跟随移动 / 失效 / 补标题（各自独立事务）───────────
            # 顺序固定：先搬家（文件还在，只是换了位置）→ 再判死（真没了）→
            # 最后补标题。反过来会把"移动"误判成"删除"。
            # 三段各自兜底：任何一段炸了都不能把整份巡检报告一起带走。
            try:
                if relocate:
                    rep = self._relocate_missing(cap=cap)
                    report["relocated"] = rep["relocated"]
                    report["relocated_list"] = rep["relocated_list"][:cap]
            except Exception:
                logger.exception("ledger: 台账跟随移动失败")
            try:
                rep = self._expire_missing(
                    ttl_sec=(
                        LEDGER_MISSING_TTL_SEC
                        if expire_after is None
                        else float(expire_after)
                    ),
                    cap=cap,
                )
                report["expired"] = rep["expired"]
                report["expired_list"] = rep["expired_list"][:cap]
            except Exception:
                logger.exception("ledger: 台账失效判定失败")
            try:
                # v26 · F3（拍板 D1）：巡检负责把存量"系统路径"行清出台账。
                rep = self._expire_system_paths(cap=cap)
                report["system_expired"] = rep["system_expired"]
                report["system_expired_list"] = rep["system_expired_list"][:cap]
            except Exception:
                logger.exception("ledger: 台账系统路径清理失败")
            try:
                # 补标题要读文件正文前几行，是巡检里最重的一段——由
                # ``titles`` 单独控制（轻量巡检轮传 titles=False）。
                # 默认 True：手动 sweep() 的行为不变。
                if titles:
                    report["titled"] = self._backfill_titles()
            except Exception:
                logger.exception("ledger: 台账标题补齐失败")

            # 补登记放在外层 session 之外：register() 自带一个 session，
            # 在巡检事务里嵌套开第二个 session 会把锁顺序搞乱。
            if backfill and pending:
                for owner_id, rel in pending:
                    key = self.register(
                        owner_scope="user",
                        owner_id=owner_id,
                        kind="file",
                        path=rel,
                        title=Path(rel).name,
                        source="backfill",
                        # 巡检扫的是 files 根，口径与钩子一致。
                        path_form="files_root",
                    )
                    if key:
                        report["backfilled"] += 1
                logger.info(
                    "resource sweep backfilled %d legacy file(s)", report["backfilled"]
                )
            return report
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("resource ledger sweep failed (ignored): %s", exc)
            return report

    def _user_file_roots(self):
        """Yield (username, files_root) for every workspace on disk.

        系统目录（``workspaces/system``，放评测报告等）直接跳过；评测沙箱
        ``eval_*``、agent 工作区、已删除账号的残留由 ``_known_usernames()`` 在
        巡检里划成 ``unowned``，不在这里硬删。
        """
        if not self._ws.exists():
            return
        for d in sorted(self._ws.iterdir()):
            if not d.is_dir():
                continue
            if d.name in NON_USER_WORKSPACE_DIRS or d.name in NOISE_DIR_PARTS:
                continue
            yield d.name, d / "files"

    def _known_usernames(self) -> Optional[set[str]]:
        """用户表里的用户名；读不到返回 ``None``（调用方退回旧口径）。

        作用是把"有主但没台账行的文件"和"根本不是用户的工作区目录"分开：后者
        补登记等于凭空造 owner。
        """
        try:
            with get_session() as s:
                return set(s.execute(select(User.username)).scalars().all())
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("resource ledger user lookup failed (ignored): %s", exc)
            return None

    # ── read ──────────────────────────────────────────────────────────

    def list_resources(
        self,
        *,
        owner_scope: str,
        owner_id: str,
        kind: Optional[str] = None,
        status: Optional[str] = None,
        category: Optional[str] = None,
        chat_id: Optional[str] = None,
        source: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        """Resources with derived ref counts. Never raises (returns []).

        ``chat_id`` filters through ``resource_refs`` (the only source of
        reference truth) instead of a denormalised column: a resource shows up
        for a chat only if that chat actually references it.

        ``category``（v20 · W1）按类别过滤；值不合法直接当没传——过滤参数
        永远不可能让列表变空得莫名其妙。

        ``source`` / ``q``（v20 · W2 台账管理页）：按来源筛（hook / turn:* /
        backfill / reconcile），以及在名称与路径里做不区分大小写的关键词匹配。
        出参的 ``first_seen_at`` / ``updated_at`` / ``last_seen_at`` 一律是
        **epoch 毫秒**（一把尺子：与聊天资源端点、前端 fmtMs 同口径）。
        """
        try:
            with get_session() as s:
                stmt = select(Resource).where(
                    Resource.owner_scope == owner_scope
                ).where(Resource.owner_id == owner_id)
                # 软删行不进默认清单（与 memories 的 deleted_at 惯例一致）。
                stmt = stmt.where(Resource.deleted_at.is_(None))
                if kind:
                    stmt = stmt.where(Resource.kind == kind)
                if status:
                    stmt = stmt.where(Resource.status == status)
                if category:
                    stmt = stmt.where(Resource.category == category)
                if source:
                    stmt = stmt.where(_source_match(str(source).strip()))
                needle = str(q or "").strip().lower()
                if needle:
                    stmt = stmt.where(
                        or_(
                            func.lower(Resource.title).like(f"%{needle}%"),
                            func.lower(Resource.path).like(f"%{needle}%"),
                        )
                    )
                if chat_id:
                    ref_keys = (
                        select(ResourceRef.resource_key)
                        .where(ResourceRef.referrer_kind == "chat")
                        .where(ResourceRef.referrer_id == chat_id)
                    )
                    stmt = stmt.where(Resource.resource_key.in_(ref_keys))
                # v17 · F5（小蜜蜂第 3 条「排序不对，最新的在前面」）：排序必须与
                # **显示的时间**同一把尺子。此前显示走 ``updated_at``（= 文件真实
                # mtime，F5 拍板 D5-A），排序走 ``last_seen_at``（= 被引用/登记的
                # 时刻）—— 一次重扫会把 last_seen_at 顶到当下，于是"刚生成 3 天
                # 的 xlsx"排在"上周生成今天被引用"的 md 后面，用户看到的时序是乱的。
                # 现在按 updated_at 倒序（"最新在前"），updated_at 为空的行退到
                # 最后，同分再用 last_seen_at 稳定次序。
                stmt = stmt.order_by(
                    Resource.updated_at.desc().nullslast(),
                    Resource.last_seen_at.desc(),
                ).limit(limit).offset(offset)
                rows = s.execute(stmt).scalars().all()
                out = []
                for r in rows:
                    d = r.to_dict()
                    d["ref_count"] = self._count_refs(s, r.resource_key)
                    # 一把尺子：台账出参的时间一律 epoch 毫秒（管理页直接显示）
                    for _f in ("first_seen_at", "updated_at", "last_seen_at"):
                        d[_f] = epoch_ms(d.get(_f))
                    out.append(d)
                return out
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("resource ledger list failed (ignored): %s", exc)
            return []

    def count_resources_for_chat(
        self,
        *,
        owner_scope: str,
        owner_id: str,
        chat_id: str,
        include_deleted: bool = False,
        role_group: str = "",
        turn_id: str = "",
    ) -> int:
        """Count of **distinct resources** referenced by one chat.

        与 ``list_resources_for_chat`` 同一份合并口径 —— 计数与清单必须同源，
        否则前端资源条会出现「折叠行写 17、展开只有 12 条」。
        ``turn_id``（v26 · F5）同样透传：本轮的计数与本轮的清单同一把尺子。
        """
        return len(
            self._chat_resource_rows(
                owner_scope=owner_scope,
                owner_id=owner_id,
                chat_id=chat_id,
                include_deleted=include_deleted,
                role_group=role_group,
                turn_id=turn_id,
            )
        )

    #: 同一资源多条引用时取哪个角色显示（越靠前越"强"：产出 > 附件 > 导出 > 引用）
    _CHAT_ROLE_PRIORITY = {"producer": 0, "attachment": 1, "export": 2, "reference": 3}

    #: v25 · P3「引用 / 产出」筛选的唯一尺子：哪些角色算「产出」。
    #: 与前端「本轮产出」条的分组口径一字不差（role==producer|export 即产出，
    #: 其余即引用）——筛选尺子与显示尺子是同一把，不会出现「筛出来对不上标签」。
    _CHAT_ROLE_PRODUCED = frozenset({"producer", "export"})

    def _chat_resource_rows(
        self,
        *,
        owner_scope: str,
        owner_id: str,
        chat_id: str,
        fetch_cap: int = 2000,
        include_deleted: bool = False,
        sort_by: str = "",
        referrer_kind: str = "chat",
        ref_ids: Optional[list[tuple[str, str]]] = None,
        with_ref_kinds: bool = False,
        exclude_ref_kinds: Optional[set[str]] = None,
        role_group: str = "",
        turn_id: str = "",
    ) -> list[dict]:
        # v17 · F7（小蜜蜂 2026-11-05「右侧栏上半区=当前会话的资源」）：
        # 同一套合并/排序口径也服务 **会话（session）作用域** —— 把
        # ``referrer_kind`` 换成 "session"、``chat_id`` 传 session id 即可，
        # 不另开第二条读路径（两套尺子=乱序的老毛病就是这么来的）。
        """本会话引用的资源，**已按 (kind, 规范路径) 合并成一行**。

        合并是必须的，不是锦上添花：台账历史上存在两种路径口径（文件钩子写
        files 根相对 ``x.md``，采集器写工作区相对 ``files/x.md``），同一文件
        算出两个 key、留下两行。写入口已统一换算，**存量行**还在库里，读侧不
        合并就会在资源条里出现「同一文件两条、其中一条显示已删除」。合并规则：
          - 键：``(kind, canonical_file_path(path, form="workspace"))``
          - 角色：取最强（producer 优先）
          - ``ref_count``：各 key 的引用数求和
          - 时间：取最新
        ``fetch_cap`` 是防御性上限（合并需要全量行，不能先分页再合并）。

        v20 · W5（拍板 D4「其他来源」分组）：``with_ref_kinds=True`` 时每行多出
        ``ref_kinds``（这一行被哪些口径引用过：chat / session / agent）；
        ``exclude_ref_kinds={"chat"}`` 把**被本会话任何聊天引用过的行整行剔除**
        ——「本聊天」与「其他来源」互斥，同一行不在两个分组里重复出现。过滤发生
        在合并之后、分页之前，分页与总数不会因分组错位。

        Never raises (returns []).
        """
        if not chat_id and not ref_ids:
            return []
        pairs = (
            list(ref_ids)
            if ref_ids
            else [(referrer_kind, chat_id)]
        )
        try:
            with get_session() as s:
                ref_cond = or_(
                    *[
                        (ResourceRef.referrer_kind == kind)
                        & (ResourceRef.referrer_id == ref_id)
                        for kind, ref_id in pairs
                    ]
                )
                # v26 · F5（拍板 D5）：**「本轮」与「会话」从此分尺**。
                # 旧口径下采集器只写 chat 级引用，「本轮产出」按 chat 查=
                # 该会话全部历史行；本轮补扫/钩子写的行与上一轮的行混在一起。
                # 引用行带上 turn_id 后，本轮面按轮筛，会话面照旧按 chat 筛。
                if turn_id:
                    ref_cond = ref_cond & (ResourceRef.turn_id == turn_id)
                stmt = (
                    select(
                        Resource,
                        ResourceRef.role,
                        ResourceRef.referrer_kind,
                    )
                    .join(ResourceRef, ResourceRef.resource_key == Resource.resource_key)
                    .where(Resource.owner_scope == owner_scope)
                    .where(Resource.owner_id == owner_id)
                    .where(ref_cond)
                    .limit(fetch_cap)
                )
                # 软删行默认不出（与 memories 惯例一致）；会话面板要灰显
                # 「已删除」，由调用方显式 include_deleted=True 带出。
                if not include_deleted:
                    stmt = stmt.where(Resource.deleted_at.is_(None))
                owner_dir = self._ws / owner_id
                merged: dict[tuple[str, str], dict] = {}
                for r, role, ref_kind in s.execute(stmt).all():
                    d = r.to_dict()
                    kind = str(d.get("kind") or "")
                    raw = str(d.get("path") or "")
                    # 合并键必须与端点对外给的口径一致：workspace_relative_path
                    # 会把存量裸路径补成 ``files/…``，采集器写的本来就是 ``files/…``
                    # —— 同一口径才合得起来（canonical_file_path 补不出 media/ 前缀）。
                    norm = (
                        workspace_relative_path(raw, owner_dir)
                        if kind == "file"
                        else raw
                    )
                    d["path"] = norm
                    # v26 · F1/F4（拍板 D1/D6）：**读面兜底过滤**（两把尺子）。
                    #
                    # ① 系统路径尺子：台账存量里有大量"根本不是用户资源"的行
                    #    （实测 dev：/var/log/….log 52 行、/tmp/probe_*.py 11 行、
                    #    HEARTBEAT.md 8 行、.skills/*/SKILL.md 16 行、
                    #    .temp/probe_*.py 81 行）。采集侧（F1）拦住新增，巡检
                    #    （F3）软删存量；巡检跑过之前，读面自己把它们挡在 UI
                    #    之外。判据用尺子本尊 ``is_system_path``，不抄规则。
                    # ② FS 已消失的行不进聊天侧清单：巡检软删要等 TTL
                    #    （F4 后 2h），UI 不该陪它等 2 小时（小蜜蜂
                    #    2026-11-10：「显示不存在/未生成」的幽灵行）。显式
                    #    include_deleted=True 的台账管理面不受此限。
                    if kind == "file" and is_system_path(norm):
                        continue
                    if not include_deleted and int(d.get("fs_present") or 0) == 0:
                        continue
                    # v26 · F2：存量裸路径行（``raw`` 是 `a.txt` 这种）换算后
                    # 补标题 —— 老行 title 是 stem 或空，UI 看不出文件类型。
                    if norm != raw and not (d.get("title") or ""):
                        d["title"] = norm.rsplit("/", 1)[-1]
                    key = (kind, norm)
                    prev = merged.get(key)
                    if prev is None:
                        d["ref_count"] = self._count_refs(s, r.resource_key)
                        d["role"] = role
                        d["ref_kinds"] = {ref_kind}
                        merged[key] = d
                        continue
                    # 同资源另一行：角色取强、引用数求和、时间取新
                    prev.setdefault("ref_kinds", set()).add(ref_kind)
                    if self._CHAT_ROLE_PRIORITY.get(
                        role, 9
                    ) < self._CHAT_ROLE_PRIORITY.get(prev["role"], 9):
                        prev["role"] = role
                    prev["ref_count"] = int(prev.get("ref_count") or 0) + self._count_refs(
                        s, r.resource_key
                    )
                    for field in ("last_seen_at", "updated_at", "first_seen_at"):
                        newer, older = d.get(field), prev.get(field)
                        if field == "first_seen_at":
                            if newer and (not older or newer < older):
                                prev[field] = newer
                        elif newer and (not older or newer > older):
                            prev[field] = newer
                # v17 · F7（拍板 D4-A）：表头可排序。**默认口径不变**
                # （last_seen_at 倒序 = 本会话最近引用的排前面），只有前端
                # 显式传 sort_by 才换尺子。排序键全部走 `_CHAT_SORT_KEYS`，
                # 非法值回落默认——不给「传个 size 就整表空」的机会。
                _key, _rev = _CHAT_SORT_KEYS.get(str(sort_by or ""), _CHAT_SORT_DEFAULT)
                rows = list(merged.values())
                # v25 · P3（抽屉「引用 / 产出」筛选）：合并之后、分页之前过滤。
                # 先分页再过滤会让「共 N 条」与页内条数错位（老毛病）。
                if role_group in ("produced", "reference"):
                    want_produced = role_group == "produced"
                    rows = [
                        m
                        for m in rows
                        if (
                            str(m.get("role") or "reference")
                            in self._CHAT_ROLE_PRODUCED
                        )
                        == want_produced
                    ]
                if exclude_ref_kinds:
                    # v20 · W5：「其他来源」= 本会话的聊天一个都没引用过的行。
                    blocked = set(exclude_ref_kinds)
                    rows = [
                        m
                        for m in rows
                        if not (m.get("ref_kinds") or set()) & blocked
                    ]
                rows.sort(key=lambda x, k=_key: (k(x)), reverse=_rev)
                # v17 · F5：出参时间统一成 **epoch 毫秒**。
                # 列里存的是 Float 秒（`to_dict` 只转原生类型），而扫盘回退那
                # 一路给的是毫秒 —— 同一接口两种单位，前端按秒乘 1000 时扫盘
                # 行直接显示成 5 万年后。存量行不动，只统一出参。
                for row in rows:
                    for _f in ("first_seen_at", "updated_at", "last_seen_at"):
                        row[_f] = epoch_ms(row.get(_f))
                    # ref_kinds 内部是 set（不可 JSON 化）：要就给列表，不要就删净。
                    if with_ref_kinds:
                        row["ref_kinds"] = sorted(row.get("ref_kinds") or [])
                    else:
                        row.pop("ref_kinds", None)
                return rows
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("chat resource list failed (ignored): %s", exc)
            return []

    def list_resources_for_chat(
        self,
        *,
        owner_scope: str,
        owner_id: str,
        chat_id: str,
        limit: int = 200,
        offset: int = 0,
        include_deleted: bool = False,
        sort_by: str = "",
        role_group: str = "",
        turn_id: str = "",
    ) -> list[dict]:
        """Resources referenced by one chat, **with that chat's ref role**.

        ``role`` (producer / reference) is a property of the *reference*, not
        of the resource — the same file produced by chat A is merely cited by
        chat B. ``list_resources`` cannot express that (it returns resource
        rows), so the chat resource panel uses this join instead: one row per
        **resource**（同资源多口径的存量行已合并），carrying the strongest role
        this chat has on it.

        ``turn_id``（v26 · F5）只给「本轮」面：传了就只看这一轮的引用；会话面
        （前端资源条/左栏）不传，口径不变。

        Never raises (returns []).
        """
        rows = self._chat_resource_rows(
            owner_scope=owner_scope,
            owner_id=owner_id,
            chat_id=chat_id,
            include_deleted=include_deleted,
            sort_by=sort_by,
            role_group=role_group,
            turn_id=turn_id,
        )
        if offset:
            rows = rows[offset:]
        if limit:
            rows = rows[:limit]
        return rows

    def list_session_resources(
        self,
        *,
        owner_scope: str,
        owner_id: str,
        session_id: str,
        chat_ids: Optional[list[str]] = None,
        limit: int = 20,
        offset: int = 0,
        include_deleted: bool = False,
        sort_by: str = "",
        role_group: str = "",
    ) -> list[dict]:
        """Resources referenced by a whole **session** (all its chats).

        v17 · F7：右侧栏上半区显示「当前会话」的资源 —— 会话是跨聊天的容器。
        台账里会话级引用是 ``referrer_kind="session"``，但聊天级引用
        （``"chat"``）更全，所以这里把两侧一起取：**session 引用 + 该会话下
        各聊天的引用**，用同一个 ``_chat_resource_rows`` 合并排序，不另开
        第二条读路径。永不抛错（返回 []）。
        """
        if not session_id and not chat_ids:
            return []
        rows = self._chat_resource_rows(
            owner_scope=owner_scope,
            owner_id=owner_id,
            chat_id=session_id,
            include_deleted=include_deleted,
            sort_by=sort_by,
            role_group=role_group,
            ref_ids=[("session", session_id)]
            + [("chat", cid) for cid in (chat_ids or []) if cid],
        )
        if offset:
            rows = rows[offset:]
        if limit:
            rows = rows[:limit]
        return rows

    def count_session_resources(
        self,
        *,
        owner_scope: str,
        owner_id: str,
        session_id: str,
        chat_ids: Optional[list[str]] = None,
        include_deleted: bool = False,
        role_group: str = "",
    ) -> int:
        """会话作用域总数（与 ``list_session_resources`` 同一份合并口径）。"""
        if not session_id and not chat_ids:
            return 0
        return len(
            self._chat_resource_rows(
                owner_scope=owner_scope,
                owner_id=owner_id,
                chat_id=session_id,
                include_deleted=include_deleted,
                role_group=role_group,
                ref_ids=[("session", session_id)]
                + [("chat", cid) for cid in (chat_ids or []) if cid],
            )
        )

    # ── v20 · W5：资源抽屉的「本聊天 / 其他来源」两视图 ──────────────

    def _chat_view_ref_ids(
        self,
        *,
        chat_id: str,
        session_id: str = "",
        peer_ids: Optional[list[str]] = None,
        agent_ids: Optional[list[str]] = None,
    ) -> list[tuple[str, str]]:
        """一个聊天的全部引用口径：本聊天 + 同会话各聊天 + 会话 + 智能体。

        智能体级引用的 referrer_id 形如 ``user:<username>``（写入方是
        reference_collector），由调用方按当前用户传入。
        """
        ref_ids: list[tuple[str, str]] = (
            [("chat", chat_id)] if chat_id else []
        )
        ref_ids += [("chat", cid) for cid in (peer_ids or []) if cid]
        if session_id:
            ref_ids.append(("session", session_id))
        ref_ids += [("agent", a) for a in (agent_ids or []) if a]
        return ref_ids

    def list_chat_view_resources(
        self,
        *,
        owner_scope: str,
        owner_id: str,
        chat_id: str,
        view: str = "chat",
        session_id: str = "",
        peer_ids: Optional[list[str]] = None,
        agent_ids: Optional[list[str]] = None,
        limit: int = 200,
        offset: int = 0,
        include_deleted: bool = True,
        sort_by: str = "",
        role_group: str = "",
    ) -> list[dict]:
        """资源抽屉的视图档位（v20 · W5，拍板 D4）。

        - ``chat`` ：本聊天引用（与 ``list_resources_for_chat`` 同一把尺子）；
        - ``all``  ：本聊天 + 会话 + 智能体引用，每行带 ``ref_kinds``；
        - ``other``：**只有**会话/智能体引用、本会话任何聊天都没引用过的行。

        三档共用 ``_chat_resource_rows`` 这一条读路径；合并与分组过滤之后才分页，
        总数与清单同源（``count_chat_view_resources``）。永不抛错（返回 []）。
        """
        view = (view or "chat").strip().lower()
        if view not in ("chat", "other", "all"):
            view = "chat"  # 非法取值当默认，永不因参数把清单变空
        if view == "chat":
            if not chat_id:
                return []
            rows = self._chat_resource_rows(
                owner_scope=owner_scope,
                owner_id=owner_id,
                chat_id=chat_id,
                include_deleted=include_deleted,
                sort_by=sort_by,
                role_group=role_group,
                ref_ids=[("chat", chat_id)],
            )
        else:
            ref_ids = self._chat_view_ref_ids(
                chat_id=chat_id,
                session_id=session_id,
                peer_ids=peer_ids,
                agent_ids=agent_ids,
            )
            if not ref_ids:
                return []
            rows = self._chat_resource_rows(
                owner_scope=owner_scope,
                owner_id=owner_id,
                chat_id=chat_id,
                include_deleted=include_deleted,
                sort_by=sort_by,
                role_group=role_group,
                ref_ids=ref_ids,
                with_ref_kinds=True,
                exclude_ref_kinds={"chat"} if view == "other" else None,
            )
        if offset:
            rows = rows[offset:]
        if limit:
            rows = rows[:limit]
        return rows

    def count_chat_view_resources(
        self,
        *,
        owner_scope: str,
        owner_id: str,
        chat_id: str,
        view: str = "chat",
        session_id: str = "",
        peer_ids: Optional[list[str]] = None,
        agent_ids: Optional[list[str]] = None,
        include_deleted: bool = True,
        role_group: str = "",
    ) -> int:
        """与 ``list_chat_view_resources`` **同一份合并口径**的总数。"""
        view = (view or "chat").strip().lower()
        if view not in ("chat", "other", "all"):
            view = "chat"
        if view == "chat":
            ref_ids: list[tuple[str, str]] = (
                [("chat", chat_id)] if chat_id else []
            )
            exclude: Optional[set[str]] = None
            kinds = False
        else:
            ref_ids = self._chat_view_ref_ids(
                chat_id=chat_id,
                session_id=session_id,
                peer_ids=peer_ids,
                agent_ids=agent_ids,
            )
            exclude = {"chat"} if view == "other" else None
            kinds = True
        if not ref_ids:
            return 0
        return len(
            self._chat_resource_rows(
                owner_scope=owner_scope,
                owner_id=owner_id,
                chat_id=chat_id,
                include_deleted=include_deleted,
                role_group=role_group,
                ref_ids=ref_ids,
                with_ref_kinds=kinds,
                exclude_ref_kinds=exclude,
            )
        )

    def update_activity(
        self,
        resource_key: str,
        *,
        updated_at: Optional[float] = None,
        size: Optional[int] = None,
        version: Optional[int] = None,
    ) -> bool:
        """外部改动（脚本重跑、编辑器保存、MCP 产出）后刷新台账时刻。

        v17 · F8（小蜜蜂 2026-11-05 第 4 条「xlsx 生成了但会话资源里没有 /
        更新时间不对」）：登记只在聊天侧发生，工作区里被脚本**重写**的文件
        台账行还是旧时刻，面板按 updated_at 排序时它沉在底下，用户认定"没
        生成"。这里把"文件真实 mtime/大小/版本"回写台账，**不新建行、不动
        引用**；行不存在返回 False（交给 sweep 去发现）。永不抛错。
        """
        if not resource_key:
            return False
        try:
            with get_session() as s:
                # 表主键是自增 id，业务键才是 resource_key（唯一）——按业务键找
                row = s.execute(
                    select(Resource).where(Resource.resource_key == resource_key)
                ).scalar_one_or_none()
                if row is None:
                    return False
                stamp = float(updated_at) if updated_at else time.time()
                if row.updated_at is None or float(row.updated_at) < stamp:
                    row.updated_at = stamp
                row.last_seen_at = stamp
                if size is not None and int(size) != int(row.size_bytes or 0):
                    # 内容真的换了 → 版本 +1（与 register 同一把尺子：
                    # 同一份内容被反复引用不算新版）
                    row.size_bytes = int(size)
                    row.version = int(row.version or 1) + 1
                s.commit()
                return True
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("resource activity update failed (ignored): %s", exc)
            return False

    def count_resources(
        self,
        *,
        owner_scope: str,
        owner_id: str,
        kind: Optional[str] = None,
        status: Optional[str] = None,
        category: Optional[str] = None,
        chat_id: Optional[str] = None,
        source: Optional[str] = None,
        q: Optional[str] = None,
    ) -> int:
        """Total matching rows (pre-pagination). Filters mirror ``list_resources``.

        The paginated read面 returns ``limit`` rows; the UI needs the unpaginated
        total to render "还有 N 项未加载". If the two filter sets ever diverge the
        tail row lies, so this method is deliberately a copy of the same clauses.
        """
        try:
            with get_session() as s:
                stmt = select(func.count()).select_from(Resource).where(
                    Resource.owner_scope == owner_scope
                ).where(Resource.owner_id == owner_id).where(
                    Resource.deleted_at.is_(None)
                )
                if kind:
                    stmt = stmt.where(Resource.kind == kind)
                if status:
                    stmt = stmt.where(Resource.status == status)
                if category:
                    stmt = stmt.where(Resource.category == category)
                if source:
                    stmt = stmt.where(_source_match(str(source).strip()))
                needle = str(q or "").strip().lower()
                if needle:
                    stmt = stmt.where(
                        or_(
                            func.lower(Resource.title).like(f"%{needle}%"),
                            func.lower(Resource.path).like(f"%{needle}%"),
                        )
                    )
                if chat_id:
                    ref_keys = (
                        select(ResourceRef.resource_key)
                        .where(ResourceRef.referrer_kind == "chat")
                        .where(ResourceRef.referrer_id == chat_id)
                    )
                    stmt = stmt.where(Resource.resource_key.in_(ref_keys))
                return int(s.execute(stmt).scalar() or 0)
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("resource ledger count failed (ignored): %s", exc)
            return 0

    def stats(self, *, owner_scope: str, owner_id: str) -> dict:
        """Status/kind breakdown plus orphan and FS-missing counts."""
        try:
            with get_session() as s:
                rows = s.execute(
                    select(Resource)
                    .where(Resource.owner_scope == owner_scope)
                    .where(Resource.owner_id == owner_id)
                    .where(Resource.deleted_at.is_(None))
                ).scalars().all()
                by_status: dict[str, int] = {}
                by_kind: dict[str, int] = {}
                by_category: dict[str, int] = {}
                orphans = 0
                for r in rows:
                    by_status[r.status] = by_status.get(r.status, 0) + 1
                    by_kind[r.kind] = by_kind.get(r.kind, 0) + 1
                    # v20 · W1：类别分布。列缺失（迁移未跑）时现算，保证
                    # 统计面在回填完成前也给真数字。
                    cat = getattr(r, "category", None) or resolve_category(
                        r.kind, r.path
                    )
                    by_category[cat] = by_category.get(cat, 0) + 1
                    if self._count_refs(s, r.resource_key) == 0:
                        orphans += 1
                return {
                    "total": len(rows),
                    "by_status": by_status,
                    "by_kind": by_kind,
                    "by_category": by_category,
                    "orphans": orphans,
                    "fs_missing": sum(1 for r in rows if r.fs_present == 0),
                }
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("resource ledger stats failed (ignored): %s", exc)
            return {
                "total": 0, "by_status": {}, "by_kind": {},
                "by_category": {}, "orphans": 0, "fs_missing": 0,
            }


_LEDGER: Optional[ResourceLedger] = None

# ── 会话收尾补扫去抖（v20 · W4）───────────────────────────────────
# 进程级：补扫是尽力而为的实时兜底，不需要跨重启记忆——重启后第一条
# 消息收尾就扫，正是最该扫的时候。
_SESSION_BACKFILL_AT: dict[str, float] = {}
_SESSION_BACKFILL_COOLDOWN = 25.0
_SESSION_BACKFILL_CAP = 200


def get_resource_ledger() -> ResourceLedger:
    global _LEDGER
    if _LEDGER is None:
        _LEDGER = ResourceLedger()
    return _LEDGER
