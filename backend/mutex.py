"""压砖结批与热值出证写口互斥。"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

from backend import store

# 进程内纠偏串行闸：app 全局共享一条 SQLite 连接，同步端点跑在线程池里；
# 与 mutex_holders 中的「错发纠偏锁」（跨连接 / 跨进程）叠加，
# 保证同进程内的退回 / 扣留 / 升正确认临界区不交错。
correction_gate = threading.Lock()


def acquire(conn, lock_name: str, actor: str, ttl_seconds: int = 120) -> dict:
    """原子认领互斥锁。

    以单条 INSERT ... ON CONFLICT DO UPDATE ... WHERE 完成「不存在/已过期/
    本持锁人重入」才改写的条件认领，避免 check-then-act 在多连接争用下双赢。
    被他人有效持有时写 lost 痕迹并抛 409。
    """
    now = datetime.now(timezone.utc)
    expires = now + timedelta(seconds=ttl_seconds)
    now_iso = now.isoformat()
    expires_iso = expires.isoformat()
    conn.execute(
        """
        INSERT INTO mutex_holders(lock_name, holder, generation, expires_at)
        VALUES (?, ?, 1, ?)
        ON CONFLICT(lock_name) DO UPDATE SET
          holder = excluded.holder,
          generation = mutex_holders.generation + 1,
          expires_at = excluded.expires_at
        WHERE mutex_holders.holder = excluded.holder
           OR mutex_holders.expires_at <= ?
        """,
        (lock_name, actor, expires_iso, now_iso),
    )
    held = store.fetchone(conn, "SELECT * FROM mutex_holders WHERE lock_name=?", (lock_name,))
    if held and held["holder"] != actor:
        exp = held.get("expires_at")
        if exp and datetime.fromisoformat(exp) > now:
            conn.execute(
                "INSERT INTO mutex_traces(lock_name, actor, outcome, created_at) VALUES (?,?,?,?)",
                (lock_name, actor, "lost", now_iso),
            )
            conn.commit()
            raise HTTPException(status_code=409, detail="互斥锁被占用")
    gen = int(held["generation"]) if held else 1
    conn.execute(
        "INSERT INTO mutex_traces(lock_name, actor, outcome, created_at) VALUES (?,?,?,?)",
        (lock_name, actor, "won", now_iso),
    )
    conn.commit()
    return {"lock_name": lock_name, "holder": actor, "generation": gen, "expires_at": expires_iso}


def release(conn, lock_name: str, actor: str) -> dict:
    held = store.fetchone(conn, "SELECT * FROM mutex_holders WHERE lock_name=?", (lock_name,))
    if not held:
        return {"ok": True}
    if held["holder"] != actor:
        raise HTTPException(status_code=403, detail="非持锁人")
    conn.execute("DELETE FROM mutex_holders WHERE lock_name=?", (lock_name,))
    conn.commit()
    return {"ok": True}


def require_holder(conn, lock_name: str, actor: str) -> dict:
    held = store.fetchone(conn, "SELECT * FROM mutex_holders WHERE lock_name=?", (lock_name,))
    if not held or held["holder"] != actor:
        raise HTTPException(status_code=409, detail="未持锁不得写正式行")
    return held


def list_state(conn) -> dict:
    return {
        "holders": store.fetchall(conn, "SELECT * FROM mutex_holders"),
        "traces": store.fetchall(
            conn, "SELECT * FROM mutex_traces ORDER BY id DESC LIMIT 80"
        ),
    }