"""外置折光仪空桩。

hivepress-06 钉死【甲写法】：空桩接通码（linked）与正式折光写入必须同事务对齐。
- 通码为断开时，服务端不得保留任何随请求上送的缓存/回填糖度，从源头消灭
  「linked=0 与 last_brix=81 并存」的通码假绿（mirage brix）；
- 写口（grade_flow.capture_sample）在折光令牌 OPTICS_LOCK 临界区内用
  read_state 重读通码，未通即拒，正式读数区零新增行。
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone

from backend import store

# 外置折光仪空桩折光令牌（写口互斥锁名，争用失败测按此名核验 lost 痕迹）。
OPTICS_LOCK = "optics:refractometer"

# 进程级通码/写口串行闸：通码变更（PATCH）与采样写口的「重读通码→写正式折光」
# 临界区共用此闸，杜绝通码在校验与写入之间被切换导致的错位（本进程共享一条
# sqlite 连接；跨进程争用另由 mutex 表 OPTICS_LOCK 兜底）。
MOUTH_LOCK = threading.Lock()

# 验收与报错统一点名口径：必须出现「外置折光仪空桩未通」原串。
CANON_UNLINKED = "外置折光仪空桩未通"
UNLINKED_WRITE_MESSAGE = (
    "外置折光仪空桩未通：折光仪未接通，禁止写入正式折光读数；"
    "接通校验与正式折光写入在同一数据库事务内，未接通时正式读数区保持零新增行。"
)


def ensure(conn) -> None:
    if not store.fetchone(conn, "SELECT id FROM stub_refractometer WHERE id=1"):
        conn.execute(
            "INSERT INTO stub_refractometer(id, linked, last_brix, updated_at) VALUES (1,0,NULL,NULL)"
        )


def read_state(conn) -> dict:
    """纯读空桩行；不在读路径提交事务，供写口事务临界区内重读通码。"""
    return store.fetchone(conn, "SELECT * FROM stub_refractometer WHERE id=1") or {}


def get_state(conn) -> dict:
    ensure(conn)
    conn.commit()
    return read_state(conn)


def is_connected_state(state: dict | None) -> bool:
    return bool(state and state.get("linked"))


def is_linked(conn) -> bool:
    return is_connected_state(read_state(conn))


def patch_state(conn, linked: bool, last_brix: float | None, actor: str) -> dict:
    with MOUTH_LOCK:
        ensure(conn)
        now = datetime.now(timezone.utc).isoformat()
        linked_flag = 1 if linked else 0
        # 通码断开即「空桩未通」：上送的 last_brix 只可能是本地缓存/桥页回填的幻影值，
        # 一律不得落为该空桩的当前读数（审计 payload 保留 submitted_brix 备查）。
        stored_brix = float(last_brix) if linked and last_brix is not None else None
        conn.execute(
            "UPDATE stub_refractometer SET linked=?, last_brix=?, updated_at=? WHERE id=1",
            (linked_flag, stored_brix, now),
        )
        store.write_journal(
            conn,
            actor,
            "stub.refractometer",
            "optics",
            {
                "linked": linked,
                "brix": stored_brix,
                "submitted_brix": last_brix,
                "mirage_cleared": bool((not linked) and last_brix is not None),
            },
        )
        conn.commit()
        return get_state(conn)
