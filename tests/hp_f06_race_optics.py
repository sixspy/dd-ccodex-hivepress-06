"""hivepress-06 · 争用失败测：外置折光仪空桩折光令牌 optics:refractometer。

并发双请求争用折光写口令牌：
- 同一 keeper 令牌 120 路并发（压迫 > 110）打未通空桩的回填写口；
- 双演员（keeper / keeper2）Barrier 齐发争用同一折光令牌，败方收 409 并留
  mutex_traces(outcome=lost)；
无论哪种争用，败方/全部请求都不得新增正式折光行，基线行的行数与原值保持不变。
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from hp_f06_support import (
    build_sealed_fill,
    insert_writer,
    optics_patch,
    sample_rows,
)

TOKEN = "optics:refractometer"
N_BURST = 120  # 压迫目标 > 110


def _seed_baseline(client, auth, session_code: str, fill_code: str, drum_id: int = 1):
    """接通空桩写一条基线正式折光行（原数 1，原值 brix=80.0），随后切未通假绿态。"""
    fid = build_sealed_fill(
        client, auth, session_code=session_code, fill_code=fill_code, drum_id=drum_id
    )
    r = optics_patch(client, auth, True, 81.5)
    assert r.status_code == 200, r.text
    r = client.post(
        "/api/samples",
        headers=auth,
        json={"fill_id": fid, "moisture_pct": 17.8, "brix": 80.0},
    )
    assert r.status_code == 200, r.text
    rows = sample_rows(client, auth, fid)
    assert len(rows) == 1 and float(rows[0]["brix"]) == 80.0
    # 桥页假绿态：通码断开，仍带缓存糖度 81。
    assert optics_patch(client, auth, False, 81.0).status_code == 200
    return fid


def test_f06_race_burst_120_unlinked_keeps_formal_rows(client, auth):
    fid = _seed_baseline(
        client, auth, session_code="EX-F06R-BURST", fill_code="F-F06R-BURST"
    )
    payloads = [
        {"fill_id": fid, "moisture_pct": 17.9, "brix": 88.0},
        {"fill_id": fid, "moisture_pct": 18.2, "brix": 86.5},
        {"fill_id": fid, "moisture_pct": 17.5},  # brix 缺省，走空桩读数支路
        {"fill_id": fid, "moisture_pct": None, "brix": 87.25},
    ]
    barrier = threading.Barrier(N_BURST)

    def one(i: int):
        barrier.wait()
        rr = client.post("/api/samples", headers=auth, json=payloads[i % len(payloads)])
        return rr.status_code

    with ThreadPoolExecutor(max_workers=N_BURST) as pool:
        statuses = list(pool.map(one, range(N_BURST)))

    assert 200 not in statuses, f"未通并发竟有写入成功: {[s for s in statuses if s == 200][:5]}"
    unexpected = sorted({s for s in statuses if s not in (400, 409)})
    assert not unexpected, f"出现非预期状态码 {unexpected}；分布={ {s: statuses.count(s) for s in set(statuses)} }"

    rows = sample_rows(client, auth, fid)
    assert len(rows) == 1, f"败方/并发后正式折光行数必须保持原数 1，实际 {len(rows)}"
    assert float(rows[0]["brix"]) == 80.0, "基线正式折光原值被改动"
    print(f"race burst N={N_BURST} status分布={ {s: statuses.count(s) for s in sorted(set(statuses))} }")


def test_f06_race_two_actors_token_loser_keeps_row(client, auth):
    fid = _seed_baseline(
        client, auth, session_code="EX-F06R-PAIR", fill_code="F-F06R-PAIR", drum_id=2
    )
    auth2 = insert_writer(client, "keeper2")

    barrier = threading.Barrier(2)
    outcomes: dict[str, int] = {}
    errors: dict[str, str] = {}

    def race(name: str, headers: dict, brix: float):
        try:
            barrier.wait(timeout=10)
            rr = client.post(
                "/api/samples",
                headers=headers,
                json={"fill_id": fid, "moisture_pct": 18.0, "brix": brix},
            )
            outcomes[name] = rr.status_code
            if rr.status_code >= 400:
                errors[name] = rr.json().get("detail", "")
        except Exception as exc:  # noqa: BLE001 - 争用下记录异常用于断言
            errors[name] = repr(exc)
            outcomes[name] = -1

    t1 = threading.Thread(target=race, args=("keeper", auth, 88.0))
    t2 = threading.Thread(target=race, args=("keeper2", auth2, 87.0))
    t1.start()
    t2.start()
    t1.join(timeout=20)
    t2.join(timeout=20)
    assert not t1.is_alive() and not t2.is_alive(), "并发请求线程超时"

    assert set(outcomes.values()) <= {400, 409}, f"双演员争用结果异常: {outcomes} {errors}"
    assert 200 not in outcomes.values()
    # 至少一方吃到令牌争用失败（409）或双方都被未通闸门拒（400）；核心是零写入。
    rows = sample_rows(client, auth, fid)
    assert len(rows) == 1 and float(rows[0]["brix"]) == 80.0

    traces = client.get("/api/mutex", headers=auth).json()["traces"]
    optics_traces = [t for t in traces if t["lock_name"] == TOKEN]
    print(f"optics token traces={[(t['actor'], t['outcome']) for t in optics_traces]}")
    # 双演员争用下应留下 won/lost 痕迹（若调度使双方都在闸门处被拒，也至少有 won 痕迹）。
    assert optics_traces, "折光令牌必须在 mutex_traces 留痕"


def test_f06_race_token_endpoint_records_lost(client, auth):
    """直接构造两个不同演员抢同一折光令牌：败方必须 409 且记 lost。"""
    auth2 = insert_writer(client, "keeper3")
    r1 = client.post("/api/mutex/acquire", headers=auth, json={"lock_name": TOKEN})
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/mutex/acquire", headers=auth2, json={"lock_name": TOKEN})
    assert r2.status_code == 409, r2.text
    traces = client.get("/api/mutex", headers=auth).json()["traces"]
    assert any(
        t["lock_name"] == TOKEN and t["actor"] == "keeper3" and t["outcome"] == "lost"
        for t in traces
    )
    # 持锁人释放后清理，避免影响其它用例（同一临时库，函数级隔离，仅为整洁）。
    assert client.post("/api/mutex/release", headers=auth, json={"lock_name": TOKEN}).status_code == 200
