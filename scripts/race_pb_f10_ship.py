#!/usr/bin/env python3
"""race_pb_f10_ship · peatbriq-10 错发运双开纠偏争用脚本。

复现夹具「错发运双开纠偏 · 争用双纠偏双成」：
  场景一：同一笔错发运，8 个工号并发，半数走整车退回（甲）、半数走影子扣留（乙）；
  场景二：同一笔错发运，6 个工号并发重复下达整车退回。

每个工作线程使用独立 SQLite 连接（模拟多工号 / 多进程），共用「错发纠偏锁」
与发运行状态机。脚本以业务不变量判定成败：
  - 每个发运单最终至多一条退回指令或一条扣留记录（择一，无双开）；
  - 终态与胜出通道一致；垛吨回补只生效一次；
  - 落败方拿到 409 锁争用或状态冲突，而非静默双成。

用法：
  python scripts/race_pb_f10_ship.py [--db PATH] [--workers N]
默认在临时目录建库，不触碰 data/peatbriq.db（库文件照旧）。
"""
from __future__ import annotations

import argparse
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend import hold_flow, policy, store, ship_flow  # noqa: E402


def build_world(db_path: Path) -> tuple[int, int]:
    """建库 + 种子 + 一条合格正式证链路上的两笔错发运，返回 (mix_did, dup_did)。"""
    conn = store.bootstrap(db_path)
    now = "2026-12-05T08:00:00+00:00"
    try:
        conn.execute(
            "UPDATE stack_pallets SET remain_tons=100.0, status='在储', updated_at=? WHERE id=1",
            (now,),
        )
        cur = conn.execute(
            """INSERT INTO press_shifts(
                   shift_code, machine_id, batched, batch_token, batched_at,
                   brick_count, feed_tons, status, operator, note, created_at)
               VALUES ('SH-RACE-10', 1, 1, 'RACETOKEN', ?, 420, 12.0, '已结批',
                       'race-seed', 'race_pb_f10_ship', ?)""",
            (now, now),
        )
        shift_id = cur.lastrowid
        cur = conn.execute(
            """INSERT INTO calorific_certs(
                   cert_code, shift_id, grade, mj_per_kg, moisture_pct,
                   is_shadow, status, operator, created_at)
               VALUES ('CF-RACE-10', ?, '合格', 19.0, 22.0, 0, '正式',
                       'race-seed', ?)""",
            (shift_id, now),
        )
        cert_id = cur.lastrowid
        conn.commit()

        mix = ship_flow.dispatch_tons(
            conn,
            dispatch_code="SP-RACE-MIX-10",
            stack_id=1,
            cert_id=cert_id,
            tons_out=20.0,
            berth="铁路侧线甲",
            actor="race-seed",
        )
        dup = ship_flow.dispatch_tons(
            conn,
            dispatch_code="SP-RACE-DUP-10",
            stack_id=1,
            cert_id=cert_id,
            tons_out=10.0,
            berth="公路月台乙",
            actor="race-seed",
        )
        return int(mix["id"]), int(dup["id"])
    finally:
        conn.close()


def _race_mixed_worker(db_path: Path, did: int, i: int, mode: str, barrier: threading.Barrier, out: list):
    conn = store.open_db(db_path)
    try:
        barrier.wait(timeout=20)
        actor = f"racer-{i:02d}"
        try:
            if mode == "return":
                ship_flow.issue_vehicle_return(
                    conn,
                    return_code=f"RT-RACE-MIX-{i:02d}",
                    dispatch_id=did,
                    actor=actor,
                )
            else:
                hold_flow.enter_shadow_hold(
                    conn,
                    hold_code=f"HD-RACE-MIX-{i:02d}",
                    dispatch_id=did,
                    actor=actor,
                )
            out.append({"i": i, "mode": mode, "ok": True})
        except Exception as e:  # noqa: BLE001 - 争用落败是预期路径
            out.append(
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


def run_mixed_race(db_path: Path, did: int, workers: int = 8) -> list[dict]:
    barrier = threading.Barrier(workers)
    out: list[dict] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [
            pool.submit(
                _race_mixed_worker,
                db_path,
                did,
                i,
                "return" if i % 2 == 0 else "hold",
                barrier,
                out,
            )
            for i in range(workers)
        ]
        for f in futs:
            f.result(timeout=60)
    return out


def run_duplicate_return_race(db_path: Path, did: int, workers: int = 6) -> list[dict]:
    barrier = threading.Barrier(workers)
    out: list[dict] = []

    def worker(i: int):
        conn = store.open_db(db_path)
        try:
            barrier.wait(timeout=20)
            try:
                ship_flow.issue_vehicle_return(
                    conn,
                    return_code=f"RT-RACE-DUP-{i:02d}",
                    dispatch_id=did,
                    actor=f"dup-{i:02d}",
                )
                out.append({"i": i, "ok": True})
            except Exception as e:  # noqa: BLE001
                out.append(
                    {"i": i, "ok": False, "err": type(e).__name__,
                     "status": getattr(e, "status_code", None)}
                )
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(worker, range(workers)))
    return out


def snapshot(db_path: Path, did: int) -> dict:
    conn = store.open_db(db_path)
    try:
        return {
            "dispatch": store.fetchone(conn, "SELECT status, correction_mode FROM ship_dispatches WHERE id=?", (did,)),
            "returns": store.fetchall(conn, "SELECT return_code, actor FROM ship_returns WHERE dispatch_id=?", (did,)),
            "holds": store.fetchall(conn, "SELECT hold_code, status, actor FROM ship_holds WHERE dispatch_id=?", (did,)),
            "stack_remain": store.fetchone(conn, "SELECT remain_tons FROM stack_pallets WHERE id=1")["remain_tons"],
            "lock_holders": store.fetchall(conn, "SELECT holder, generation FROM mutex_holders WHERE lock_name=?", (policy.MIS_SHIP_LOCK,)),
            "traces": store.fetchall(
                conn,
                "SELECT outcome, COUNT(*) AS n FROM mutex_traces WHERE lock_name=? GROUP BY outcome",
                (policy.MIS_SHIP_LOCK,),
            ),
        }
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="peatbriq-10 错发运双开纠偏争用脚本")
    parser.add_argument("--db", default="", help="SQLite 路径（默认临时库，不碰 data/peatbriq.db）")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args(argv)

    if args.db:
        db_path = Path(args.db)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        cleanup = False
    else:
        tmpdir = tempfile.mkdtemp(prefix="race_pb_f10_")
        db_path = Path(tmpdir) / "race_pb_f10.db"
        cleanup = True

    print("=== race_pb_f10_ship · peatbriq-10 错发运双开纠偏争用 ===")
    print(f"db: {db_path}")
    mix_did, dup_did = build_world(db_path)
    print(f"seed dispatches: mix={mix_did}(20t) dup={dup_did}(10t)；1号垛预置 100t，两笔发运后余 70t")

    failures: list[str] = []

    # 场景一：两路并发双开
    mixed = run_mixed_race(db_path, mix_did, workers=args.workers)
    mix_wins = [o for o in mixed if o["ok"]]
    mix_snap = snapshot(db_path, mix_did)
    mix_return_won = bool(mix_snap["returns"])
    print("\n[场景1] 整车退回 vs 影子扣留 并发争用")
    for o in sorted(mixed, key=lambda x: x["i"]):
        if o["ok"]:
            print(f"  worker {o['i']:02d} [{o['mode']:<6}] WIN")
        else:
            print(f"  worker {o['i']:02d} [{o['mode']:<6}] LOSE {o['err']}"
                  f"{(' status=' + str(o['status'])) if o.get('status') else ''}")
    print(f"  结果: 成功 {len(mix_wins)} / {len(mixed)}；"
          f"退回行 {len(mix_snap['returns'])}，扣留行 {len(mix_snap['holds'])}，"
          f"主账状态={mix_snap['dispatch']['status']}，垛余吨={mix_snap['stack_remain']}")

    if len(mix_wins) != 1:
        failures.append(f"场景1 成功数={len(mix_wins)}，期望恰好 1（双纠偏双成）")
    if len(mix_snap["returns"]) + len(mix_snap["holds"]) != 1:
        failures.append("场景1 同一发运单出现退回+扣留双开或无纠偏记录")
    # 造数后垛余 70（100 - mix20 - dup10）；此刻场景二尚未跑
    if mix_return_won:
        if mix_snap["dispatch"]["status"] != policy.SHIP_RETURNED:
            failures.append("场景1 甲路胜出但主账未改写为已退回冲销")
        if abs(float(mix_snap["stack_remain"]) - 90.0) > 0.01:
            failures.append(f"场景1 甲路退回回补 20 后垛余吨应为 90，实际 {mix_snap['stack_remain']}")
    else:
        if mix_snap["dispatch"]["status"] != policy.SHIP_ACTIVE:
            failures.append("场景1 乙路胜出但主账未保持原发运态")
        if mix_snap["holds"][0]["status"] != policy.HOLD_SHADOW:
            failures.append("场景1 乙路扣留状态应为影子扣留中")
        if abs(float(mix_snap["stack_remain"]) - 70.0) > 0.01:
            failures.append(f"场景1 扣留不回补，垛余吨应为 70，实际 {mix_snap['stack_remain']}")

    # 场景二：同口重复退回（dup 单发运扣 10，唯一退回回补 10）
    dup_out = run_duplicate_return_race(db_path, dup_did, workers=6)
    dup_wins = [o for o in dup_out if o["ok"]]
    dup_snap = snapshot(db_path, dup_did)
    print("\n[场景2] 6 工号并发重复下达整车退回")
    for o in sorted(dup_out, key=lambda x: x["i"]):
        tag = "WIN " if o["ok"] else f"LOSE {o['err']}"
        print(f"  dup-{o['i']:02d}: {tag}")
    print(f"  结果: 成功 {len(dup_wins)} / {len(dup_out)}；退回行 {len(dup_snap['returns'])}，"
          f"主账状态={dup_snap['dispatch']['status']}，垛余吨={dup_snap['stack_remain']}")
    if len(dup_wins) != 1:
        failures.append(f"场景2 重复退回成功数={len(dup_wins)}，期望恰好 1")
    if len(dup_snap["returns"]) != 1:
        failures.append("场景2 退回指令应只落一条")
    if dup_snap["dispatch"]["status"] != policy.SHIP_RETURNED:
        failures.append("场景2 主账应为已退回冲销")
    # 全局垛账：70 + 场景1胜出通道效应（甲 +20 / 乙 +0）+ 场景2唯一退回 +10
    expected_stack = 100.0 if mix_return_won else 80.0
    if abs(float(dup_snap["stack_remain"]) - expected_stack) > 0.01:
        failures.append(
            f"场景2 后垛余吨应为 {expected_stack}（回补只能生效一次），实际 {dup_snap['stack_remain']}"
        )

    print("\n[锁痕迹] " + ", ".join(f"{t['outcome']}={t['n']}" for t in dup_snap["traces"]))
    if dup_snap["lock_holders"]:
        failures.append(f"争用结束后错发纠偏锁仍被持有: {dup_snap['lock_holders']}")

    if cleanup:
        print(f"\n临时库保留于: {db_path}")

    if failures:
        print("\nRACE FAIL:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("\nRACE PASS: 争用下双纠偏未双成，每笔错发运全局只留一种纠偏落库。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
