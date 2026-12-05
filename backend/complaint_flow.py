"""客诉退货台账服务（peatbriq-10）。

分歧裁决后的主链路：错发运必须在客诉台账中「整车退回 / 影子扣留」择一，
全局只保留一种纠偏结局。本服务是唯一台账入口：

- file_complaint：立案并记录择一方式（一笔发运单只能立一案）；
- execute_return：甲路，委托 ship_flow.issue_vehicle_return
  （退回指令与发运主账冲销同事务）；
- enter_hold：乙路第一步，委托 hold_flow.enter_shadow_hold
  （入影子扣留圈，主账保持原发运态）；
- confirm_hold：乙路第二步，委托 hold_flow.promote_hold
  （确认后原子改写为扣留终结）。

跨路调用、重复立案、终态重复操作一律抛 ConflictError(409)/PolicyError(400)。
"""
from __future__ import annotations

from datetime import datetime, timezone

from backend import hold_flow, store, ship_flow
from backend.policy import (
    CASE_HOLD_CLOSED,
    CASE_HOLDING,
    CASE_OPEN,
    CASE_RETURNED,
    CORRECTION_MODES,
    MODE_HOLD,
    MODE_RETURN,
    ConflictError,
    PolicyError,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def list_complaints(conn) -> list[dict]:
    return store.fetchall(
        conn,
        """
        SELECT cp.*, d.dispatch_code, d.tons_out, d.status AS ship_status,
               st.stack_code,
               r.return_code, r.status AS return_status,
               h.hold_code, h.status AS hold_status
        FROM customer_complaints cp
        JOIN ship_dispatches d ON d.id=cp.dispatch_id
        JOIN stack_pallets st ON st.id=d.stack_id
        LEFT JOIN ship_returns r ON r.complaint_id=cp.id
        LEFT JOIN ship_holds h ON h.complaint_id=cp.id
        ORDER BY cp.id DESC
        """,
    )


def get_complaint(conn, complaint_id: int) -> dict | None:
    return store.fetchone(
        conn, "SELECT * FROM customer_complaints WHERE id=?", (complaint_id,)
    )


def file_complaint(
    conn,
    *,
    complaint_code: str,
    dispatch_id: int,
    mode: str,
    actor: str,
    customer: str = "",
    reason: str = "",
    note: str = "",
) -> dict:
    if mode not in CORRECTION_MODES:
        raise PolicyError("错发纠偏方式必须在「整车退回」与「影子扣留」之间择一")
    dispatch = ship_flow.get_dispatch(conn, dispatch_id)
    if not dispatch:
        raise LookupError("发运单不存在")
    if store.fetchone(conn, "SELECT id FROM customer_complaints WHERE complaint_code=?", (complaint_code,)):
        raise PolicyError(f"客诉单号已存在: {complaint_code}")
    existing = store.fetchone(
        conn, "SELECT complaint_code FROM customer_complaints WHERE dispatch_id=?", (dispatch_id,)
    )
    if existing:
        raise ConflictError(
            f"该发运单已立客诉案 {existing['complaint_code']}，纠偏方式择一已定，禁止重复立案"
        )
    # 绕过台账直接存在的纠偏痕迹（历史半截/双开数据）也不得再立案
    if store.fetchone(conn, "SELECT id FROM ship_returns WHERE dispatch_id=?", (dispatch_id,)):
        raise ConflictError("该发运单已有整车退回指令痕迹，禁止再立客诉案")
    if store.fetchone(conn, "SELECT id FROM ship_holds WHERE dispatch_id=?", (dispatch_id,)):
        raise ConflictError("该发运单已在影子扣留圈，禁止再立客诉案")
    if dispatch.get("status") not in ("已发运", None):
        raise ConflictError(f"发运单已为「{dispatch.get('status')}」终态，无需再立纠偏案")

    now = _now()
    cur = conn.execute(
        """
        INSERT INTO customer_complaints(
            complaint_code, dispatch_id, customer, reason, mode, status,
            note, actor, created_at, resolved_at
        ) VALUES (?,?,?,?,?,?,?,?,?, '')
        """,
        (complaint_code, dispatch_id, customer, reason, mode, CASE_OPEN, note, actor, now),
    )
    cid = cur.lastrowid
    store.write_journal(
        conn,
        actor,
        "complaint.file",
        f"complaint:{cid}",
        {"complaint_code": complaint_code, "dispatch_id": dispatch_id, "mode": mode},
    )
    conn.commit()
    return get_complaint(conn, cid)


def _load_open_case(conn, complaint_id: int, expected_mode: str) -> dict:
    case = get_complaint(conn, complaint_id)
    if not case:
        raise LookupError("客诉台账不存在")
    if case["status"] == CASE_RETURNED:
        raise PolicyError("客诉案已结案（整车退回），禁止重复纠偏")
    if case["status"] == CASE_HOLD_CLOSED:
        raise PolicyError("客诉案已结案（影子扣留终结），禁止重复纠偏")
    if case["mode"] != expected_mode:
        other = MODE_HOLD if expected_mode == MODE_RETURN else MODE_RETURN
        raise ConflictError(
            f"本案择一方式为「{case['mode']}」，不能改走「{expected_mode}」"
            f"（另一路为「{other}」），禁止双开"
        )
    return case


def execute_return(conn, complaint_id: int, actor: str) -> dict:
    """甲路执行：整车退回指令 + 发运主账冲销同事务。"""
    case = _load_open_case(conn, complaint_id, MODE_RETURN)
    return_code = f"RT-{case['complaint_code']}"
    result = ship_flow.issue_vehicle_return(
        conn,
        return_code=return_code,
        dispatch_id=case["dispatch_id"],
        actor=actor,
        complaint_id=case["id"],
    )
    return {
        "complaint": get_complaint(conn, case["id"]),
        "return": result["return"],
        "dispatch": result["dispatch"],
    }


def enter_hold(conn, complaint_id: int, actor: str) -> dict:
    """乙路第一步：车辆引入影子扣留圈（主账保持原发运态）。"""
    case = _load_open_case(conn, complaint_id, MODE_HOLD)
    hold_code = f"HD-{case['complaint_code']}"
    result = hold_flow.enter_shadow_hold(
        conn,
        hold_code=hold_code,
        dispatch_id=case["dispatch_id"],
        actor=actor,
        complaint_id=case["id"],
    )
    return {"complaint": get_complaint(conn, case["id"]), "hold": result["hold"]}


def confirm_hold(conn, hold_id: int, actor: str) -> dict:
    """乙路第二步：扣留升正，原子改写发运行為扣留终结。"""
    return hold_flow.promote_hold(conn, hold_id, actor)


def complaint_board(conn) -> dict:
    rows = list_complaints(conn)
    counts = {
        "total": len(rows),
        "open": sum(1 for r in rows if r["status"] == CASE_OPEN),
        "holding": sum(1 for r in rows if r["status"] == CASE_HOLDING),
        "returned": sum(1 for r in rows if r["status"] == CASE_RETURNED),
        "hold_closed": sum(1 for r in rows if r["status"] == CASE_HOLD_CLOSED),
    }
    return {**counts, "recent": rows[:12]}
