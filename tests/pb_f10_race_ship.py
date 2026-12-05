"""peatbriq-10 · 争用：错发纠偏锁下的双纠偏不得双成。

夹具「错发运双开纠偏」· 争用场景：
- 同一笔错发运，甲路（整车退回+冲销）与乙路（影子扣留入圈）并发争抢；
- 同一纠偏口被多个工号并发重复提交；
- 锁争用服务（mutex）本身必须只放一个持锁人，落败留 lost 痕迹；
- 交付脚本 scripts/race_pb_f10_ship.py 必须可独立跑通并报告 RACE PASS。
"""
from __future__ import annotations

import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import HTTPException

from backend import hold_flow, mutex, policy, store
from backend import ship_flow

ROOT = Path(__file__).resolve().parents[1]


def _prep_stubs(client, auth):
    client.patch("/api/stubs/moisture", headers=auth, json={"linked": True, "last_pct": 24.5})
    client.patch("/api/stubs/calorimeter", headers=auth, json={"linked": True, "last_mj_kg": 19.2})


def seed_one_mis_ship(client, auth, *, tag: str, code: str, tons_out: float = 20.0) -> dict:
    _prep_stubs(client, auth)
    r = client.post(
        "/api/ledgers",
        headers=auth,
        json={"ledger_code": f"CL-{tag}", "pit_id": 2, "wet_tons": 12.0},
    )
    assert r.status_code == 200, r.text
    lid = r.json()["id"]
    r = client.post(
        "/api/racks",
        headers=auth,
        json={"rack_code": f"DR-{tag}", "drying_mode": "露天条架", "ledger_ids": [lid]},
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
        json={"intake_code": f"IN-{tag}", "stack_id": 1, "cert_id": cid, "tons_in": 50.0},
    )
    assert r.status_code == 200, r.text
    r = client.post(
        "/api/dispatches",
        headers=auth,
        json={"dispatch_code": code, "stack_id": 1, "cert_id": cid,
              "tons_out": tons_out, "berth": "铁路侧线甲"},
    )
    assert r.status_code == 200, r.text
    return {"dispatch_id": r.json()["id"], "code": code, "tons_out": tons_out}


def _worker_call(did, i, mode, barrier, outcomes):
    """每个线程使用独立 SQLite 连接，模拟多工号 / 多进程争用。"""
    path = store.resolve_db()
    conn = store.open_db(Path(path))
    try:
        barrier.wait(timeout=15)
        actor = f"racer-{i:02d}"
        try:
            if mode == "return":
                res = ship_flow.issue_vehicle_return(
                    conn,
                    return_code=f"RT-RACE-{mode}-{i:02d}",
                    dispatch_id=did,
                    actor=actor,
                )
            else:
                res = hold_flow.enter_shadow_hold(
                    conn,
                    hold_code=f"HD-RACE-{mode}-{i:02d}",
                    dispatch_id=did,
                    actor=actor,
                )
            outcomes.append({"i": i, "mode": mode, "ok": True, "res": res})
        except Exception as e:  # 落败方：锁争用 409 或状态/唯一约束冲突
            outcomes.append(
                {
                    "i": i,
                    "mode": mode,
                    "ok": False,
                    "err": type(e).__name__,
                    "status": getattr(e, "status_code", None),
                    "detail": str(e),
                }
            )
    finally:
        conn.close()


def test_race_return_vs_hold_only_one_correction_wins(client, auth):
    seed = seed_one_mis_ship(client, auth, tag="RACEOPEN", code="SP-RACE-OPEN")
    did = seed["dispatch_id"]

    n = 8
    barrier = threading.Barrier(n)
    outcomes: list[dict] = []
    with ThreadPoolExecutor(max_workers=n) as pool:
        futures = [
            pool.submit(_worker_call, did, i, "return" if i % 2 == 0 else "hold", barrier, outcomes)
            for i in range(n)
        ]
        for f in futures:
            f.result(timeout=60)

    wins = [o for o in outcomes if o["ok"]]
    assert len(wins) == 1, f"争用出现双成/多成: {outcomes}"
    winner = wins[0]

    conn = store.open_db(Path(store.resolve_db()))
    try:
        rets = store.fetchall(conn, "SELECT * FROM ship_returns WHERE dispatch_id=?", (did,))
        holds = store.fetchall(conn, "SELECT * FROM ship_holds WHERE dispatch_id=?", (did,))
        assert len(rets) + len(holds) == 1, "必须全局只留一种纠偏记录"

        d = store.fetchone(conn, "SELECT * FROM ship_dispatches WHERE id=?", (did,))
        stack = store.fetchone(conn, "SELECT remain_tons FROM stack_pallets WHERE id=1")
        assert (
            store.fetchone(
                conn, "SELECT lock_name FROM mutex_holders WHERE lock_name=?", (policy.MIS_SHIP_LOCK,)
            )
            is None
        )
        traces = store.fetchall(
            conn,
            "SELECT outcome, COUNT(*) AS n FROM mutex_traces WHERE lock_name=? GROUP BY outcome",
            (policy.MIS_SHIP_LOCK,),
        )
        trace_map = {t["outcome"]: t["n"] for t in traces}
        assert trace_map.get("won", 0) >= 1
    finally:
        conn.close()

    if rets:
        # 甲路胜：主账冲销、垛吨只回补一次（30 + 20 = 50）
        assert winner["mode"] == "return"
        assert d["status"] == policy.SHIP_RETURNED
        assert abs(float(stack["remain_tons"]) - 50.0) < 0.01
    else:
        # 乙路胜：影子扣留中，主账保持原发运态，垛吨不动（30）
        assert winner["mode"] == "hold"
        assert holds[0]["status"] == policy.HOLD_SHADOW
        assert d["status"] == policy.SHIP_ACTIVE
        assert abs(float(stack["remain_tons"]) - 30.0) < 0.01

    # 落败者必须拿到明确的争用/冲突结果，而不是静默双成
    losers = [o for o in outcomes if not o["ok"]]
    assert len(losers) == n - 1
    assert all(o["status"] == 409 or o["err"] in ("ConflictError", "IntegrityError", "PolicyError")
               for o in losers), losers


def test_race_duplicate_returns_single_effect(client, auth):
    seed = seed_one_mis_ship(client, auth, tag="RACEDUP", code="SP-RACE-DUP")
    did = seed["dispatch_id"]

    n = 6
    barrier = threading.Barrier(n)
    outcomes: list[dict] = []

    def worker(i):
        path = store.resolve_db()
        conn = store.open_db(Path(path))
        try:
            barrier.wait(timeout=15)
            try:
                ship_flow.issue_vehicle_return(
                    conn,
                    return_code=f"RT-DUP-{i:02d}",
                    dispatch_id=did,
                    actor=f"dup-{i:02d}",
                )
                outcomes.append({"i": i, "ok": True})
            except Exception as e:
                outcomes.append(
                    {"i": i, "ok": False, "err": type(e).__name__, "status": getattr(e, "status_code", None)}
                )
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=n) as pool:
        list(pool.map(lambda i: worker(i), range(n)))

    assert sum(1 for o in outcomes if o["ok"]) == 1, outcomes
    conn = store.open_db(Path(store.resolve_db()))
    try:
        rets = store.fetchall(conn, "SELECT id FROM ship_returns WHERE dispatch_id=?", (did,))
        assert len(rets) == 1
        d = store.fetchone(conn, "SELECT status FROM ship_dispatches WHERE id=?", (did,))
        assert d["status"] == policy.SHIP_RETURNED
        stack = store.fetchone(conn, "SELECT remain_tons FROM stack_pallets WHERE id=1")
        # 冲销回补只能生效一次：30 + 20 = 50，绝不能 30 + 20*6
        assert abs(float(stack["remain_tons"]) - 50.0) < 0.01
    finally:
        conn.close()


def test_mutex_lock_service_is_exclusive(tmp_path):
    """锁争用服务：同名锁第二个工号必须落败并留 lost 痕迹。"""
    path = tmp_path / "mutex_service.db"
    store.bootstrap(path).close()
    c1 = store.open_db(path)
    c2 = store.open_db(path)
    try:
        info = mutex.acquire(c1, policy.MIS_SHIP_LOCK, "工长甲")
        assert info["holder"] == "工长甲"
        with pytest.raises(HTTPException) as exc:
            mutex.acquire(c2, policy.MIS_SHIP_LOCK, "工长乙")
        assert exc.value.status_code == 409

        last = store.fetchone(
            c2,
            "SELECT outcome, actor FROM mutex_traces WHERE lock_name=? ORDER BY id DESC LIMIT 1",
            (policy.MIS_SHIP_LOCK,),
        )
        assert last["outcome"] == "lost" and last["actor"] == "工长乙"

        mutex.release(c1, policy.MIS_SHIP_LOCK, "工长甲")
        info2 = mutex.acquire(c2, policy.MIS_SHIP_LOCK, "工长乙")
        assert info2["holder"] == "工长乙"
        mutex.release(c2, policy.MIS_SHIP_LOCK, "工长乙")
    finally:
        c1.close()
        c2.close()


def test_race_script_race_pb_f10_ship_passes():
    script = ROOT / "scripts" / "race_pb_f10_ship.py"
    assert script.is_file(), "缺少 scripts/race_pb_f10_ship.py"
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "RACE PASS" in proc.stdout
