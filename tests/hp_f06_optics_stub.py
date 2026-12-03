"""hivepress-06 · 失败测甲（写口）：外置折光仪空桩未通，禁止落正式折光。

能力主链：折光仪空桩未通禁写正式折光。
本枪钉死【甲写法】：空桩接通校验与正式折光写入必须在同一数据库事务内；
未接通时正式读数区 nectar_samples 保持零新增行，请求硬拒（400）。
不实现、不混用乙路影子折光匣，写口之外不开第三路。

事故夹具「折光仪空桩未通却落正式折光」：
桥页把通码存成断开(linked=0)，却仍带着缓存糖度 81；定级采样请求显式回填
brix=88。旧写口仅在 brix 缺省时才查接通码，显式 brix 直接以 source=人工 落正式行。
"""
from __future__ import annotations

import pytest

from backend.policy import PolicyError
from backend import grade_flow
from hp_f06_support import (
    app_mod,
    build_sealed_fill,
    optics_patch,
    sample_count,
    sample_rows,
    sql_scalar,
)

CANON = "外置折光仪空桩未通"

# 收验 06-0 .. 06-11：12 种未通载荷变体，口径全部一致——零正式折光新增行。
UNLINKED_VARIANTS = [
    {"moisture_pct": 17.9, "brix": 88.0},
    {"moisture_pct": 18.2, "brix": 86.5},
    {"moisture_pct": 19.0, "brix": 81.0},
    {"moisture_pct": 16.5, "brix": 90.0},
    {"moisture_pct": 20.1, "brix": 75.5},
    {"moisture_pct": None, "brix": 84.0},
    {"moisture_pct": 18.0, "brix": None},
    {"moisture_pct": None, "brix": None},
    {"moisture_pct": 17.0, "brix": 79.9},
    {"moisture_pct": 21.5, "brix": 74.0},
    {"moisture_pct": 18.8, "brix": 82.25},
    {"moisture_pct": 17.2, "brix": 87.75},
]


def test_f06a_reproduce_accident_unlinked_explicit_brix(client, auth):
    """先用夹具「折光仪空桩未通却落正式折光」复现事故，再钉甲口径。"""
    fid = build_sealed_fill(
        client, auth, session_code="EX-F06A-REPRO", fill_code="F-F06A-REPRO"
    )
    # 桥页假绿动作：通码断开，却上送缓存糖度 81（旧服务端照存 last_brix=81）。
    r = optics_patch(client, auth, False, 81.0)
    assert r.status_code == 200, r.text

    before = sample_count(client, auth, fid)
    r = client.post(
        "/api/samples",
        headers=auth,
        json={"fill_id": fid, "moisture_pct": 17.9, "brix": 88.0},
    )
    # 甲口径：未通必须硬拒，且点名外置折光仪空桩。
    assert r.status_code == 400, f"未通却放行采样: {r.status_code} {r.text}"
    assert CANON in r.json()["detail"], r.json()["detail"]

    after = sample_count(client, auth, fid)
    assert before == 0 and after == 0, (
        f"事故/修复口径失败：正式读数区行数 {before} -> {after}（必须零新增）"
    )
    assert not any(float(row["brix"]) == 88.0 for row in sample_rows(client, auth, fid))
    assert sql_scalar(
        "SELECT COUNT(*) FROM nectar_samples WHERE fill_id=?", (fid,)
    ) == 0


def test_f06a_unlinked_omitted_brix_blocked(client, auth):
    """brix 缺省走空桩读数的旧支路也必须被同一闸门挡住。"""
    fid = build_sealed_fill(
        client, auth, session_code="EX-F06A-NULL", fill_code="F-F06A-NULL"
    )
    optics_patch(client, auth, False, None)
    assert sample_count(client, auth, fid) == 0
    r = client.post(
        "/api/samples", headers=auth, json={"fill_id": fid, "moisture_pct": 17.9}
    )
    assert r.status_code == 400, r.text
    assert CANON in r.json()["detail"]
    assert sample_count(client, auth, fid) == 0


@pytest.mark.parametrize("idx", list(range(12)), ids=[f"06-{i}" for i in range(12)])
def test_f06a_acceptance_unlinked_variants(client, auth, idx):
    """收验06-0..06-11：外置折光仪空桩未通，正式折光行数保持不变。"""
    fid = build_sealed_fill(
        client,
        auth,
        session_code=f"EX-F06A-V{idx}",
        fill_code=f"F-F06A-V{idx}",
    )
    optics_patch(client, auth, False, 81.0)
    body = {"fill_id": fid, **UNLINKED_VARIANTS[idx]}
    r = client.post("/api/samples", headers=auth, json=body)
    assert r.status_code == 400, f"收验{idx:02d} 未拦截: {r.status_code} {r.text}"
    assert CANON in r.json()["detail"]
    assert sample_count(client, auth, fid) == 0
    print(f"收验06-{idx}：外置折光仪空桩未通，正式折光行数=0（不变）")


def test_f06a_linked_path_still_writes_and_relock_blocks_again(client, auth):
    """正向对照：接通时正常写正式折光；再次断开必须立即恢复禁写。"""
    fid = build_sealed_fill(
        client, auth, session_code="EX-F06A-ON", fill_code="F-F06A-ON"
    )
    r = optics_patch(client, auth, True, 81.5)
    assert r.status_code == 200, r.text
    r = client.post(
        "/api/samples",
        headers=auth,
        json={"fill_id": fid, "moisture_pct": 17.5, "brix": 81.0},
    )
    assert r.status_code == 200, r.text
    rows = sample_rows(client, auth, fid)
    assert len(rows) == 1 and float(rows[0]["brix"]) == 81.0
    assert rows[0]["source"] == "人工"

    optics_patch(client, auth, False, None)
    r = client.post(
        "/api/samples",
        headers=auth,
        json={"fill_id": fid, "moisture_pct": 17.6, "brix": 82.0},
    )
    assert r.status_code == 400 and CANON in r.json()["detail"]
    rows = sample_rows(client, auth, fid)
    assert len(rows) == 1 and float(rows[0]["brix"]) == 81.0


def test_f06a_service_layer_transaction_gate_no_dangling(client, auth):
    """服务层直调：校验与写入同事务，拒写后连接无悬挂事务、零行。"""
    fid = build_sealed_fill(
        client, auth, session_code="EX-F06A-SVC", fill_code="F-F06A-SVC"
    )
    optics_patch(client, auth, False, 81.0)
    conn = app_mod.db()
    with pytest.raises(PolicyError) as exc:
        grade_flow.capture_sample(
            conn,
            fill_id=fid,
            moisture_pct=18.0,
            brix=87.0,
            actor="keeper",
        )
    assert CANON in str(exc.value)
    assert sql_scalar(
        "SELECT COUNT(*) FROM nectar_samples WHERE fill_id=?", (fid,)
    ) == 0
    # 拒写后同一连接仍可正常读（事务已收尾）。
    assert conn.execute("SELECT 1").fetchone()[0] == 1


def test_f06a_blocked_brix_cannot_reach_formal_ticket(client, auth):
    """被堵的幻影糖度不得继续开出正式定级证。"""
    fid = build_sealed_fill(
        client, auth, session_code="EX-F06A-TK", fill_code="F-F06A-TK"
    )
    optics_patch(client, auth, False, 81.0)
    blocked = client.post(
        "/api/samples",
        headers=auth,
        json={"fill_id": fid, "moisture_pct": 18.0, "brix": 88.0},
    )
    assert blocked.status_code == 400
    r = client.post(
        "/api/grades",
        headers=auth,
        json={"ticket_code": "G-F06A-BLOCKED", "fill_id": fid, "as_shadow": False},
    )
    assert r.status_code == 400
    assert sql_scalar(
        "SELECT COUNT(*) FROM grade_tickets WHERE fill_id=?", (fid,)
    ) == 0


def test_f06a_existing_main_flow_still_green_when_linked(client, auth):
    """回归：既有主流程在空桩接通前提下的采样/定级不受甲闸门影响。"""
    fid = build_sealed_fill(
        client, auth, session_code="EX-F06A-REG", fill_code="F-F06A-REG", drum_id=2
    )
    optics_patch(client, auth, True, 81.5)
    r = client.post(
        "/api/samples",
        headers=auth,
        json={"fill_id": fid, "moisture_pct": 17.5, "brix": 81.0},
    )
    assert r.status_code == 200, r.text
    r = client.post(
        "/api/grades",
        headers=auth,
        json={"ticket_code": "G-F06A-REG", "fill_id": fid, "as_shadow": False},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "正式"
