"""hivepress-06 · 失败测乙（桥页/通码假绿）：空桩桥页不得把「未通」映成可回填假绿。

分治点一属于【空桩服务 + 空桩桥页】：
- 服务端 PATCH 通码为断开时，不得把请求里附带的缓存糖度存成空桩当前读数
  （linked=0 与 last_brix=81 并存就是「通码与正式折光错位」的假绿数据源）；
- 桥页必须有权威的未通坏态钩子：红色「未接通/未通」徽章、糖度输入门控禁用、
  断开保存时上送 last_brix=null，而不是默认绿色/默认 81 可回填。

注意：本文件只治「通码假绿」这一处；写口「折光假绿」由 hp_f06_optics_stub.py
与 hp_f06_race_optics.py 联合钉死，两处必须联改，禁止单点救齐三红。
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STUBS_HTML = ROOT / "frontend" / "stubs.html"
GRADE_HTML = ROOT / "frontend" / "grade.html"

CANON = "外置折光仪空桩未通"


def test_f06b_server_patch_disconnected_clears_mirage_brix(client, auth):
    """桥页旧动作 PATCH {linked:false, last_brix:81} 后，通码与读数不得错位。"""
    r = client.patch(
        "/api/stubs/optics",
        headers=auth,
        json={"linked": False, "last_brix": 81.0},
    )
    assert r.status_code == 200, r.text
    state = r.json()
    assert state["linked"] == 0
    assert state["last_brix"] is None, (
        f"断开空桩不得保留可回填幻影糖度，实际 last_brix={state['last_brix']!r}"
    )
    got = client.get("/api/stubs/optics", headers=auth).json()
    assert got["linked"] == 0 and got["last_brix"] is None


def test_f06b_server_patch_connected_keeps_real_reading(client, auth):
    """接通时读数正常保存，避免把真测量一起误杀。"""
    r = client.patch(
        "/api/stubs/optics",
        headers=auth,
        json={"linked": True, "last_brix": 81.5},
    )
    assert r.status_code == 200, r.text
    state = r.json()
    assert state["linked"] == 1 and float(state["last_brix"]) == 81.5


def test_f06b_bridge_page_served_with_bad_state_hooks(client):
    r = client.get("/stubs.html")
    assert r.status_code == 200
    html = r.text
    assert 'id="optics_badge"' in html, "桥页缺少折光仪通码徽章钩子 optics_badge"
    assert "badge bad" in html, "未通必须挂红色坏态样式 badge bad，不得呈现假绿"
    assert CANON in html, "桥页必须点名『外置折光仪空桩未通』"
    assert 'id="last_brix"' in html
    assert "data-optics-brix" in html, "糖度输入缺少通码门控标记 data-optics-brix"


def test_f06b_bridge_page_gates_brix_input_and_nulls_payload_when_off():
    html = STUBS_HTML.read_text(encoding="utf-8")
    # 门控渲染函数存在，并在断开时禁用/清空糖度框。
    assert "function renderOpticsGate" in html
    assert "brixInput.disabled = !linked" in html
    assert 'brixInput.value = ""' in html
    # 保存载荷：断开（或糖度为空）时必须上送 null，禁止把框内缓存值回填。
    assert "last_brix: linked && brixRaw !== \"\" ? Number(brixRaw) : null" in html
    # 通码下拉切换必须即时刷新门控，而不是只在刷新后生效。
    assert 'getElementById("optics_linked").addEventListener("change", renderOpticsGate)' in html


def test_f06b_bridge_page_does_not_default_to_connected_green():
    html = STUBS_HTML.read_text(encoding="utf-8")
    # 折光仪通码下拉的首项不得再是「接通」（旧版 <option value="1">接通</option> 居首）。
    optics_select = html.split('id="optics_linked"', 1)[1].split("</select>", 1)[0]
    first_option = optics_select.split("<option", 1)[1]
    assert 'value="0"' in first_option, "断开选项必须作为默认首项，杜绝开页即假绿"
    # 糖度输入不得预填缓存 81（旧版 <input id="last_brix" value="81"> 是幻影读数来源）。
    brix_tag = html.split('id="last_brix"', 1)[1].split(">", 1)[0]
    assert "value=" not in brix_tag, f"糖度框不得带预填值: {brix_tag}"
    assert "disabled" in brix_tag, "糖度框初始必须为禁用门控态"


def test_f06b_grade_page_surfaces_optics_gate():
    """定级出证页必须显式呈现折光通码闸门，未通时锁采样按钮/糖度框。"""
    html = GRADE_HTML.read_text(encoding="utf-8")
    assert 'id="optics_gate"' in html, "定级页缺少折光通码状态钩子 optics_gate"
    assert "/api/stubs/optics" in html, "定级页必须拉取折光仪通码状态"
    assert CANON in html, "定级页必须点名『外置折光仪空桩未通』"
    assert "sample" in html  # 采样按钮仍在（服务端硬闸 + 前端门控双保险）


def test_f06b_bridge_page_static_assets_ok(client):
    r = client.get("/assets/app.js")
    assert r.status_code == 200
    assert "HP" in r.text and "api" in r.text
