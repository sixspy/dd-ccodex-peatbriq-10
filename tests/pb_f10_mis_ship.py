"""peatbriq-10 · 甲路：错发运整车退回。

验收契约：
- 客诉台账立案时「整车退回 / 影子扣留」择一；
- 整车退回指令与发运主账冲销必须同一事务，冲销失败则退回指令不留半截；
- 假已退（有退回痕迹而主账未冲销）不得被承认，禁止借半截状态重复纠偏；
- 已退回冲销的发运行终态，假可再发（旧单复用 / 重复纠偏）必须被拒；
- 发运页与客诉页必须承载该链路，且发运页不得同时亮退回与扣留两个动作。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from backend import policy, store
import backend.ship_flow as ship_flow

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 夹具：把主链路走到「已发运扣垛」，得到一笔可纠错的错发运
# ---------------------------------------------------------------------------
def _prep_stubs(client, auth):
    assert (
        client.patch(
            "/api/stubs/moisture",
            headers=auth,
            json={"linked": True, "last_pct": 24.5},
        ).status_code
        == 200
    )
    assert (
        client.patch(
            "/api/stubs/calorimeter",
            headers=auth,
            json={"linked": True, "last_mj_kg": 19.2},
        ).status_code
        == 200
    )


def seed_mis_ship(
    client,
    auth,
    *,
    tag: str = "F10RET",
    tons_in: float = 50.0,
    dispatch_code: str = "SP-F10-MIS",
    tons_out: float = 20.0,
) -> dict:
    """清塘可用的 2 号塘 → 晾晒 → 结批 → 合格正式证 → 入 1 号垛 → 发运。

    发运后 1 号垛余吨 = tons_in - tons_out（默认 30）。
    """
    _prep_stubs(client, auth)
    r = client.post(
        "/api/ledgers",
        headers=auth,
        json={
            "ledger_code": f"CL-{tag}",
            "pit_id": 2,
            "wet_tons": 12.0,
            "fibre_grade": "藓丘",
        },
    )
    assert r.status_code == 200, r.text
    ledger_id = r.json()["id"]

    r = client.post(
        "/api/racks",
        headers=auth,
        json={
            "rack_code": f"DR-{tag}",
            "drying_mode": "棚内翻晒",
            "ledger_ids": [ledger_id],
            "note": "peatbriq-10",
        },
    )
    assert r.status_code == 200, r.text
    rack_id = r.json()["id"]

    assert (
        client.post(
            "/api/dry-readings",
            headers=auth,
            json={"rack_id": rack_id, "use_stub": True},
        ).status_code
        == 200
    )
    assert client.post(f"/api/racks/{rack_id}/close", headers=auth).status_code == 200

    r = client.post(
        "/api/shifts",
        headers=auth,
        json={
            "shift_code": f"SH-{tag}",
            "machine_id": 1,
            "rack_ids": [rack_id],
            "brick_plan": 400,
            "note": "",
        },
    )
    assert r.status_code == 200, r.text
    shift_id = r.json()["id"]

    assert client.patch(
        f"/api/shifts/{shift_id}/bricks",
        headers=auth,
        json={"brick_count": 420},
    ).status_code == 200

    assert (
        client.post(
            "/api/cal-samples",
            headers=auth,
            json={"shift_id": shift_id, "moisture_pct": 22.0, "use_stub": True},
        ).status_code
        == 200
    )
    assert client.post(f"/api/shifts/{shift_id}/batch", headers=auth).status_code == 200

    r = client.post(
        "/api/certs",
        headers=auth,
        json={"cert_code": f"CF-{tag}", "shift_id": shift_id, "as_shadow": False},
    )
    assert r.status_code == 200, r.text
    cert_id = r.json()["id"]
    assert r.json()["grade"] == "合格"

    r = client.post(
        "/api/intakes",
        headers=auth,
        json={
            "intake_code": f"IN-{tag}",
            "stack_id": 1,
            "cert_id": cert_id,
            "tons_in": tons_in,
            "as_shadow": False,
        },
    )
    assert r.status_code == 200, r.text

    r = client.post(
        "/api/dispatches",
        headers=auth,
        json={
            "dispatch_code": dispatch_code,
            "stack_id": 1,
            "cert_id": cert_id,
            "tons_out": tons_out,
            "berth": "铁路侧线甲",
        },
    )
    assert r.status_code == 200, r.text
    dispatch = r.json()
    return {
        "cert_id": cert_id,
        "stack_id": 1,
        "dispatch_id": dispatch["id"],
        "dispatch_code": dispatch_code,
        "tons_out": tons_out,
        "remain_after_ship": round(tons_in - tons_out, 2),
    }


def db_conn():
    return store.open_db(store.resolve_db())


def file_return_case(client, auth, seed, *, code="KS-F10-RET-01"):
    r = client.post(
        "/api/complaints",
        headers=auth,
        json={
            "complaint_code": code,
            "dispatch_id": seed["dispatch_id"],
            "customer": "北洼砖业",
            "reason": "错发档位：合格证货物发成次品批次",
            "mode": policy.MODE_RETURN,
            "note": "车已在途，要求整车退回",
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# 页面与静态契约：起手发运页 + 客诉页
# ---------------------------------------------------------------------------
def test_ship_and_complaint_pages_carry_correction_chain(client):
    ship = client.get("/ship.html")
    assert ship.status_code == 200
    assert 'data-page="ship"' in ship.text
    assert "发运扣垛" in ship.text

    complaint_page = client.get("/complaint.html")
    assert complaint_page.status_code == 200
    assert 'data-page="complaint"' in complaint_page.text
    assert "客诉" in complaint_page.text

    appjs = client.get("/assets/app.js").text
    for term in ("renderShip", "renderComplaint", "/api/complaints", "整车退回", "错发纠偏锁"):
        assert term in appjs, f"app.js 缺少 {term}"

    shell = client.get("/assets/vue-shell.js").text
    assert "/complaint.html" in shell and "客诉" in shell
    assert "/hold.html" in shell and "扣留" in shell


def test_ship_page_never_lights_both_return_and_hold_actions(client, auth):
    """夹具乙的反面：发运页对同一发运单只能呈现一个纠偏去向入口。"""
    seed = seed_mis_ship(client, auth, tag="F10UI")
    appjs = client.get("/assets/app.js").text
    # 发运页渲染器自身不得直接出现退回/扣留写动作端点（纠偏动作只在客诉/扣留页）
    ship_fn = appjs.split("async function renderShip")[1].split("async function renderComplaint")[0]
    assert "/api/complaints/" not in ship_fn  # 发运页只跳转客诉页，不直接写纠偏
    assert "/hold" not in ship_fn  # 发运页不直接开扣留圈
    assert "登记客诉" in ship_fn  # 唯一纠偏入口是登记客诉·择一
    # 数据层：未立案的发运单同时没有 return_code / hold_code
    rows = client.get("/api/dispatches", headers=auth).json()
    row = next(d for d in rows if d["id"] == seed["dispatch_id"])
    assert row["status"] == policy.SHIP_ACTIVE
    assert not row.get("return_code")
    assert not row.get("hold_code")


# ---------------------------------------------------------------------------
# 甲路正确实现：同事务
# ---------------------------------------------------------------------------
def test_return_executes_in_one_transaction_with_reversal(client, auth):
    seed = seed_mis_ship(client, auth, tag="F10OK")
    case = file_return_case(client, auth, seed)
    assert case["status"] == policy.CASE_OPEN
    assert case["mode"] == policy.MODE_RETURN

    r = client.post(f"/api/complaints/{case['id']}/return", headers=auth, json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["complaint"]["status"] == policy.CASE_RETURNED
    assert body["dispatch"]["status"] == policy.SHIP_RETURNED
    assert body["dispatch"]["correction_mode"] == policy.MODE_RETURN
    assert body["return"]["dispatch_id"] == seed["dispatch_id"]
    assert float(body["return"]["tons_return"]) == seed["tons_out"]

    conn = db_conn()
    try:
        ret = store.fetchone(
            conn, "SELECT * FROM ship_returns WHERE dispatch_id=?", (seed["dispatch_id"],)
        )
        assert ret is not None and ret["status"] == "已退回"
        assert ret["return_code"] == f"RT-{case['complaint_code']}"

        dispatch = store.fetchone(
            conn, "SELECT * FROM ship_dispatches WHERE id=?", (seed["dispatch_id"],)
        )
        assert dispatch["status"] == policy.SHIP_RETURNED
        assert dispatch["corrected_at"] != ""

        stack = store.fetchone(conn, "SELECT remain_tons FROM stack_pallets WHERE id=1")
        # 发运扣了 20（余 30），整车退回同事务回补 → 50
        assert abs(float(stack["remain_tons"]) - 50.0) < 0.01

        complaint = store.fetchone(
            conn, "SELECT * FROM customer_complaints WHERE id=?", (case["id"],)
        )
        assert complaint["status"] == policy.CASE_RETURNED
        assert complaint["resolved_at"] != ""

        verbs = [
            r["verb"]
            for r in store.fetchall(
                conn,
                "SELECT verb FROM event_journal WHERE subject LIKE ? OR subject LIKE ?",
                (f"return:%", f"dispatch:{seed['dispatch_id']}"),
            )
        ]
        assert "ship.return" in verbs
        assert "ship.reverse" in verbs

        # 错发纠偏锁已释放，痕迹可查
        holder = store.fetchone(
            conn, "SELECT * FROM mutex_holders WHERE lock_name=?", (policy.MIS_SHIP_LOCK,)
        )
        assert holder is None
        won = store.fetchall(
            conn,
            "SELECT * FROM mutex_traces WHERE lock_name=? AND outcome='won'",
            (policy.MIS_SHIP_LOCK,),
        )
        assert won and all(t["actor"] == "briquer" for t in won)
    finally:
        conn.close()

    # 列表接口带出联查状态，客诉页/发运页据此只亮一个去向
    complaints = client.get("/api/complaints", headers=auth).json()
    listed = next(c for c in complaints if c["id"] == case["id"])
    assert listed["ship_status"] == policy.SHIP_RETURNED
    assert listed["return_code"] == f"RT-{case['complaint_code']}"
    assert not listed.get("hold_code")

    dispatches = client.get("/api/dispatches", headers=auth).json()
    drow = next(d for d in dispatches if d["id"] == seed["dispatch_id"])
    assert drow["status"] == policy.SHIP_RETURNED
    assert drow["return_code"] == f"RT-{case['complaint_code']}"
    assert not drow.get("hold_code")


def test_reversal_failure_rolls_back_return_instruction_half_state(client, auth, monkeypatch):
    """夹具甲：冲销未成却留退回半截 —— 正确实现必须整体回滚。"""
    seed = seed_mis_ship(client, auth, tag="F10FLT")
    case = file_return_case(client, auth, seed, code="KS-F10-FLT")

    def _boom(*args, **kwargs):
        raise RuntimeError("注入：发运主账冲销失败")

    with monkeypatch.context() as mp:
        mp.setattr(ship_flow, "reverse_main_account", _boom)
        r = client.post(f"/api/complaints/{case['id']}/return", headers=auth, json={})
        assert r.status_code == 500
        assert "注入" in r.json()["detail"]

        conn = db_conn()
        try:
            # 退回指令不得留半截
            assert (
                store.fetchone(
                    conn, "SELECT id FROM ship_returns WHERE dispatch_id=?", (seed["dispatch_id"],)
                )
                is None
            )
            # 主账保持原发运态
            d = store.fetchone(
                conn, "SELECT status FROM ship_dispatches WHERE id=?", (seed["dispatch_id"],)
            )
            assert d["status"] == policy.SHIP_ACTIVE
            # 垛吨未回补
            st = store.fetchone(conn, "SELECT remain_tons FROM stack_pallets WHERE id=1")
            assert abs(float(st["remain_tons"]) - seed["remain_after_ship"]) < 0.01
            # 台账未结案
            c = store.fetchone(conn, "SELECT status FROM customer_complaints WHERE id=?", (case["id"],))
            assert c["status"] == policy.CASE_OPEN
            # 锁已随失败路径释放，不留死锁
            assert (
                store.fetchone(
                    conn, "SELECT lock_name FROM mutex_holders WHERE lock_name=?", (policy.MIS_SHIP_LOCK,)
                )
                is None
            )
        finally:
            conn.close()

    # 故障解除后重试必须成功：证明没有半截状态卡链
    r = client.post(f"/api/complaints/{case['id']}/return", headers=auth, json={})
    assert r.status_code == 200, r.text
    conn = db_conn()
    try:
        d = store.fetchone(conn, "SELECT status FROM ship_dispatches WHERE id=?", (seed["dispatch_id"],))
        assert d["status"] == policy.SHIP_RETURNED
        st = store.fetchone(conn, "SELECT remain_tons FROM stack_pallets WHERE id=1")
        assert abs(float(st["remain_tons"]) - 50.0) < 0.01
        assert (
            store.fetchone(
                conn, "SELECT id FROM ship_returns WHERE dispatch_id=?", (seed["dispatch_id"],)
            )
            is not None
        )
    finally:
        conn.close()


def test_forged_fake_return_is_refused_not_honored(client, auth):
    """假已退：直接伪造一条「已退回」指令但主账仍原发运态，系统不得承认。"""
    seed = seed_mis_ship(client, auth, tag="F10FAKE")
    case = file_return_case(client, auth, seed, code="KS-F10-FAKE")

    conn = db_conn()
    try:
        now = "2026-12-05T08:00:00+00:00"
        conn.execute(
            """INSERT INTO ship_returns(return_code, complaint_id, dispatch_id, tons_return,
                   status, actor, created_at)
               VALUES (?,?,?,?, '已退回', 'ghost', ?)""",
            ("RT-FORGE-FAKE", case["id"], seed["dispatch_id"], seed["tons_out"], now),
        )
        conn.commit()
    finally:
        conn.close()

    r = client.post(f"/api/complaints/{case['id']}/return", headers=auth, json={})
    assert r.status_code == 409, r.text
    assert "退回" in r.json()["detail"]

    conn = db_conn()
    try:
        d = store.fetchone(conn, "SELECT status FROM ship_dispatches WHERE id=?", (seed["dispatch_id"],))
        assert d["status"] == policy.SHIP_ACTIVE  # 假已退没有把主账冲走
        st = store.fetchone(conn, "SELECT remain_tons FROM stack_pallets WHERE id=1")
        assert abs(float(st["remain_tons"]) - seed["remain_after_ship"]) < 0.01
        c = store.fetchone(conn, "SELECT status FROM customer_complaints WHERE id=?", (case["id"],))
        assert c["status"] == policy.CASE_OPEN  # 台账不被假痕迹结案
    finally:
        conn.close()


def test_return_terminal_blocks_repeat_and_fake_re_ship(client, auth):
    """假可再发：已冲销旧单不得重复纠偏、单号不得复用、旧行不得回活。"""
    seed = seed_mis_ship(client, auth, tag="F10DONE")
    case = file_return_case(client, auth, seed, code="KS-F10-DONE")
    assert client.post(f"/api/complaints/{case['id']}/return", headers=auth, json={}).status_code == 200

    # 同一案重复执行退回 → 400（终态）
    again = client.post(f"/api/complaints/{case['id']}/return", headers=auth, json={})
    assert again.status_code == 400

    # 同一发运单再立客诉案 → 409（择一已定，台账唯一）
    dup_case = client.post(
        "/api/complaints",
        headers=auth,
        json={
            "complaint_code": "KS-F10-DUP",
            "dispatch_id": seed["dispatch_id"],
            "mode": policy.MODE_HOLD,
            "reason": "再告一次",
        },
    )
    assert dup_case.status_code == 409

    # 旧发运单号复用（假可再发）→ 拒绝
    reuse = client.post(
        "/api/dispatches",
        headers=auth,
        json={
            "dispatch_code": seed["dispatch_code"],
            "stack_id": 1,
            "cert_id": seed["cert_id"],
            "tons_out": 1.0,
            "berth": "公路月台乙",
        },
    )
    assert reuse.status_code == 400

    # 退回回补的吨是真实在垛：允许用新单号重新发运（那是新业务，不是旧单回活）
    new_ship = client.post(
        "/api/dispatches",
        headers=auth,
        json={
            "dispatch_code": "SP-F10-RESHIP-NEW",
            "stack_id": 1,
            "cert_id": seed["cert_id"],
            "tons_out": 10.0,
            "berth": "公路月台乙",
        },
    )
    assert new_ship.status_code == 200, new_ship.text
    conn = db_conn()
    try:
        st = store.fetchone(conn, "SELECT remain_tons FROM stack_pallets WHERE id=1")
        # 退回后 50；新发 10 → 40
        assert abs(float(st["remain_tons"]) - 40.0) < 0.01
        old = store.fetchone(
            conn, "SELECT status FROM ship_dispatches WHERE id=?", (seed["dispatch_id"],)
        )
        assert old["status"] == policy.SHIP_RETURNED
    finally:
        conn.close()


def test_invalid_mode_and_viewer_write_are_rejected(client):
    # 只读账号不得立客诉案
    r = client.post("/api/login", json={"login_name": "viewer", "password": "peat-demo"})
    token = r.json()["token"]
    h = {"Authorization": f"Bearer {token}"}
    bad = client.post(
        "/api/complaints",
        headers=h,
        json={"complaint_code": "KS-V", "dispatch_id": 1, "mode": policy.MODE_RETURN},
    )
    assert bad.status_code == 401


def test_invalid_correction_mode_rejected(client, auth):
    seed = seed_mis_ship(client, auth, tag="F10MODE")
    r = client.post(
        "/api/complaints",
        headers=auth,
        json={
            "complaint_code": "KS-BADMODE",
            "dispatch_id": seed["dispatch_id"],
            "mode": "就地销毁",
            "reason": "野路子",
        },
    )
    assert r.status_code == 400
    assert "择一" in r.json()["detail"] or "模式" in r.json()["detail"]
