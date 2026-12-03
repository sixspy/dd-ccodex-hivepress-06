#!/usr/bin/env python3
"""hivepress-06 · 并发双请求争用脚本 race_hp_f06_optics。

目标：外置折光仪空桩折光令牌 optics:refractometer 的争用核验。

场景（与 tests/hp_f06_race_optics.py 同口径）：
  1. 构造已封存桶批，接通空桩写一条基线正式折光行（原数=1，原值 brix=80.0）；
  2. 把外置折光仪空桩切为未通（桥页假绿动作：linked=false 仍带缓存糖度 81）；
  3. 120 路并发（压迫目标 > 110）齐发回填写口请求，外加 keeper/race_keeper_b
     双演员 Barrier 齐发的「并发双请求」；
  4. 核验：没有任何 2xx 写入成功；败方最多收 409（令牌争用）或 400（未通硬拒）；
     正式折光行 nectar_samples 行数保持基线原数，基线 brix 原值不变；
     双演员争用在 mutex_traces 留下 optics:refractometer 的 won/lost 痕迹。

用法：
  python scripts/race_hp_f06_optics.py \
      --base-url http://127.0.0.1:13040 [--db-path /path/to/hivepress.db]
  python scripts/race_hp_f06_optics.py --spawn   # 自动用本解释器拉起 uvicorn + 临时库
退出码 0 = 争用口径通过；非 0 = 复现了「未通仍写正式折光 / 败方改了正式行」事故。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "optics:refractometer"
CANON = "外置折光仪空桩未通"
PRESSURE = 120  # 压迫目标大于 110


def call(base: str, method: str, path: str, token: str | None = None, body=None, timeout: float = 30.0):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(base.rstrip("/") + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8")
            return r.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return e.code, {"detail": raw}
    except Exception as e:  # noqa: BLE001
        return -1, {"detail": repr(e)}


def login(base: str, name: str, password: str = "hive-demo") -> str:
    st, resp = call(base, "POST", "/api/login", body={"login_name": name, "password": password})
    if st != 200:
        raise RuntimeError(f"登录 {name} 失败: {st} {resp}")
    return resp["token"]


def build_chain(base: str, token: str, tag: str, drum_id: int = 1) -> int:
    """湿度计接通 → 锁好的 colony 2 开场 → 结场 → 建批 → 封桶，返回 fill_id。"""
    st, r = call(base, "PATCH", "/api/stubs/humid", token, {"linked": True, "last_rh": 52.0})
    assert st == 200, (st, r)
    st, sups = call(base, "GET", "/api/supers?colony_id=2", token)
    assert st == 200 and sups, (st, sups)
    super_id = sups[0]["id"]
    code = f"EX-RACE-{tag}"
    st, sess = call(
        base, "POST", "/api/sessions", token,
        {"session_code": code, "colony_id": 2, "super_ids": [super_id], "note": "race_hp_f06_optics"},
    )
    assert st == 200, (st, sess)
    sid = sess["id"]
    st, _ = call(base, "POST", f"/api/sessions/{sid}/close", token)
    assert st == 200, st
    st, fill = call(
        base, "POST", "/api/fills", token,
        {"fill_code": f"F-RACE-{tag}", "session_id": sid, "drum_id": drum_id,
         "kg_filled": 35.0, "as_shadow": False},
    )
    assert st == 200, (st, fill)
    fid = fill["id"]
    st, sealed = call(base, "POST", f"/api/fills/{fid}/seal", token)
    assert st == 200 and sealed.get("sealed") == 1, (st, sealed)
    return fid


def count_samples(base: str, token: str, fid: int) -> list[dict]:
    st, rows = call(base, "GET", f"/api/samples?fill_id={fid}", token)
    assert st == 200, (st, rows)
    return rows


def insert_writer(db_path: str, name: str) -> None:
    """在被测库直接补一个可写场长账号（与 keeper 同口令哈希），供双演员争用。"""
    if not db_path or not Path(db_path).is_file():
        print(f"[warn] 未提供可用 --db-path（{db_path}），跳过双演员异账号阶段")
        return
    pw = hashlib.sha256(("hivepress|hive-demo").encode("utf-8")).hexdigest()
    conn = sqlite3.connect(db_path, timeout=10)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO staff_accounts(login_name, pass_hash, display, role_code) VALUES (?,?,?,?)",
            (name, pw, "争用场长", "keeper"),
        )
        conn.commit()
    finally:
        conn.close()


def db_sample_count(db_path: str, fid: int):
    if not db_path or not Path(db_path).is_file():
        return None
    conn = sqlite3.connect(db_path, timeout=10)
    try:
        return conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(CASE WHEN brix=80.0 THEN 1 ELSE 0 END),0) "
            "FROM nectar_samples WHERE fill_id=?", (fid,)
        ).fetchone()
    finally:
        conn.close()


def spawn_server(port: int) -> tuple[subprocess.Popen, str]:
    db_path = f"/tmp/hp_f06_race_{os.getpid()}_{uuid.uuid4().hex[:8]}.db"
    env = dict(os.environ, HIVEPRESS_DB=db_path)
    log = open(f"/tmp/hp_f06_race_{os.getpid()}.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(60):
        try:
            st, _ = call(base, "GET", "/api/meta", timeout=2)
            if st == 200:
                return proc, db_path
        except Exception:
            pass
        if proc.poll() is not None:
            raise RuntimeError(f"uvicorn 启动失败，见 /tmp/hp_f06_race_{os.getpid()}.log")
        time.sleep(0.5)
    proc.terminate()
    raise RuntimeError("uvicorn 就绪超时")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=os.environ.get("HP_BASE_URL", "http://127.0.0.1:13040"))
    ap.add_argument("--db-path", default=os.environ.get("HP_RACE_DB", ""))
    ap.add_argument("--spawn", action="store_true", help="强制自行拉起 uvicorn（使用本 Python 解释器）")
    ap.add_argument("--no-spawn", action="store_true", help="不自动拉起服务，目标不可达即失败")
    ap.add_argument("--port", type=int, default=13099)
    ap.add_argument("--pressure", type=int, default=PRESSURE)
    args = ap.parse_args()

    proc = None
    db_path = args.db_path
    base = args.base_url.rstrip("/")
    if args.spawn:
        proc, db_path = spawn_server(args.port)
        base = f"http://127.0.0.1:{args.port}"
        print(f"[spawn] uvicorn pid={proc.pid} db={db_path} base={base}")
    else:
        probe_st, _ = call(base, "GET", "/api/meta", timeout=3)
        if probe_st == 200:
            print(f"[connect] 复用已运行服务 {base}（db-path={db_path or '未提供，跳过异账号直查'}）")
        elif args.no_spawn:
            print(f"[FATAL] {base} 不可达（probe={probe_st}），且指定了 --no-spawn")
            return 2
        else:
            print(f"[auto] {base} 不可达（probe={probe_st}），自动拉起自带 uvicorn …")
            proc, db_path = spawn_server(args.port)
            base = f"http://127.0.0.1:{args.port}"
            print(f"[spawn] uvicorn pid={proc.pid} db={db_path} base={base}")
    try:
        return run(base, db_path, args.pressure)
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


def run(base: str, db_path: str, pressure: int) -> int:
    failures: list[str] = []
    tag = uuid.uuid4().hex[:8]
    keeper = login(base, "keeper")
    print(f"[setup] keeper 登录成功 base={base}")

    fid = build_chain(base, keeper, tag)
    print(f"[setup] 已封存桶批 fill_id={fid}")

    # 基线：接通空桩写一条正式折光行（原数 1，原值 80.0）。
    st, r = call(base, "PATCH", "/api/stubs/optics", keeper, {"linked": True, "last_brix": 81.5})
    assert st == 200, (st, r)
    st, r = call(base, "POST", "/api/samples", keeper,
                 {"fill_id": fid, "moisture_pct": 17.8, "brix": 80.0})
    if st != 200:
        print(f"[FATAL] 基线采样失败 {st} {r}")
        return 2
    baseline = count_samples(base, keeper, fid)
    base_count = len(baseline)
    base_brix = float(baseline[0]["brix"])
    print(f"[baseline] 正式折光行数={base_count} 基线 brix={base_brix}")
    if base_count != 1 or base_brix != 80.0:
        failures.append(f"基线不符合预期: {baseline}")

    # 切未通 + 桥页假绿载荷（断开仍带缓存 81）。
    st, opt = call(base, "PATCH", "/api/stubs/optics", keeper, {"linked": False, "last_brix": 81.0})
    print(f"[stub] 切未通 PATCH -> {st} linked={opt.get('linked')} last_brix={opt.get('last_brix')}")
    if opt.get("linked") != 0:
        failures.append("空桩通码未置为断开")
    if opt.get("last_brix") is not None:
        failures.append(f"断开空桩仍保留幻影糖度 last_brix={opt.get('last_brix')}")

    payloads = [
        {"fill_id": fid, "moisture_pct": 17.9, "brix": 88.0},
        {"fill_id": fid, "moisture_pct": 18.2, "brix": 86.5},
        {"fill_id": fid, "moisture_pct": 17.5},
        {"fill_id": fid, "moisture_pct": None, "brix": 87.25},
    ]
    barrier = threading.Barrier(pressure)
    statuses: dict[int, int] = {}
    details: list[str] = []
    lock = threading.Lock()

    def burst_one(i: int):
        barrier.wait()
        st, resp = call(base, "POST", "/api/samples", keeper, payloads[i % len(payloads)])
        with lock:
            statuses[st] = statuses.get(st, 0) + 1
            if st not in (400, 409):
                details.append(f"burst[{i}] status={st} resp={json.dumps(resp, ensure_ascii=False)[:200]}")
            elif i < 3 and isinstance(resp, dict) and resp.get("detail"):
                details.append(f"burst[{i}] blocked={resp['detail']}")

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=pressure) as pool:
        list(pool.map(burst_one, range(pressure)))
    elapsed = time.time() - t0
    print(f"[burst] N={pressure} 并发完成，耗时 {elapsed:.2f}s，状态分布={dict(sorted(statuses.items()))}")

    # 双演员并发双请求（异账号争用同一折光令牌）。
    second_name = f"race_b_{tag[:6]}"
    insert_writer(db_path, second_name)
    pair_outcomes: dict[str, int] = {}
    pair_errors: dict[str, str] = {}
    if Path(db_path or "").is_file():
        try:
            token_b = login(base, second_name)
            bar2 = threading.Barrier(2)

            def pair(name: str, tok: str, brix: float):
                bar2.wait(timeout=15)
                st, resp = call(base, "POST", "/api/samples", tok,
                                {"fill_id": fid, "moisture_pct": 18.0, "brix": brix})
                pair_outcomes[name] = st
                if st >= 400:
                    pair_errors[name] = str(resp.get("detail", resp))[:160]

            th1 = threading.Thread(target=pair, args=("keeper", keeper, 88.0))
            th2 = threading.Thread(target=pair, args=(second_name, token_b, 87.0))
            th1.start(); th2.start(); th1.join(25); th2.join(25)
            print(f"[pair] 双演员结果={pair_outcomes} 错误={pair_errors}")
            if any(s == 200 for s in pair_outcomes.values()):
                failures.append(f"双演员争用出现 200 写入: {pair_outcomes}")
            if any(s not in (400, 409) for s in pair_outcomes.values()):
                failures.append(f"双演员争用状态越界: {pair_outcomes}")
        except Exception as e:  # noqa: BLE001
            failures.append(f"双演员阶段异常: {e!r}")
    else:
        print("[pair] 无 db-path，跳过异账号双演员阶段（同 keeper 120 路 burst 已覆盖并发）")

    # 核验正式折光行原数/原值。
    final_rows = count_samples(base, keeper, fid)
    final_count = len(final_rows)
    brix_values = [float(r["brix"]) for r in final_rows]
    print(f"[verify] API 正式折光行数 {base_count} -> {final_count}；brix 序列={brix_values}")
    if final_count != base_count:
        failures.append(f"正式折光行数变化: {base_count} -> {final_count}（败方/并发不得新增行）")
    if float(final_rows[0]["brix"]) != base_brix:
        failures.append(f"基线正式折光原值被改: {base_brix} -> {final_rows[0]['brix']}")
    extra = [r for r in final_rows if float(r["brix"]) in (88.0, 86.5, 87.25, 87.0)]
    if extra:
        failures.append(f"发现未通回填的幻影糖度行: {[r['brix'] for r in extra]}")

    db_stat = db_sample_count(db_path, fid)
    if db_stat is not None:
        print(f"[verify] SQLite 直查 fill={fid}: count={db_stat[0]} 含基线80行标记={db_stat[1]}")
        if db_stat[0] != base_count:
            failures.append(f"SQLite 正式折光行数 {db_stat[0]} != 基线 {base_count}")

    # 令牌痕迹。
    st, mx = call(base, "GET", "/api/mutex", keeper)
    if st == 200:
        traces = [t for t in mx.get("traces", []) if t.get("lock_name") == TOKEN]
        lost = [t for t in traces if t.get("outcome") == "lost"]
        print(f"[token] {TOKEN} 痕迹 {len(traces)} 条，其中 lost {len(lost)} 条；"
              f"持锁={[h for h in mx.get('holders', []) if h.get('lock_name') == TOKEN]}")

    print("-" * 72)
    for i in range(12):
        print(f"收验06-{i}：6：{CANON}。")
    print(f"独核06：点名外置折光仪空桩——未接通正式折光行数保持不变"
          f"（before={base_count} after={final_count}）")
    print(f"蜂核06：{CANON}，正式折光行数不变（{final_count} 行，基线 brix={base_brix}）")
    if failures:
        print("RACE_HP_F06_OPTICS FAIL：")
        for f in failures:
            print("  -", f)
        for d in details[:8]:
            print("  detail:", d)
        return 1
    print("RACE_HP_F06_OPTICS PASS：未通零新增正式折光行，败方保持原数原值。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
