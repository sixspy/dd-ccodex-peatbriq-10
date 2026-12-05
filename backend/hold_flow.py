"""影子扣留圈服务（peatbriq-10 · 乙路）。

语义（落库正确性只贯彻一种）：
1. 错发车辆先入影子扣留圈（ship_holds 状态「影子扣留中」）；
2. 升正确认前，发运主账 ship_dispatches 保持原发运态「已发运」，
   不冲销、不回补垛吨、累计发运不冲减；
3. 确认升正时，用条件 UPDATE 把主账发运行原子改写为「扣留终结」，
   扣留行同步升正、客诉台账结案；任一条件不命中则整体回滚。

与甲路（ship_flow.issue_vehicle_return）共用进程内 correction_gate 与
库内「错发纠偏锁」、同一套双开守卫，禁止一边冲销一边扣留。
"""
from __future__ import annotations

from datetime import datetime, timezone

from backend import mutex, store
from backend.policy import (
    CASE_HOLD_CLOSED,
    CASE_HOLDING,
    HOLD_PROMOTED,
    HOLD_SHADOW,
    MIS_SHIP_LOCK,
    MODE_HOLD,
    SHIP_ACTIVE,
    SHIP_HOLD_CLOSED,
    ConflictError,
    PolicyError,
)


def list_holds(conn) -> list[dict]:
    return store.fetchall(
        conn,
        """
        SELECT h.*, d.dispatch_code, d.status AS ship_status,
               st.stack_code, cp.complaint_code, cp.mode AS complaint_mode
        FROM ship_holds h
        JOIN ship_dispatches d ON d.id=h.dispatch_id
        JOIN stack_pallets st ON st.id=d.stack_id
        LEFT JOIN customer_complaints cp ON cp.id=h.complaint_id
        ORDER BY h.id DESC
        """,
    )


def get_hold(conn, hold_id: int) -> dict | None:
    return store.fetchone(conn, "SELECT * FROM ship_holds WHERE id=?", (hold_id,))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _guard_no_double_open(conn, dispatch_id: int) -> None:
    ret = store.fetchone(
        conn, "SELECT id, return_code FROM ship_returns WHERE dispatch_id=?", (dispatch_id,)
    )
    if ret:
        raise ConflictError(
            f"发运单已整车退回冲销（退回指令 {ret['return_code']}），禁止再入影子扣留圈双开"
        )
    hold = store.fetchone(
        conn, "SELECT id, hold_code, status FROM ship_holds WHERE dispatch_id=?", (dispatch_id,)
    )
    if hold:
        raise ConflictError(
            f"发运单已在影子扣留圈 {hold['hold_code']}（{hold['status']}），禁止重复入圈"
        )


def enter_shadow_hold(
    conn,
    *,
    hold_code: str,
    dispatch_id: int,
    actor: str,
    complaint_id: int | None = None,
    circle: str = "影子扣留圈",
) -> dict:
    """车辆入影子扣留圈。只写扣留圈与台账状态，绝不改写发运主账。"""
    dispatch = store.fetchone(conn, "SELECT * FROM ship_dispatches WHERE id=?", (dispatch_id,))
    if not dispatch:
        raise LookupError("发运单不存在")
    if dispatch.get("status", SHIP_ACTIVE) != SHIP_ACTIVE:
        raise ConflictError(
            f"发运单当前状态为「{dispatch.get('status')}」，不能再引入影子扣留圈"
        )
    if store.fetchone(conn, "SELECT id FROM ship_holds WHERE hold_code=?", (hold_code,)):
        raise PolicyError(f"扣留圈编号已存在: {hold_code}")

    with mutex.correction_gate:
        mutex.acquire(conn, MIS_SHIP_LOCK, actor)
        try:
            now = _now()
            _guard_no_double_open(conn, dispatch_id)

            cur = conn.execute(
                """
                INSERT INTO ship_holds(
                    hold_code, complaint_id, dispatch_id, circle, tons_held,
                    status, actor, created_at, promoted_at
                ) VALUES (?,?,?,?,?,?,?,?, '')
                """,
                (
                    hold_code,
                    complaint_id,
                    dispatch_id,
                    circle,
                    float(dispatch["tons_out"]),
                    HOLD_SHADOW,
                    actor,
                    now,
                ),
            )
            hold_id = cur.lastrowid

            if complaint_id is not None:
                conn.execute(
                    "UPDATE customer_complaints SET status=? WHERE id=?",
                    (CASE_HOLDING, complaint_id),
                )

            store.write_journal(
                conn,
                actor,
                "hold.enter",
                f"hold:{hold_id}",
                {"hold_code": hold_code, "dispatch_id": dispatch_id,
                 "tons_held": float(dispatch["tons_out"]), "circle": circle},
            )
            conn.commit()
            return {"hold": get_hold(conn, hold_id), "dispatch": dispatch}
        except Exception:
            conn.rollback()
            raise
        finally:
            mutex.release(conn, MIS_SHIP_LOCK, actor)


def promote_hold(conn, hold_id: int, actor: str) -> dict:
    """扣留升正确认：原子改写主账发运行為「扣留终结」。"""
    hold = get_hold(conn, hold_id)
    if not hold:
        raise LookupError("扣留记录不存在")
    if hold["status"] == HOLD_PROMOTED:
        raise PolicyError("该扣留已升正为扣留终结，禁止重复确认")

    dispatch = store.fetchone(
        conn, "SELECT * FROM ship_dispatches WHERE id=?", (hold["dispatch_id"],)
    )
    if not dispatch:
        raise LookupError("扣留关联的发运单不存在")

    with mutex.correction_gate:
        mutex.acquire(conn, MIS_SHIP_LOCK, actor)
        try:
            now = _now()
            # 原子条件改写：只有主账仍是原发运态时才允许升正（挡住假扣留/并发退回）
            cur = conn.execute(
                """
                UPDATE ship_dispatches
                   SET status=?, correction_mode=?, corrected_at=?
                 WHERE id=? AND status=?
                """,
                (SHIP_HOLD_CLOSED, MODE_HOLD, now, hold["dispatch_id"], SHIP_ACTIVE),
            )
            if cur.rowcount != 1:
                raise ConflictError(
                    f"主账发运行已为「{dispatch.get('status')}」而非原发运态，"
                    "扣留升正未生效（禁止假扣留升正 / 双开争用）"
                )

            up = conn.execute(
                """
                UPDATE ship_holds SET status=?, promoted_at=?
                 WHERE id=? AND status=?
                """,
                (HOLD_PROMOTED, now, hold_id, HOLD_SHADOW),
            )
            if up.rowcount != 1:
                raise ConflictError("扣留行状态已变更，升正确认未生效")

            if hold.get("complaint_id"):
                conn.execute(
                    "UPDATE customer_complaints SET status=?, resolved_at=? WHERE id=?",
                    (CASE_HOLD_CLOSED, now, hold["complaint_id"]),
                )

            store.write_journal(
                conn,
                actor,
                "hold.promote",
                f"hold:{hold_id}",
                {"hold_code": hold["hold_code"], "dispatch_id": hold["dispatch_id"]},
            )
            conn.commit()
            return {
                "hold": get_hold(conn, hold_id),
                "complaint": store.fetchone(
                    conn, "SELECT * FROM customer_complaints WHERE id=?", (hold["complaint_id"],)
                )
                if hold.get("complaint_id")
                else None,
                "dispatch": store.fetchone(
                    conn, "SELECT * FROM ship_dispatches WHERE id=?", (hold["dispatch_id"],)
                ),
            }
        except Exception:
            conn.rollback()
            raise
        finally:
            mutex.release(conn, MIS_SHIP_LOCK, actor)


def hold_board(conn) -> dict:
    holds = list_holds(conn)
    shadow = sum(1 for h in holds if h["status"] == HOLD_SHADOW)
    promoted = sum(1 for h in holds if h["status"] == HOLD_PROMOTED)
    return {
        "recent": holds[:12],
        "shadow": shadow,
        "promoted": promoted,
        "total": len(holds),
        "shadow_tons": round(
            sum(float(h["tons_held"]) for h in holds if h["status"] == HOLD_SHADOW), 2
        ),
    }
