"""发运扣垛吨与泊位配额；peatbriq-10 错发运整车退回冲销（甲路）。"""
from __future__ import annotations

from datetime import datetime, timezone

from backend import store
from backend import calorific_flow
from backend import mutex
from backend import stack_flow
from backend.policy import (
    CASE_RETURNED,
    MIS_SHIP_LOCK,
    MODE_RETURN,
    RETURN_ISSUED,
    SHIP_ACTIVE,
    SHIP_RETURNED,
    ConflictError,
    PolicyError,
    assert_formal_cert,
    assert_stack_has_tons,
)


def list_dispatches(conn) -> list[dict]:
    return store.fetchall(
        conn,
        """
        SELECT d.*, st.stack_code, c.cert_code, c.grade,
               (SELECT cp.complaint_code FROM customer_complaints cp
                 WHERE cp.dispatch_id=d.id) AS complaint_code,
               (SELECT r.return_code FROM ship_returns r
                 WHERE r.dispatch_id=d.id) AS return_code,
               (SELECT h.hold_code FROM ship_holds h
                 WHERE h.dispatch_id=d.id) AS hold_code
        FROM ship_dispatches d
        JOIN stack_pallets st ON st.id=d.stack_id
        JOIN calorific_certs c ON c.id=d.cert_id
        ORDER BY d.id DESC
        """,
    )


def get_dispatch(conn, dispatch_id: int) -> dict | None:
    return store.fetchone(conn, "SELECT * FROM ship_dispatches WHERE id=?", (dispatch_id,))


def dispatch_tons(
    conn,
    *,
    dispatch_code: str,
    stack_id: int,
    cert_id: int,
    tons_out: float,
    berth: str,
    actor: str,
) -> dict:
    stack = stack_flow.get_stack(conn, stack_id)
    if not stack:
        raise LookupError("垛不存在")
    cert = calorific_flow.get_cert(conn, cert_id)
    if not cert:
        raise LookupError("热值证不存在")
    if float(tons_out) <= 0:
        raise PolicyError("发运吨须为正")
    assert_formal_cert(cert)
    assert_stack_has_tons(stack, tons_out)

    now = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        """INSERT INTO ship_dispatches(dispatch_code, stack_id, cert_id, tons_out, berth, created_at, operator)
           VALUES (?,?,?,?,?,?,?)""",
        (dispatch_code, stack_id, cert_id, tons_out, berth, now, actor),
    )
    did = cur.lastrowid
    new_rem = float(stack["remain_tons"]) - float(tons_out)
    label = "在储" if new_rem > 0.01 else "空垛"
    conn.execute(
        "UPDATE stack_pallets SET remain_tons=?, status=?, updated_at=? WHERE id=?",
        (max(0, new_rem), label, now, stack_id),
    )
    store.write_journal(
        conn,
        actor,
        "ship.dispatch",
        f"dispatch:{did}",
        {"tons_out": tons_out, "berth": berth},
    )
    conn.commit()
    return store.fetchone(
        conn,
        """
        SELECT d.*, st.stack_code, c.cert_code
        FROM ship_dispatches d
        JOIN stack_pallets st ON st.id=d.stack_id
        JOIN calorific_certs c ON c.id=d.cert_id
        WHERE d.id=?
        """,
        (did,),
    )


def ship_board(conn) -> dict:
    rows = list_dispatches(conn)[:10]
    all_rows = store.fetchall(conn, "SELECT tons_out, status FROM ship_dispatches")
    # 已整车退回冲销的发运行不再计入累计发运（吨已回补垛场）；
    # 影子扣留中保持原发运态、扣留终结为已处置离垛，均仍计发运。
    shipped = sum(
        float(r["tons_out"])
        for r in all_rows
        if r.get("status", SHIP_ACTIVE) != SHIP_RETURNED
    )
    reversed_tons = sum(
        float(r["tons_out"]) for r in all_rows if r.get("status") == SHIP_RETURNED
    )
    return {
        "recent": rows,
        "shipped_tons": round(shipped, 2),
        "reversed_tons": round(reversed_tons, 2),
        "dispatch_total": len(all_rows),
    }


# ---------------------------------------------------------------------------
# peatbriq-10 · 甲路：整车退回指令 + 发运主账冲销（同一事务）
# ---------------------------------------------------------------------------
def reverse_main_account(conn, dispatch: dict, now: str, actor: str) -> int:
    """发运主账冲销原语：条件改写发运行并把整车吨回补垛位。

    抽成独立函数便于故障注入测试（冲销失败时上层事务整体回滚）。
    返回条件更新命中行数；并发争用下状态已变则返回 0。
    """
    cur = conn.execute(
        """
        UPDATE ship_dispatches
           SET status=?, correction_mode=?, corrected_at=?
         WHERE id=? AND status=?
        """,
        (SHIP_RETURNED, MODE_RETURN, now, dispatch["id"], SHIP_ACTIVE),
    )
    if cur.rowcount != 1:
        raise ConflictError("发运主账已非原发运态，冲销未生效（争用落败或已纠偏）")

    tons = float(dispatch["tons_out"])
    stack = stack_flow.get_stack(conn, dispatch["stack_id"])
    new_rem = float(stack["remain_tons"]) + tons
    label = "在储" if new_rem > 0.01 else "空垛"
    conn.execute(
        "UPDATE stack_pallets SET remain_tons=?, status=?, updated_at=? WHERE id=?",
        (round(max(0.0, new_rem), 4), label, now, stack["id"]),
    )
    return cur.rowcount


def _guard_no_double_open(conn, dispatch_id: int) -> None:
    """锁内复核：该发运单不得已有退回指令或扣留圈记录（禁止双开）。"""
    ret = store.fetchone(
        conn, "SELECT id, return_code FROM ship_returns WHERE dispatch_id=?", (dispatch_id,)
    )
    if ret:
        raise ConflictError(
            f"发运单已存在整车退回指令 {ret['return_code']}（疑似半截退回），禁止重复纠偏"
        )
    hold = store.fetchone(
        conn, "SELECT id, hold_code, status FROM ship_holds WHERE dispatch_id=?", (dispatch_id,)
    )
    if hold:
        raise ConflictError(
            f"发运单已入影子扣留圈 {hold['hold_code']}（{hold['status']}），禁止一边扣留一边冲销"
        )


def issue_vehicle_return(
    conn,
    *,
    return_code: str,
    dispatch_id: int,
    actor: str,
    complaint_id: int | None = None,
) -> dict:
    """下达整车退回指令并同事务冲销发运主账。

    任一写步骤失败 → 回滚全部：退回指令、主账状态、垛吨回补、台账结案都不留半截。
    进程内过 correction_gate，库内持「错发纠偏锁」，与扣留圈 / 重复提交互斥。
    """
    with mutex.correction_gate:
        dispatch = get_dispatch(conn, dispatch_id)
        if not dispatch:
            raise LookupError("发运单不存在")
        if dispatch.get("status", SHIP_ACTIVE) != SHIP_ACTIVE:
            raise ConflictError(
                f"发运单当前状态为「{dispatch.get('status')}」，不得再次整车退回冲销"
            )
        if store.fetchone(conn, "SELECT id FROM ship_returns WHERE return_code=?", (return_code,)):
            raise PolicyError(f"退回指令号已存在: {return_code}")

        mutex.acquire(conn, MIS_SHIP_LOCK, actor)
        try:
            now = datetime.now(timezone.utc).isoformat()
            _guard_no_double_open(conn, dispatch_id)

            cur = conn.execute(
                """
                INSERT INTO ship_returns(
                    return_code, complaint_id, dispatch_id, tons_return,
                    status, actor, created_at
                ) VALUES (?,?,?,?,?,?,?)
                """,
                (
                    return_code,
                    complaint_id,
                    dispatch_id,
                    float(dispatch["tons_out"]),
                    RETURN_ISSUED,
                    actor,
                    now,
                ),
            )
            return_id = cur.lastrowid

            # 冲销主账 + 回补垛吨（失败抛错 → 下方 rollback，退回指令一并消失）
            reverse_main_account(conn, dispatch, now, actor)

            if complaint_id is not None:
                conn.execute(
                    "UPDATE customer_complaints SET status=?, resolved_at=? WHERE id=?",
                    (CASE_RETURNED, now, complaint_id),
                )

            store.write_journal(
                conn,
                actor,
                "ship.return",
                f"return:{return_id}",
                {"return_code": return_code, "dispatch_id": dispatch_id,
                 "tons_return": float(dispatch["tons_out"])},
            )
            store.write_journal(
                conn,
                actor,
                "ship.reverse",
                f"dispatch:{dispatch_id}",
                {"return_id": return_id, "tons_reversed": float(dispatch["tons_out"])},
            )
            conn.commit()
            return {
                "return": store.fetchone(conn, "SELECT * FROM ship_returns WHERE id=?", (return_id,)),
                "dispatch": get_dispatch(conn, dispatch_id),
            }
        except Exception:
            conn.rollback()
            raise
        finally:
            mutex.release(conn, MIS_SHIP_LOCK, actor)