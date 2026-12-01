"""行级争用锁（审定发证互斥）。"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from auth import AuthHeader, require_dispatcher, require_user
from db import connect, now_iso, write_audit

router = APIRouter(tags=["locks"])


def seal_lock_key(dus_id: int) -> str:
    """三柱封存互斥占位键，按 DUS 审查行作用域，避免一把全局锁误伤。"""
    return f"dus:seal:{dus_id}"


def acquire_seal_mutex(conn, dus_id: int, holder: str, ttl_seconds: int = 300) -> None:
    """原子抢占「三柱封存互斥」。

    落败方只写一条「审查锁争用」痕并抛 409，正式封存位禁写。
    依赖 row_locks.lock_key 主键的唯一约束，INSERT 冲突即争用落败，
    不做先 SELECT 后 INSERT 的非原子判断。
    """
    key = seal_lock_key(dus_id)
    try:
        conn.execute(
            """INSERT INTO row_locks(lock_key,holder,acquired_at,ttl_seconds)
               VALUES (?,?,?,?)""",
            (key, holder, now_iso(), ttl_seconds),
        )
    except sqlite3.IntegrityError:
        busy = conn.execute(
            "SELECT holder FROM row_locks WHERE lock_key=?", (key,)
        ).fetchone()
        write_audit(
            conn,
            holder,
            "审查锁争用",
            f"dus:{dus_id}",
            {"holder": busy["holder"] if busy else None},
        )
        raise HTTPException(409, "三柱封存互斥：该审查正在被另一路封存") from None
    write_audit(conn, holder, "获取锁", key, {})


def release_seal_mutex(conn, dus_id: int) -> None:
    """封存事务收尾时释放互斥键（同事务内，不单独提交）。"""
    conn.execute("DELETE FROM row_locks WHERE lock_key=?", (seal_lock_key(dus_id),))


class LockIn(BaseModel):
    lock_key: str
    ttl_seconds: int = 300


@router.get("/api/locks")
def list_locks(authorization: AuthHeader):
    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            "SELECT lock_key,holder,acquired_at,ttl_seconds FROM row_locks ORDER BY acquired_at DESC"
        ).fetchall()
    return {"items": [dict(r) for r in rows]}


@router.post("/api/locks/acquire")
def acquire(body: LockIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
        busy = conn.execute(
            "SELECT holder FROM row_locks WHERE lock_key=?", (body.lock_key,)
        ).fetchone()
        if busy and busy["holder"] != user:
            write_audit(conn, user, "争用失败", body.lock_key, {"holder": busy["holder"]})
            conn.commit()
            raise HTTPException(409, "资源已被占用")
        conn.execute(
            """INSERT INTO row_locks(lock_key,holder,acquired_at,ttl_seconds)
               VALUES (?,?,?,?)
               ON CONFLICT(lock_key) DO UPDATE SET holder=excluded.holder,
                 acquired_at=excluded.acquired_at, ttl_seconds=excluded.ttl_seconds""",
            (body.lock_key, user, now_iso(), body.ttl_seconds),
        )
        write_audit(conn, user, "获取锁", body.lock_key, {})
        conn.commit()
    return {"lock_key": body.lock_key, "holder": user}


@router.post("/api/locks/release")
def release(body: LockIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
        row = conn.execute("SELECT holder FROM row_locks WHERE lock_key=?", (body.lock_key,)).fetchone()
        if not row:
            return {"released": False}
        if row["holder"] != user:
            raise HTTPException(403, "非锁持有人不可释放")
        conn.execute("DELETE FROM row_locks WHERE lock_key=?", (body.lock_key,))
        write_audit(conn, user, "释放锁", body.lock_key, {})
        conn.commit()
    return {"released": True}
