"""泥炭压砖结批与热值出证业务规则。"""
from __future__ import annotations


class PolicyError(Exception):
    pass


class ConflictError(Exception):
    """纠偏争用 / 双开冲突：同一错发运已有终态或另一路纠偏占先。"""


# ---------------------------------------------------------------------------
# peatbriq-10 · 客诉退货台账：错发运纠偏「整车退回 / 影子扣留」择一
# ---------------------------------------------------------------------------
MIS_SHIP_LOCK = "错发纠偏锁"

MODE_RETURN = "整车退回"
MODE_HOLD = "影子扣留"
CORRECTION_MODES = (MODE_RETURN, MODE_HOLD)

# 发运主账 ship_dispatches.status 状态机
SHIP_ACTIVE = "已发运"            # 原发运态（影子扣留升正前保持）
SHIP_RETURNED = "已退回冲销"      # 甲路：退回指令与冲销同事务落库后的终态
SHIP_HOLD_CLOSED = "扣留终结"      # 乙路：影子扣留确认升正后的原子改写终态

# 客诉台账 customer_complaints.status
CASE_OPEN = "待纠偏"
CASE_HOLDING = "影子扣留中"
CASE_RETURNED = "已结案·整车退回"
CASE_HOLD_CLOSED = "已结案·影子扣留"

# 影子扣留圈 ship_holds.status
HOLD_SHADOW = "影子扣留中"
HOLD_PROMOTED = "已升正·扣留终结"

# 整车退回指令 ship_returns.status（与主账冲销同事务，落库即冲销完成）
RETURN_ISSUED = "已退回"


CERT_GRADES = ("优燃", "合格", "次品", "拒收")


def assert_pit_cleared(pit: dict) -> None:
    if not pit.get("cleared"):
        raise PolicyError("采掘塘未核清湿吨，禁止挂晾晒单")


def assert_rack_closed(rack: dict) -> None:
    if not rack.get("closed"):
        raise PolicyError("晾晒架次未收杆，禁止接入压砖机次")


def assert_shift_batched(shift: dict) -> None:
    if not shift.get("batched"):
        raise PolicyError("压砖机次未结批，禁止出具正式热值证")


def assert_formal_cert(cert: dict) -> None:
    if cert.get("is_shadow") or cert.get("status") != "正式":
        raise PolicyError("须绑定正式合格热值证方可发运扣垛吨")
    if cert.get("grade") in ("次品", "拒收"):
        raise PolicyError("热值证未达合格档，禁止发运扣垛")


def assert_stack_has_tons(stack: dict, need: float) -> None:
    tons = float(stack.get("remain_tons", 0))
    if tons + 1e-9 < need:
        raise PolicyError("垛余吨不足，无法发运扣减")


def grade_from_mj(mj_per_kg: float, moisture_pct: float) -> str:
    if mj_per_kg >= 19.5 and moisture_pct <= 22.0:
        return "优燃"
    if mj_per_kg >= 17.5 and moisture_pct <= 25.0:
        return "合格"
    if mj_per_kg >= 15.0:
        return "次品"
    return "拒收"


def handbook_blocks() -> list[dict]:
    from backend.domain_ref import HANDBOOK_APPEND

    base = [
        {
            "title": "湿基采掘",
            "body": "采掘塘核清湿吨并盖章后，才允许开晾晒架次。未清塘的湿吨不得写入晾晒含水采集。",
        },
        {
            "title": "晾晒含水",
            "body": "晾晒架次收杆后锁定含水曲线。快测仪未联机时允许手工录入，但须留痕。",
        },
        {
            "title": "机次结批",
            "body": "压砖机次结批戳记后，才允许出正式热值证。影子证仅供试算，不得用于垛入库或发运。",
        },
        {
            "title": "垛码发运",
            "body": "垛入库须绑合格正式热值证。发运扣吨同时减少垛余吨与发运配额，禁止无证扣吨。",
        },
        {
            "title": "争用",
            "body": "同一机次的结批与热值写口互斥。落败工班只记痕迹，不得覆盖正式证。",
        },
        {
            "title": "错发纠偏（peatbriq-10）",
            "body": "错发运必须在客诉台账中择一纠偏：整车退回时退回指令与发运主账冲销同事务，"
            "冲销失败则退回指令不留半截；影子扣留时车辆先入扣留圈，主账保持原发运态，"
            "确认升正后原子改写为扣留终结。两路共用「错发纠偏锁」，禁止一边冲销一边扣留双开。",
        },
    ]
    return base + list(HANDBOOK_APPEND)


DOMAIN_BLURB = """
泥炭压砖燃料台贯通湿基采掘登记、晾晒含水采集、压砖机次结批、热值检定出证、垛码入库与发运扣垛吨。
业务强调机次结批与正式热值证的先后不变量；外置氧弹热量计与含水快测仪保持空桩可联。
""".strip()