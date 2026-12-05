"""peatbriq-10 · 乙路：影子扣留（mirage hold）。

验收契约：
- 车辆先入影子扣留圈，主账发运行在扣留升正前保持原发运态（已发运），
  垛吨不回补、累计发运不冲减；
- 确认升正时原子改写发运行為「扣留终结」，扣留行同步升正、台账结案；
- 禁止一边冲销一边扣留双开：已走退回 / 已入扣留的单子不得再走另一路；
- 假扣留中（主账已终结却挂着影子扣留）不得被确认升正；
- 扣留页 / 总览页 / 登录页五页齐备且带关键契约文案。
"""
from __future__ import annotations

from backend import policy, store


def _prep_stubs(client, auth):
    client.patch("/api/stubs/moisture", headers=auth, json={"linked": True, "last_pct": 24.5})
    client.patch("/api/stubs/calorimeter", headers=auth, json={"linked": True, "last_mj_kg": 19.2})


def seed_mis_ship(client, auth, *, tag, dispatch_code, tons_out=20.0, tons_in=50.0):
    _prep_stubs(client, auth)
    r = client.post(
        "/api/ledgers",
        headers=auth,
        json={"ledger_code": f"CL-{tag}", "pit_id": 2, "wet_tons": 12.0, "fibre_grade": "藓丘"},
    )
    assert r.status_code == 200, r.text
    lid = r.json()["id"]
    r = client.post(
        "/api/racks",
        headers=auth,
        json={"rack_code": f"DR-{tag}", "drying_mode": "棚内翻晒", "ledger_ids": [lid], "note": "f10"},
    )
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    assert client.post("/api/dry-readings", headers=auth, json={"rack_id": rid, "use_stub": True}).status_code == 200
    assert client.post(f"/api/racks/{rid}/close", headers=auth).status_code == 200
    r = client.post(
        "/api/shifts",
        headers=auth,
        json={"shift_code": f"SH-{tag}", "machine_id": 1, "rack_ids": [rid], "brick_plan": 400},
    )
    assert r.status_code == 200, r.text
    sid = r.json()["id"]
    assert client.patch(f"/api/shifts/{sid}/bricks", headers=auth, json={"brick_count": 420}).status_code == 200
    assert client.post(
        "/api/cal-samples", headers=auth, json={"shift_id": sid, "moisture_pct": 22.0, "use_stub": True}
    ).status_code == 200
    assert client.post(f"/api/shifts/{sid}/batch", headers=auth).status_code == 200
    r = client.post(
        "/api/certs", headers=auth, json={"cert_code": f"CF-{tag}", "shift_id": sid, "as_shadow": False}
    )
    assert r.status_code == 200, r.text
    cid = r.json()["id"]
    r = client.post(
        "/api/intakes",
        headers=auth,
        json={"intake_code": f"IN-{tag}", "stack_id": 1, "cert_id": cid, "tons_in": tons_in},
    )
    assert r.status_code == 200, r.text
    r = client.post(
        "/api/dispatches",
        headers=auth,
        json={"dispatch_code": dispatch_code, "stack_id": 1, "cert_id": cid,
              "tons_out": tons_out, "berth": "铁路侧线甲"},
    )
    assert r.status_code == 200, r.text
    return {
        "cert_id": cid,
        "dispatch_id": r.json()["id"],
        "dispatch_code": dispatch_code,
        "tons_out": tons_out,
        "remain_after_ship": round(tons_in - tons_out, 2),
    }


def db_conn():
    return store.open_db(store.resolve_db())


def file_case(client, auth, seed, *, code, mode):
    r = client.post(
        "/api/complaints",
        headers=auth,
        json={
            "complaint_code": code,
            "dispatch_id": seed["dispatch_id"],
            "customer": "苔原物流",
            "reason": "错发运：车辆未按客诉要求改道",
            "mode": mode,
            "note": "",
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# 五页中的扣留页 / 总览页 / 登录页
# ---------------------------------------------------------------------------
def test_hold_overview_login_pages_present(client):
    hold_page = client.get("/hold.html")
    assert hold_page.status_code == 200
    assert 'data-page="hold"' in hold_page.text
    assert "扣留" in hold_page.text

    home = client.get("/index.html")
    assert home.status_code == 200
    assert 'data-page="home"' in home.text

    login = client.get("/login.html")
    assert login.status_code == 200
    assert 'id="login-form"' in login.text
    assert "briquer" in login.text

    appjs = client.get("/assets/app.js").text
    for term in ("renderHold", "/api/holds", "/api/holds/", "影子扣留圈", "确认升正", "扣留终结"):
        assert term in appjs, f"app.js 缺少 {term}"

    css = client.get("/assets/app.css").text
    assert ".badge" in css


# ---------------------------------------------------------------------------
# 乙路：影子扣留中，主账不动
# ---------------------------------------------------------------------------
def test_shadow_hold_keeps_original_ship_state(client, auth):
    seed = seed_mis_ship(client, auth, tag="F10MIR", dispatch_code="SP-F10-MIR", tons_out=20.0)
    case = file_case(client, auth, seed, code="KS-F10-MIR", mode=policy.MODE_HOLD)

    r = client.post(f"/api/complaints/{case['id']}/hold", headers=auth, json={})
    assert r.status_code == 200, r.text
    body = r.json()
    hold = body["hold"]
    assert hold["status"] == policy.HOLD_SHADOW
    assert hold["hold_code"] == f"HD-{case['complaint_code']}"
    assert hold["circle"] == "影子扣留圈"
    assert abs(float(hold["tons_held"]) - 20.0) < 0.01
    assert body["complaint"]["status"] == policy.CASE_HOLDING

    # 主账发运行保持原发运态
    dispatches = client.get("/api/dispatches", headers=auth).json()
    d = next(x for x in dispatches if x["id"] == seed["dispatch_id"])
    assert d["status"] == policy.SHIP_ACTIVE
    assert d["hold_code"] == hold["hold_code"]
    assert not d.get("return_code")

    # 垛吨不回补；累计发运仍含该 20t（主账未冲销）
    conn = db_conn()
    try:
        st = store.fetchone(conn, "SELECT remain_tons FROM stack_pallets WHERE id=1")
        assert abs(float(st["remain_tons"]) - seed["remain_after_ship"]) < 0.01
    finally:
        conn.close()
    dash = client.get("/api/dashboard", headers=auth).json()
    assert abs(float(dash["ship"]["shipped_tons"]) - 20.0) < 0.01
    assert dash["complaint"]["holding"] >= 1
    assert dash["hold"]["shadow"] >= 1

    holds = client.get("/api/holds", headers=auth).json()
    assert any(h["id"] == hold["id"] and h["status"] == policy.HOLD_SHADOW for h in holds)

    complaints = client.get("/api/complaints", headers=auth).json()
    listed = next(c for c in complaints if c["id"] == case["id"])
    assert listed["status"] == policy.CASE_HOLDING
    assert listed["ship_status"] == policy.SHIP_ACTIVE  # 台账视角：主账仍是原发运态


# ---------------------------------------------------------------------------
# 乙路：确认升正 → 原子改写扣留终结
# ---------------------------------------------------------------------------
def test_confirm_hold_atomically_rewrites_to_hold_closed(client, auth):
    seed = seed_mis_ship(client, auth, tag="F10PROM", dispatch_code="SP-F10-PROM", tons_out=15.0)
    case = file_case(client, auth, seed, code="KS-F10-PROM", mode=policy.MODE_HOLD)
    hold = client.post(f"/api/complaints/{case['id']}/hold", headers=auth, json={}).json()["hold"]

    r = client.post(f"/api/holds/{hold['id']}/confirm", headers=auth, json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["hold"]["status"] == policy.HOLD_PROMOTED
    assert body["hold"]["promoted_at"] != ""
    assert body["dispatch"]["status"] == policy.SHIP_HOLD_CLOSED
    assert body["dispatch"]["correction_mode"] == policy.MODE_HOLD
    assert body["complaint"]["status"] == policy.CASE_HOLD_CLOSED
    assert body["complaint"]["resolved_at"] != ""

    conn = db_conn()
    try:
        d = store.fetchone(conn, "SELECT status FROM ship_dispatches WHERE id=?", (seed["dispatch_id"],))
        assert d["status"] == policy.SHIP_HOLD_CLOSED
        st = store.fetchone(conn, "SELECT remain_tons FROM stack_pallets WHERE id=1")
        # 扣留终结不是退回：垛吨不回补（发运扣减保持）
        assert abs(float(st["remain_tons"]) - seed["remain_after_ship"]) < 0.01
        verbs = [
            x["verb"]
            for x in store.fetchall(
                conn,
                "SELECT verb FROM event_journal WHERE verb IN ('hold.enter','hold.promote')",
            )
        ]
        assert "hold.enter" in verbs and "hold.promote" in verbs
        assert (
            store.fetchone(
                conn, "SELECT lock_name FROM mutex_holders WHERE lock_name=?", (policy.MIS_SHIP_LOCK,)
            )
            is None
        )
    finally:
        conn.close()

    # 重复确认必须被拒
    again = client.post(f"/api/holds/{hold['id']}/confirm", headers=auth, json={})
    assert again.status_code == 400


# ---------------------------------------------------------------------------
# 双开禁止：两路互斥
# ---------------------------------------------------------------------------
def test_return_and_hold_are_mutually_exclusive(client, auth):
    # 单子 A：走甲路退回并结案
    a = seed_mis_ship(client, auth, tag="F10XRA", dispatch_code="SP-F10-XRA", tons_out=20.0)
    ca = file_case(client, auth, a, code="KS-F10-XRA", mode=policy.MODE_RETURN)
    assert client.post(f"/api/complaints/{ca['id']}/return", headers=auth, json={}).status_code == 200

    # 已退回的单子不能再立扣留案
    dup = client.post(
        "/api/complaints",
        headers=auth,
        json={"complaint_code": "KS-F10-XRA2", "dispatch_id": a["dispatch_id"], "mode": policy.MODE_HOLD},
    )
    assert dup.status_code == 409

    # 单子 B：走乙路入圈
    b = seed_mis_ship(client, auth, tag="F10XRB", dispatch_code="SP-F10-XRB", tons_out=10.0)
    cb = file_case(client, auth, b, code="KS-F10-XRB", mode=policy.MODE_HOLD)
    assert client.post(f"/api/complaints/{cb['id']}/hold", headers=auth, json={}).status_code == 200

    # 已择影子扣留的案子不能再触发整车退回（发运页/客诉页都不该有这个双开口）
    cross = client.post(f"/api/complaints/{cb['id']}/return", headers=auth, json={})
    assert cross.status_code == 409

    # 账实核对：两次造数各入库 50；A 发 20 后整车退回回补 20；B 发 10 走扣留不回补
    conn = db_conn()
    try:
        st = store.fetchone(conn, "SELECT remain_tons FROM stack_pallets WHERE id=1")
        # 50(A入库) + 50(B入库) - 20(A发) - 10(B发) + 20(A退回) = 90
        assert abs(float(st["remain_tons"]) - 90.0) < 0.01
        ra = store.fetchone(conn, "SELECT id FROM ship_returns WHERE dispatch_id=?", (a["dispatch_id"],))
        hb = store.fetchone(conn, "SELECT id,status FROM ship_holds WHERE dispatch_id=?", (b["dispatch_id"],))
        assert ra is not None
        assert hb is not None and hb["status"] == policy.HOLD_SHADOW
        # 全局没有任何单子双开
        double = store.fetchall(
            conn,
            """
            SELECT d.id FROM ship_dispatches d
            WHERE EXISTS (SELECT 1 FROM ship_returns r WHERE r.dispatch_id=d.id)
              AND EXISTS (SELECT 1 FROM ship_holds h WHERE h.dispatch_id=d.id)
            """,
        )
        assert double == []
    finally:
        conn.close()


def test_fake_holding_against_terminal_main_row_cannot_promote(client, auth):
    """假扣留中：主账已是「已退回冲销」，伪造的影子扣留不得升正。"""
    seed = seed_mis_ship(client, auth, tag="F10FAKEH", dispatch_code="SP-F10-FAKEH", tons_out=20.0)
    case = file_case(client, auth, seed, code="KS-F10-FAKEH", mode=policy.MODE_RETURN)
    assert client.post(f"/api/complaints/{case['id']}/return", headers=auth, json={}).status_code == 200

    conn = db_conn()
    try:
        now = "2026-12-05T09:00:00+00:00"
        cur = conn.execute(
            """INSERT INTO ship_holds(hold_code, complaint_id, dispatch_id, circle, tons_held,
                   status, actor, created_at)
               VALUES (?, NULL, ?, '影子扣留圈', ?, '影子扣留中', 'ghost', ?)""",
            ("HD-FORGE-HOLD", seed["dispatch_id"], seed["tons_out"], now),
        )
        fake_hid = cur.lastrowid
        conn.commit()
    finally:
        conn.close()

    r = client.post(f"/api/holds/{fake_hid}/confirm", headers=auth, json={})
    assert r.status_code == 409, r.text

    conn = db_conn()
    try:
        d = store.fetchone(conn, "SELECT status FROM ship_dispatches WHERE id=?", (seed["dispatch_id"],))
        assert d["status"] == policy.SHIP_RETURNED  # 假扣留没有把主账改写成扣留终结
        h = store.fetchone(conn, "SELECT status FROM ship_holds WHERE id=?", (fake_hid,))
        assert h["status"] == policy.HOLD_SHADOW  # 升正回滚，不留半升正
    finally:
        conn.close()


def test_hold_requires_write_role(client):
    r = client.post("/api/login", json={"login_name": "viewer", "password": "peat-demo"})
    h = {"Authorization": f"Bearer {r.json()['token']}"}
    # 只读巡察不能入圈
    r2 = client.post("/api/complaints/1/hold", headers=h, json={})
    assert r2.status_code == 401
    r3 = client.post("/api/holds/1/confirm", headers=h, json={})
    assert r3.status_code == 401
