"""采样与定级出证。

hivepress-06 能力主链：折光仪空桩未通禁写正式折光。
本枪钉死【甲写法】（不混用乙路影子折光匣，写口不开第三路）：
capture_sample 先抢外置折光仪折光令牌 optics:refractometer，再在临界区内
重读 stub_refractometer 通码；接通校验与 nectar_samples 正式折光写入处于
同一写事务单元，未通即拒（PolicyError→400），正式读数区零新增行。
"""
from __future__ import annotations

from datetime import datetime, timezone

from backend import optics_stub, store
from backend.mutex import acquire, release, require_holder
from backend.policy import PolicyError, assert_fill_sealed, grade_from_metrics

# 进程级写口串行闸复用 optics_stub.MOUTH_LOCK：通码 PATCH 与采样写口同一把闸，
# 保证本进程内「重读通码 → 正式折光写入」临界区不被通码切换交错
# （单进程共享一条 sqlite 连接；DB 令牌 optics:refractometer 另负责持久痕迹
# 与跨连接争用，mutex 表 check-then-upsert 在多线程下的交错由该闸消除）。


def list_samples(conn, fill_id: int | None = None) -> list[dict]:
    if fill_id is None:
        return store.fetchall(conn, "SELECT * FROM nectar_samples ORDER BY id DESC")
    return store.fetchall(
        conn,
        "SELECT * FROM nectar_samples WHERE fill_id=? ORDER BY seq",
        (fill_id,),
    )


def capture_sample(
    conn,
    *,
    fill_id: int,
    moisture_pct: float | None,
    brix: float | None,
    actor: str,
) -> dict:
    fill = store.fetchone(conn, "SELECT * FROM drum_fills WHERE id=?", (fill_id,))
    if not fill:
        raise LookupError("桶批不存在")
    if not fill["sealed"]:
        raise PolicyError("未封存桶批禁止采样定级")
    # 进程级串行闸（与空桩通码 PATCH 共用）：与 DB 折光令牌共同保证
    # 并发双请求、通码切换与采样写口不交错。
    with optics_stub.MOUTH_LOCK:
        return _capture_sample_locked(
            conn,
            fill_id=fill_id,
            moisture_pct=moisture_pct,
            brix=brix,
            actor=actor,
        )


def _capture_sample_locked(
    conn,
    *,
    fill_id: int,
    moisture_pct: float | None,
    brix: float | None,
    actor: str,
) -> dict:
    # 甲写法：折光写口令牌串行化「通码校验 → 取数 → 正式折光插入」，
    # 异演员争用的败方在 acquire 处即收 409 并记 mutex_traces(lost)。
    acquire(conn, optics_stub.OPTICS_LOCK, actor)
    try:
        require_holder(conn, optics_stub.OPTICS_LOCK, actor)
        # 临界区内重读权威通码；校验与下面的正式折光写入之间不得有提交，
        # 禁止用请求体显式 brix（桥页缓存回填）绕过接通事实。
        state = optics_stub.read_state(conn)
        if not optics_stub.is_connected_state(state):
            # 拒绝事件进审计账；nectar_samples 正式读数区不插任何行。
            store.write_journal(
                conn,
                actor,
                "optics.refuse",
                optics_stub.OPTICS_LOCK,
                {
                    "fill_id": fill_id,
                    "reason": "stub_unlinked",
                    "brix_attempt": brix,
                    "moisture_attempt": moisture_pct,
                },
            )
            conn.commit()
            raise PolicyError(optics_stub.UNLINKED_WRITE_MESSAGE)

        source = "人工"
        if moisture_pct is None or brix is None:
            # 通码已在同一临界单元内确认接通；空桩只给糖度，湿度由人工补或反推示意。
            if state.get("last_brix") is None:
                raise PolicyError("外置折光仪已接通但无有效糖度读数")
            brix = float(state["last_brix"]) if brix is None else float(brix)
            if moisture_pct is None:
                moisture_pct = max(16.0, 95.0 - brix)
            source = "折光仪"
        else:
            brix = float(brix)
            moisture_pct = float(moisture_pct)

        prev = store.fetchone(
            conn,
            "SELECT COALESCE(MAX(seq),0) AS m FROM nectar_samples WHERE fill_id=?",
            (fill_id,),
        )
        seq = int(prev["m"]) + 1 if prev else 1
        now = datetime.now(timezone.utc).isoformat()
        cur = conn.execute(
            """INSERT INTO nectar_samples(fill_id, seq, moisture_pct, brix, source, captured_at)
               VALUES (?,?,?,?,?,?)""",
            (fill_id, seq, moisture_pct, brix, source, now),
        )
        sid = cur.lastrowid
        store.write_journal(
            conn,
            actor,
            "sample.capture",
            f"sample:{sid}",
            {
                "moisture": moisture_pct,
                "brix": brix,
                "source": source,
                "optics_token": optics_stub.OPTICS_LOCK,
            },
        )
        conn.commit()
        return store.fetchone(conn, "SELECT * FROM nectar_samples WHERE id=?", (sid,))
    finally:
        release(conn, optics_stub.OPTICS_LOCK, actor)


def list_tickets(conn) -> list[dict]:
    return store.fetchall(
        conn,
        """
        SELECT g.*, f.fill_code, f.sealed, d.drum_code
        FROM grade_tickets g
        JOIN drum_fills f ON f.id=g.fill_id
        JOIN drum_units d ON d.id=f.drum_id
        ORDER BY g.id DESC
        """,
    )


def get_ticket(conn, ticket_id: int) -> dict | None:
    return store.fetchone(
        conn,
        """
        SELECT g.*, f.fill_code, f.sealed AS fill_sealed, d.drum_code
        FROM grade_tickets g
        JOIN drum_fills f ON f.id=g.fill_id
        JOIN drum_units d ON d.id=f.drum_id
        WHERE g.id=?
        """,
        (ticket_id,),
    )


def issue_ticket(
    conn,
    *,
    ticket_code: str,
    fill_id: int,
    as_shadow: bool,
    actor: str,
) -> dict:
    fill = store.fetchone(conn, "SELECT * FROM drum_fills WHERE id=?", (fill_id,))
    if not fill:
        raise LookupError("桶批不存在")
    if not as_shadow:
        assert_fill_sealed(fill)

    samples = list_samples(conn, fill_id)
    if samples:
        latest = samples[-1]
        moisture = float(latest["moisture_pct"])
        brix = float(latest["brix"])
    elif as_shadow:
        # 影子证允许在封存前凭折光仪空桩读数开票，封存后升正；
        # hivepress-06 口径同样要求空桩通码为真，未通不得凭缓存糖度开票。
        state = optics_stub.read_state(conn)
        if not optics_stub.is_connected_state(state):
            raise PolicyError(optics_stub.UNLINKED_WRITE_MESSAGE)
        if state.get("last_brix") is None:
            raise PolicyError("外置折光仪空桩已接通但无有效糖度读数")
        brix = float(state["last_brix"])
        moisture = max(16.0, 95.0 - brix)
    else:
        raise PolicyError("无采样记录，禁止出正式定级证")
    grade = grade_from_metrics(moisture, brix)

    lock_name = f"grade:fill:{fill_id}"
    acquire(conn, lock_name, actor)
    try:
        require_holder(conn, lock_name, actor)
        now = datetime.now(timezone.utc).isoformat()
        status = "影子" if as_shadow else "正式"
        cur = conn.execute(
            """INSERT INTO grade_tickets(
                 ticket_code, fill_id, grade, moisture_pct, brix, is_shadow, status, operator, created_at
               ) VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                ticket_code,
                fill_id,
                grade,
                moisture,
                brix,
                1 if as_shadow else 0,
                status,
                actor,
                now,
            ),
        )
        tid = cur.lastrowid
        store.write_journal(
            conn,
            actor,
            "grade.issue",
            f"ticket:{tid}",
            {"grade": grade, "shadow": as_shadow},
        )
        conn.commit()
    finally:
        release(conn, lock_name, actor)
    return get_ticket(conn, tid)


def promote_shadow(conn, ticket_id: int, actor: str) -> dict:
    """影子定级证在桶批封存后升正。"""
    ticket = get_ticket(conn, ticket_id)
    if not ticket:
        raise LookupError("定级证不存在")
    if not ticket["is_shadow"]:
        raise PolicyError("非影子证无需升正")
    if not ticket["fill_sealed"]:
        raise PolicyError("桶批尚未封存，影子证不得升正")
    lock_name = f"grade:fill:{ticket['fill_id']}"
    acquire(conn, lock_name, actor)
    try:
        require_holder(conn, lock_name, actor)
        conn.execute(
            "UPDATE grade_tickets SET is_shadow=0, status='正式' WHERE id=?",
            (ticket_id,),
        )
        store.write_journal(conn, actor, "grade.promote", f"ticket:{ticket_id}", {})
        conn.commit()
    finally:
        release(conn, lock_name, actor)
    return get_ticket(conn, ticket_id)


def grade_board(conn) -> dict:
    rows = list_tickets(conn)
    formal = sum(1 for r in rows if not r["is_shadow"] and r["status"] == "正式")
    shadow = sum(1 for r in rows if r["is_shadow"])
    return {
        "ticket_count": len(rows),
        "formal_count": formal,
        "shadow_count": shadow,
        "sample_count": len(list_samples(conn)),
    }
