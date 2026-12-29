"""
Token usage DB writer - 明细记录持久化。

DB 优先（token_usage 表），DB 不可用时回退 JSON 文件（token_usage_details.json，
测试/降级模式）。

Provides:
- save_token_usage()       - 每次 LLM 调用的明细入库（model_wrapper 调用）
- record_token_usage()     - 兼容旧签名
- get_user_token_usage()   - 按用户查询
- get_agent_token_usage()  - 按 agent 查询
- get_usage_history()      - 单用户/agent 历史
- get_token_usage()        - 汇总统计
- load_token_usage()       - 全量记录
"""

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from ..constant import SYSTEM_DIR

logger = logging.getLogger(__name__)

SYSTEM_DIR = Path(SYSTEM_DIR)


def _utc_from_epoch(epoch: float) -> datetime:
    """把 Unix 秒转成带时区的 UTC 时间，供 timestamp with time zone 列使用。"""
    return datetime.fromtimestamp(epoch, tz=timezone.utc)


def _details_file() -> Path:
    return SYSTEM_DIR / "token_usage_details.json"


def _engine():
    """获取全局 DB engine（未初始化返回 None）。"""
    try:
        from ..foundation.db import get_engine
        return get_engine()
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------

def _db_insert(
    user_id: int | str | None,
    username: str | None,
    agent_id: str | None,
    model: str,
    input_tokens: int,
    output_tokens: int,
    total_tokens: int | None,
    cost_cents: float,
    created_at: float | None = None,
    provider_id: str | None = None,
    session_id: str | None = None,
    chat_id: str | None = None,
    turn_index: int | None = None,
    latency_ms: int | None = None,
    stream_interrupted: bool | None = None,
    source: str | None = None,
    cached_tokens: int | None = None,
) -> None:
    from sqlalchemy import text
    engine = _engine()
    if engine is None:
        return
    # created_at 列在 PostgreSQL 是 timestamp with time zone：必须绑成带时区的
    # datetime，绑裸秒数（float）会被驱动按数值处理，整条明细静默写不进去。
    ts_dt = _utc_from_epoch(float(created_at) if created_at else time.time())
    total = int(total_tokens) if total_tokens is not None else int(input_tokens or 0) + int(output_tokens or 0)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO token_usage "
                "(user_id, username, agent_id, model, input_tokens, output_tokens, "
                " total_tokens, cost_cents, created_at, provider_id, session_id, "
                " chat_id, turn_index, latency_ms, stream_interrupted, source, "
                " cached_tokens) "
                "VALUES (:uid, :uname, :aid, :model, :in_t, :out_t, :total, :cost, :ts, "
                " :pid, :sid, :cid, :tidx, :lat, :intr, :source, :cached)"
            ),
            {
                "uid": str(user_id) if user_id is not None else None,
                "uname": username,
                "aid": agent_id,
                "model": model,
                "in_t": int(input_tokens or 0),
                "out_t": int(output_tokens or 0),
                "total": total,
                "cost": float(cost_cents or 0),
                "ts": ts_dt,
                "pid": provider_id,
                "sid": session_id,
                "cid": chat_id,
                "tidx": turn_index,
                "lat": latency_ms,
                "intr": (1 if stream_interrupted else 0) if stream_interrupted is not None else None,
                "source": (str(source)[:32] if source else None),
                # 0033：缓存读命中；None=未知（存量/旧调用点诚实缺项）
                "cached": (int(cached_tokens) if cached_tokens is not None else None),
            },
        )


def save_token_usage(
    user_id: int | str | None,
    agent_id: str | None = None,
    model: str = "",
    input_tokens: int = 0,
    output_tokens: int = 0,
    total_tokens: int | None = None,
    cost_cents: float = 0.0,
    username: str | None = None,
    created_at: float | None = None,
    provider_id: str | None = None,
    session_id: str | None = None,
    chat_id: str | None = None,
    turn_index: int | None = None,
    latency_ms: int | None = None,
    stream_interrupted: bool | None = None,
    source: str | None = None,
    cached_tokens: int | None = None,
) -> None:
    """每次 LLM 调用后记录明细（model_wrapper._record_usage_to_db 调用）。

    兼容两种调用形态：
    - model_wrapper: save_token_usage(user_id=..., username=..., agent_id=..., model=...,
      input_tokens=..., output_tokens=..., total_tokens=..., cost_cents=...)
    - 旧签名: record_token_usage(user_id, agent_id, model, in, out, cost, created_at)

    逐轮明细列（provider_id/session_id/chat_id/turn_index/latency_ms/
    stream_interrupted，0026 迁移）：新调用点带上；旧调用点缺项落 NULL——
    诚实缺项，不写假 0。

    source（0030 迁移）：调用来源链路。凡烧 token 的链路都必须带；缺了
    这刀，"总共用了多少"能对上、"哪条链路用的"永远对不上。
    """
    try:
        engine = _engine()
        if engine is not None:
            _db_insert(
                user_id, username, agent_id, model,
                input_tokens, output_tokens, total_tokens, cost_cents, created_at,
                provider_id=provider_id, session_id=session_id, chat_id=chat_id,
                turn_index=turn_index, latency_ms=latency_ms,
                stream_interrupted=stream_interrupted,
                source=source,
                cached_tokens=cached_tokens,
            )
        else:
            _file_append(
                user_id, username, agent_id, model,
                input_tokens, output_tokens, total_tokens, cost_cents, created_at,
            )
    except Exception as e:
        # B1 实测教训：这条 debug 级吞异常让"台账 0 行"查无可查（user_id NOT NULL
        # 被传 None，每次 INSERT 都 IntegrityError 却无人知晓）。逐轮台账是账本，
        # 写不进去属于必须让人看见的事。
        logger.warning("逐轮台账写入失败（已忽略该行）: %s", e)


def record_token_usage(
    user_id: int | str | None,
    agent_id: str | None = None,
    model: str = "",
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_cents: float = 0.0,
    created_at: float | None = None,
    username: str | None = None,
    total_tokens: int | None = None,
    source: str | None = None,
) -> None:
    """记录一条 token 用量明细（兼容旧签名）。"""
    save_token_usage(
        user_id,
        agent_id=agent_id,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cost_cents=cost_cents,
        username=username,
        created_at=created_at,
        source=source,
    )


def _file_append(
    user_id: int | str | None,
    username: str | None,
    agent_id: str | None,
    model: str,
    input_tokens: int,
    output_tokens: int,
    total_tokens: int | None,
    cost_cents: float,
    created_at: float | None,
) -> None:
    """文件兜底：追加到 token_usage_details.json（{"records": [...]} 格式）。"""
    file = _details_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    total = int(total_tokens) if total_tokens is not None else int(input_tokens or 0) + int(output_tokens or 0)
    record = {
        "user_id": user_id,
        "username": username,
        "agent_id": agent_id,
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total,
        "cost_cents": cost_cents,
        "created_at": datetime.fromtimestamp(
            float(created_at) if created_at else time.time()
        ).isoformat(),
    }
    records = []
    if file.exists():
        try:
            with open(file, "r", encoding="utf-8") as f:
                data = json.load(f)
            records = data.get("records", []) if isinstance(data, dict) else data
        except Exception:
            records = []
    records.append(record)
    # 保留最近 10000 条
    if len(records) > 10000:
        records = records[-10000:]
    with open(file, "w", encoding="utf-8") as f:
        json.dump({"records": records}, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def _norm_record(row: dict) -> dict:
    """统一记录字段（created_at 转 ISO 字符串，兼容前端/旧格式）。"""
    rec = dict(row)
    ts = rec.get("created_at")
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        rec["created_at"] = datetime.fromtimestamp(float(ts)).isoformat()
    for k in ("input_tokens", "output_tokens", "total_tokens"):
        rec[k] = int(rec.get(k) or 0)
    rec["cost_cents"] = float(rec.get("cost_cents") or 0)
    return rec


def _db_rows(where: str, params: dict) -> list[dict]:
    from sqlalchemy import text
    engine = _engine()
    if engine is None:
        return []
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT user_id, username, agent_id, model, provider_id, "
                "input_tokens, output_tokens, total_tokens, cost_cents, "
                "created_at FROM token_usage "
                + (f"WHERE {where} " if where else "")
                + "ORDER BY created_at DESC LIMIT 10000"
            ),
            params,
        ).mappings().all()
    return [_norm_record(dict(r)) for r in rows]


def _file_rows() -> list[dict]:
    file = _details_file()
    if not file.exists():
        return []
    try:
        with open(file, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []


def get_user_token_usage(user_id: str, agent_id: str | None = None) -> list[dict]:
    """按用户查询 token 用量记录。"""
    where = "user_id = :uid"
    params = {"uid": str(user_id)}
    if agent_id is not None:
        where += " AND agent_id = :aid"
        params["aid"] = agent_id
    rows = _db_rows(where, params)
    if not rows and _engine() is None:
        rows = [
            r for r in _file_rows()
            if str(r.get("user_id")) == str(user_id)
            and (agent_id is None or r.get("agent_id") == agent_id)
        ]
    return rows


def get_agent_token_usage(agent_id: str) -> list[dict]:
    """按 agent 查询 token 用量记录。"""
    rows = _db_rows("agent_id = :aid", {"aid": agent_id})
    if not rows and _engine() is None:
        rows = [
            r for r in _file_rows()
            if r.get("agent_id") == agent_id
        ]
    return rows


def get_usage_history(user_id: str | None = None, agent_id: str | None = None) -> list[dict]:
    """获取单用户/单 agent 的 token 用量历史。"""
    if user_id is not None and agent_id is None:
        return get_user_token_usage(user_id)
    if agent_id is not None and user_id is None:
        return get_agent_token_usage(agent_id)
    if user_id is not None and agent_id is not None:
        return get_user_token_usage(user_id, agent_id)
    # 全量
    rows = _db_rows("", {})
    if not rows and _engine() is None:
        rows = _file_rows()
    return rows


def get_token_usage(user_id: str | None = None, agent_id: str | None = None) -> dict:
    """汇总 token 用量统计（按 model 分组）。"""
    records = get_usage_history(user_id=user_id, agent_id=agent_id)
    total_input = sum(r.get("input_tokens", 0) for r in records)
    total_output = sum(r.get("output_tokens", 0) for r in records)
    total_cost = sum(r.get("cost_cents", 0) for r in records)
    by_model = {}
    for r in records:
        m = r.get("model", "unknown")
        if m not in by_model:
            by_model[m] = {"input_tokens": 0, "output_tokens": 0, "cost_cents": 0, "calls": 0}
        by_model[m]["input_tokens"] += r.get("input_tokens", 0)
        by_model[m]["output_tokens"] += r.get("output_tokens", 0)
        by_model[m]["cost_cents"] += r.get("cost_cents", 0)
        by_model[m]["calls"] += 1
    return {
        "total_input_tokens": total_input,
        "total_output_tokens": total_output,
        "total_tokens": total_input + total_output,
        "total_cost_cents": total_cost,
        "record_count": len(records),
        "by_model": by_model,
    }


def load_token_usage() -> list[dict]:
    """加载全量 token 用量明细。"""
    return get_usage_history()


# ── 按维度聚合汇总 ────────────────────────────────────────────────────
#
# 为什么单开一组函数：路由 /api/token-usage/user/{u}、/agent/{a}、/me 传的是
# username/start_date/end_date，而 get_user_token_usage / get_agent_token_usage
# 只接 user_id 或 agent_id 且返回明细列表 —— 签名与返回形状两头都对不上，
# 三个端点从上线起就没通过（响应里恒带 error）。
# 汇总统一走 db_writer 这条 SQL 路径：企业版下它就是 PostgreSQL。
# 日期过滤刻意放在 Python 侧：created_at 在 SQLite 里是浮点秒、在 PG 里是
# TIMESTAMP，写进 SQL 比较会挑方言。


def _iso_day(value) -> str:
    """取 created_at 的日期部分 YYYY-MM-DD；认不出来返回空串。"""
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d")
        except (ValueError, OSError, OverflowError):
            return ""
    text = str(value)
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    try:
        return datetime.fromtimestamp(float(text)).strftime("%Y-%m-%d")
    except (ValueError, OSError, OverflowError):
        return ""


def _in_range(created_at, start_date: str | None, end_date: str | None) -> bool:
    """created_at 是否落在 [start_date, end_date] 内（含端点，按天粒度）。"""
    if not (start_date or end_date):
        return True
    day = _iso_day(created_at)
    if not day:
        return False
    if start_date and day < str(start_date)[:10]:
        return False
    if end_date and day > str(end_date)[:10]:
        return False
    return True


def get_usage_summary(
    identity: str | None = None,
    agent_id: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict:
    """按用户或智能体聚合 token 用量，支持按天区间。

    :param identity: 用户名或用户 id，两列任一匹配即算（写入侧两列常同值）
    :param agent_id: 限定某个智能体
    :param start_date: 起始日，YYYY-MM-DD 或带时间的 ISO 串，取前 10 位
    :param end_date: 结束日，同上；按天含端点
    """
    clauses: list[str] = []
    params: dict = {}
    if identity:
        clauses.append("(user_id = :who OR username = :who)")
        params["who"] = identity
    if agent_id:
        clauses.append("agent_id = :aid")
        params["aid"] = agent_id
    where = " AND ".join(clauses)

    rows = _db_rows(where, params)
    if not rows and _engine() is None:
        rows = [
            rec for rec in _file_rows()
            if (not identity or rec.get("user_id") == identity or rec.get("username") == identity)
            and (not agent_id or rec.get("agent_id") == agent_id)
        ]

    records = [_norm_record(rec) for rec in rows]
    records = [
        rec for rec in records if _in_range(rec.get("created_at"), start_date, end_date)
    ]

    summary = {
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "total_tokens": 0,
        "total_cost": 0.0,
        "total_calls": len(records),
        "by_model": {},
        "by_day": {},
    }
    for rec in records:
        inp = int(rec.get("input_tokens") or 0)
        out = int(rec.get("output_tokens") or 0)
        total = int(rec.get("total_tokens") or 0) or inp + out
        summary["total_input_tokens"] += inp
        summary["total_output_tokens"] += out
        summary["total_tokens"] += total
        summary["total_cost"] += float(rec.get("cost_cents") or 0.0)
        model = rec.get("model") or "unknown"
        bucket = summary["by_model"].setdefault(
            model,
            {"input": 0, "output": 0, "total": 0, "calls": 0},
        )
        bucket["input"] += inp
        bucket["output"] += out
        bucket["total"] += total
        bucket["calls"] += 1
        day = _iso_day(rec.get("created_at")) or "unknown"
        daily = summary["by_day"].setdefault(
            day,
            {"input": 0, "output": 0, "total": 0, "calls": 0},
        )
        daily["input"] += inp
        daily["output"] += out
        daily["total"] += total
        daily["calls"] += 1

    # 前端与旧路由用的是 prompt/completion 叫法，这里给出别名，两边都能读
    summary["total_prompt_tokens"] = summary["total_input_tokens"]
    summary["total_completion_tokens"] = summary["total_output_tokens"]
    return summary


def get_usage_overview(
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict:
    """全局用量概览，形状与 TokenUsageManager.get_summary 一致。

    为什么需要它：用量页读的是 TokenUsageManager，而它只读 token_usage.json
    缓冲区、不看数据库；企业版写入早已落 PostgreSQL，缓冲区还停在旧日期，
    于是页面显示 0。这里按 PG 明细聚合出同样的字段，前端无需改。

    :param start_date: 起始日 YYYY-MM-DD，空则不限
    :param end_date: 结束日 YYYY-MM-DD（含），空则不限
    """
    rows = _db_rows("", {})
    if not rows and _engine() is None:
        rows = _file_rows()

    overview = {
        "total_prompt_tokens": 0,
        "total_completion_tokens": 0,
        "total_calls": 0,
        "by_date": {},
        "by_model": {},
        "by_provider": {},
    }

    def _bump(bucket: dict, key: str, inp: int, out: int) -> None:
        slot = bucket.setdefault(
            key,
            {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0},
        )
        slot["prompt_tokens"] += inp
        slot["completion_tokens"] += out
        slot["calls"] += 1

    for raw in rows:
        rec = _norm_record(raw)
        day = _iso_day(rec.get("created_at"))
        if not day:
            continue
        if start_date and day < str(start_date)[:10]:
            continue
        if end_date and day > str(end_date)[:10]:
            continue
        inp = int(rec.get("input_tokens") or 0)
        out = int(rec.get("output_tokens") or 0)
        overview["total_prompt_tokens"] += inp
        overview["total_completion_tokens"] += out
        overview["total_calls"] += 1
        _bump(overview["by_date"], day, inp, out)
        _bump(overview["by_model"], rec.get("model") or "unknown", inp, out)
        _bump(
            overview["by_provider"],
            rec.get("provider_id") or "unknown",
            inp,
            out,
        )

    return overview
