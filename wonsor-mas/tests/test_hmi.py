"""验收十二：人机交互实时界面（HMI）——状态快照、人工关口、双签/红线/进化闭环与 HTTP/SSE 服务。"""
from __future__ import annotations

import contextlib
import http.client
import json
import threading
import time

import pytest

from wonsor_mas.hmi import HmiSession, build_state, create_server
from wonsor_mas.runtime import MASSystem


@pytest.fixture
def hmi():
    def _make(*, auto_confirm: bool = False, evolution_enabled: bool = True,
              level: str = "L2", **kwargs) -> HmiSession:
        system = MASSystem(
            level=level, seed_demo=True, auto_confirm=auto_confirm,
            evolution_enabled=evolution_enabled, **kwargs,
        )
        return HmiSession(system, sim_interval_ms=20.0)

    return _make


@contextlib.contextmanager
def _running_server(session: HmiSession):
    server = create_server(session, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
    )
    thread.start()
    try:
        yield server, port
    finally:
        session.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_state_panels_and_json_serializable(hmi):
    s = hmi(auto_confirm=False)
    st = s.state()
    assert st["revision"] == 0
    assert st["level"] == "L2"
    for key in (
        "clock_ms", "level_semantics", "frozen", "freeze_reason", "redlines",
        "agents", "seams", "tasks", "pending_human", "suggestions", "tokens",
        "audit", "messages", "evolution", "plant", "session",
    ):
        assert key in st, key
    assert len(st["agents"]) == 8
    assert st["audit_integrity"] is True
    assert st["process_window_mm"] == [1.0, 1.8]
    assert st["session"]["auto_confirm"] is False
    json.dumps(st, ensure_ascii=False, allow_nan=False)

    res = s.dispatch("observation.submit", {"seam_id": "HMI-OK-1", "keyhole_mean_mm": 1.2})
    assert res["ok"] is True
    assert res["result"]["outcome"] == "不建议调整"
    st = s.state()
    assert st["revision"] >= 1
    assert st["seams"][-1]["seam_id"] == "HMI-OK-1"
    assert st["seams"][-1]["verdict"] == "OK"
    assert st["archive_seams"] == 1
    assert st["audit_records"] > 0
    assert st["audit"][0]["seq"] == st["audit_records"]
    json.dumps(st, ensure_ascii=False, allow_nan=False)


def test_pending_human_task_confirm_flow(hmi):
    s = hmi(auto_confirm=False)
    res = s.dispatch("observation.submit", {"seam_id": "HMI-NG-1", "keyhole_mean_mm": 0.85})
    assert res["ok"] is True
    st = s.state()
    assert len(st["pending_human"]) == 1
    pend = st["pending_human"][0]
    assert pend["seam_id"] == "HMI-NG-1"
    assert pend["attribution_category"] == "parameter"
    assert "8D" in pend["eight_d_markdown"]

    bad = s.dispatch("task.confirm", {"task_id": pend["task_id"], "approver": ""})
    assert bad["ok"] is False
    assert s.state()["pending_human"]

    good = s.dispatch("task.confirm", {
        "task_id": pend["task_id"], "approver": "当班确认", "note": "同意加严抽检",
    })
    assert good["ok"] is True
    assert good["result"]["status"] == "SUCCEEDED"
    assert good["result"]["outcome"] == "8D初稿＋抽检加严任务"
    st = s.state()
    assert st["pending_human"] == []
    assert st["audit_integrity"] is True
    records = s.system.audit.query(action="human.confirm_8d")
    assert records and records[-1].detail["approver"] == "当班确认"
    task = next(t for t in st["tasks"] if t["task_id"] == pend["task_id"])
    assert "SA-05" in task["path"]
    assert task["status"] == "SUCCEEDED"

    again = s.dispatch("task.confirm", {"task_id": pend["task_id"], "approver": "当班确认"})
    assert again["ok"] is False


def test_token_grant_dual_sign_and_param_write_via_observation(hmi):
    s = hmi(auto_confirm=False)
    bad = s.dispatch("token.grant", {"level": "L2", "signers": ["process_engineer"]})
    assert bad["ok"] is False
    assert "双签" in bad["error"]
    assert s.state()["tokens"]["param"] == []

    grant = s.dispatch("token.grant", {
        "level": "L2", "ttl_ms": 600_000,
        "signers": ["process_engineer", "shift_confirm"],
        "note": "HMI 双签预授权",
    })
    assert grant["ok"] is True
    token_id = grant["result"]["token_id"]
    st = s.state()
    active = [t for t in st["tokens"]["param"] if t["active"]]
    assert len(active) == 1
    assert active[0]["token_id"] == token_id

    baseline = dict(st["plant"]["params"])
    res = s.dispatch("observation.submit", {"seam_id": "HMI-NG-AUTH", "keyhole_mean_mm": 0.85})
    assert res["ok"] is True
    assert res["result"]["outcome"] == "param.applied"
    st = s.state()
    params = st["plant"]["params"]
    assert (
        params["power_kw"] != baseline["power_kw"]
        or params["speed_m_per_min"] != baseline["speed_m_per_min"]
    )
    assert st["plant"]["write_log"]
    assert st["audit_integrity"] is True

    revoke = s.dispatch("token.revoke", {"token_id": token_id})
    assert revoke["ok"] is True
    res2 = s.dispatch("observation.submit", {"seam_id": "HMI-NG-QUEUE", "keyhole_mean_mm": 0.85})
    assert res2["ok"] is True
    assert res2["result"]["outcome"] == "排队待人工确认"
    st = s.state()
    assert any(x["seam_id"] == "HMI-NG-QUEUE" for x in st["suggestions"])
    assert st["plant"]["params"] == params


def test_manual_reset_requires_signed_approver(hmi):
    s = hmi(auto_confirm=False, evolution_enabled=False)
    s.system.guardian.freeze("R-2_bias_exceeded", {"bias_mm": 0.12, "seam_id": "HMI-X"})
    st = s.state()
    assert st["frozen"] is True
    assert st["freeze_reason"] == "R-2_bias_exceeded"
    assert st["redlines"]["r2"]["limit_mm"] == 0.1

    bad = s.dispatch("reset.freeze", {"approver": "", "note": "x"})
    assert bad["ok"] is False
    assert s.state()["frozen"] is True

    good = s.dispatch("reset.freeze", {"approver": "值班工艺工程师", "note": "复核通过"})
    assert good["ok"] is True
    st = s.state()
    assert st["frozen"] is False
    assert s.system.audit.query(action="guardian.manual_reset")
    assert s.system.audit.verify_integrity()


def test_knowledge_ask_grounded_and_uncertain(hmi):
    s = hmi(auto_confirm=True, evolution_enabled=False)
    ok = s.dispatch("knowledge.ask", {"query": "未熔透 熔深不足"})
    assert ok["ok"] is True
    assert ok["result"]["certain"] is True
    assert ok["result"]["citations"]
    un = s.dispatch("knowledge.ask", {"query": "外星人焊接"})
    assert un["ok"] is True
    assert un["result"]["certain"] is False
    assert un["result"]["citations"] == []
    st = s.state()
    assert st["answers"][0]["query"] == "外星人焊接"
    assert st["answers"][1]["certain"] is True


def test_drift_and_calibration_actions(hmi):
    s = hmi(auto_confirm=True, evolution_enabled=False)
    d = s.dispatch("drift.alert", {"metrics": {"reject_rate": 0.45}})
    assert d["ok"] is True
    assert d["result"]["alert"]["severity"] == "high"
    assert d["result"]["outcome"] == "退回重标定"
    st = s.state()
    assert st["drift"][0]["alert"]["severity"] == "high"

    g = s.dispatch("calibration.submit", {
        "mae_mm": 0.08, "agreement": 0.94, "sample_count": 320,
        "version": "M-HMI-GOOD",
    })
    assert g["ok"] is True
    assert g["result"]["outcome"] == "进入灰度"
    b = s.dispatch("calibration.submit", {
        "mae_mm": 0.25, "agreement": 0.80, "sample_count": 120,
        "version": "M-HMI-BAD",
    })
    assert b["ok"] is True
    assert b["result"]["outcome"] == "维持现役"
    st = s.state()
    assert [c["outcome"] for c in st["calibration"][:2]] == ["维持现役", "进入灰度"]
    assert st["audit_integrity"] is True


def test_evolution_feedback_promotion_rollback_flow(hmi):
    s = hmi(auto_confirm=True)
    assert s.state()["evolution"]["enabled"] is True
    assert s.state()["evolution"]["auto_promote"] is False

    fb = s.dispatch("evolve.feedback_demo", {"count": 30})
    assert fb["ok"] is True
    st = s.state()
    evo = st["evolution"]
    assert evo["feedback_count"] >= 30
    assert evo["auto_trigger_watermarks"].get("prompt:SA-06:knowledge_qa", 0) >= 30
    cand = next(
        c for c in evo["candidates"]
        if c["slot_id"] == "prompt:SA-06:knowledge_qa" and c["status"] == "shadow_passed"
    )

    q = s.dispatch("evolve.promote", {"candidate_id": cand["candidate_id"]})
    assert q["ok"] is True
    assert q["result"]["decision"] == "manual_queue"
    st = s.state()
    assert any(e["candidate_id"] == cand["candidate_id"] for e in st["evolution"]["manual_queue"])

    bad = s.dispatch("evolve.promote", {
        "candidate_id": cand["candidate_id"], "approvers": ["process"],
    })
    assert bad["ok"] is False
    assert "双签" in bad["error"]

    prom = s.dispatch("evolve.promote", {
        "candidate_id": cand["candidate_id"], "approvers": ["process", "production"],
    })
    assert prom["ok"] is True
    assert prom["result"]["decision"] == "promoted"
    st = s.state()
    slot = next(x for x in st["evolution"]["slots"] if x["slot_id"] == "prompt:SA-06:knowledge_qa")
    assert slot["active_version"].endswith("-r2")
    assert st["audit_integrity"] is True

    bad_rb = s.dispatch("evolve.rollback", {
        "slot_id": "prompt:SA-06:knowledge_qa", "approver": "",
    })
    assert bad_rb["ok"] is False
    rb = s.dispatch("evolve.rollback", {
        "slot_id": "prompt:SA-06:knowledge_qa", "approver": "工艺经理", "reason": "HMI 人工回滚",
    })
    assert rb["ok"] is True
    assert rb["result"]["decision"] == "rolled_back"
    st = s.state()
    slot = next(x for x in st["evolution"]["slots"] if x["slot_id"] == "prompt:SA-06:knowledge_qa")
    assert slot["active_version"].endswith("-r1")
    assert st["audit_integrity"] is True


def test_evolution_auto_trigger_toggle_tick_and_guard(hmi):
    s = hmi(auto_confirm=True)
    off = s.dispatch("evolve.auto_trigger", {"enabled": False})
    assert off["ok"] is True
    assert s.state()["evolution"]["auto_trigger"] is False
    fb = s.dispatch("evolve.feedback_demo", {"count": 30})
    assert fb["ok"] is True
    st = s.state()
    assert st["evolution"]["candidates_total"] == 0

    tick = s.dispatch("evolve.tick", {"slots": ["prompt:SA-06:knowledge_qa"]})
    assert tick["ok"] is True
    st = s.state()
    cand = next(
        c for c in st["evolution"]["candidates"]
        if c["slot_id"] == "prompt:SA-06:knowledge_qa" and c["status"] == "shadow_passed"
    )
    prom = s.dispatch("evolve.promote", {
        "candidate_id": cand["candidate_id"], "approvers": ["process", "production"],
    })
    assert prom["ok"] is True
    slot = next(x for x in s.state()["evolution"]["slots"] if x["slot_id"] == "prompt:SA-06:knowledge_qa")
    assert slot["active_version"].endswith("-r2")

    guard = s.dispatch("evolve.guard", {
        "metrics": {"primary_metric_drop": 0.05}, "reason": "hmi_demo",
    })
    assert guard["ok"] is True
    assert guard["result"]["decision"] == "rolled_back"
    st = s.state()
    slot = next(x for x in st["evolution"]["slots"] if x["slot_id"] == "prompt:SA-06:knowledge_qa")
    assert slot["active_version"].endswith("-r1")
    assert s.system.audit.query(action="evolution.auto_rollback")
    assert st["audit_integrity"] is True


def test_agent_toggle_level_and_auto_confirm_controls(hmi):
    s = hmi(auto_confirm=True, evolution_enabled=False)
    bad = s.dispatch("level.set", {"level": "L9"})
    assert bad["ok"] is False
    ok = s.dispatch("level.set", {"level": "L1"})
    assert ok["ok"] is True
    assert s.state()["level"] == "L1"
    assert s.state()["level_semantics"].startswith("建议")

    res = s.dispatch("agent.set", {"agent_id": "SA-02", "enabled": False})
    assert res["ok"] is True
    st = s.state()
    sa02 = next(a for a in st["agents"] if a["id"] == "SA-02")
    assert sa02["enabled"] is False
    t = s.dispatch("observation.submit", {"seam_id": "HMI-DEGRADED", "keyhole_mean_mm": 1.2})
    assert t["ok"] is True
    st = s.state()
    seam = st["seams"][-1]
    assert seam["degraded"] is True
    assert seam["outcome"] == "threshold_mode"
    res = s.dispatch("agent.set", {"agent_id": "SA-02", "enabled": True})
    assert res["ok"] is True
    assert next(a for a in s.state()["agents"] if a["id"] == "SA-02")["enabled"] is True

    r = s.dispatch("auto_confirm.set", {"enabled": False})
    assert r["ok"] is True
    assert s.state()["session"]["auto_confirm"] is False
    assert s.state()["audit_integrity"] is True


def test_dispatch_errors_and_payload_validation(hmi):
    s = hmi(auto_confirm=True, evolution_enabled=False)
    base_rev = s.state()["revision"]
    for action, payload in [
        ("nope", {}),
        ("observation.submit", {"keyhole_mean_mm": "abc"}),
        ("token.grant", {"level": "L9", "signers": []}),
        ("agent.set", {"agent_id": "SA-99", "enabled": False}),
        ("reset.freeze", {"approver": "   "}),
    ]:
        r = s.dispatch(action, payload)
        assert r["ok"] is False, action
    assert s.state()["revision"] == base_rev
    r = s.dispatch("evolve.tick", {})
    assert r["ok"] is False
    assert "未启用" in r["error"]
    # 重复焊缝编号不得覆盖档案（单一写者只追加）
    first = s.dispatch("observation.submit", {"seam_id": "HMI-DUP", "keyhole_mean_mm": 1.2})
    assert first["ok"] is True
    dup = s.dispatch("observation.submit", {"seam_id": "HMI-DUP", "keyhole_mean_mm": 1.2})
    assert dup["ok"] is False
    assert "已存在" in dup["error"]


def test_simulation_step_and_thread_lifecycle(hmi):
    s = hmi(auto_confirm=True, evolution_enabled=False)
    st0 = s.state()
    assert st0["session"]["sim_running"] is False
    r = s.dispatch("sim.step")
    assert r["ok"] is True
    st1 = s.state()
    assert len(st1["seams"]) == 1
    assert st1["revision"] == st0["revision"] + 1

    start = s.dispatch("sim.start", {"interval_ms": 15})
    assert start["ok"] is True
    deadline = time.time() + 3.0
    while time.time() < deadline:
        st = s.state()
        if len(st["seams"]) >= 3:
            break
        time.sleep(0.02)
    assert len(s.state()["seams"]) >= 3
    stop = s.dispatch("sim.stop")
    assert stop["ok"] is True
    assert s.state()["session"]["sim_running"] is False
    s.close()


def test_http_server_endpoints_and_sse(hmi):
    s = hmi(auto_confirm=True, evolution_enabled=False)
    with _running_server(s) as (_, port):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        conn.request("GET", "/")
        resp = conn.getresponse()
        html = resp.read().decode("utf-8")
        assert resp.status == 200
        assert "WONSOR-MAS" in html and "/static/app.js" in html

        conn.request("GET", "/static/app.js")
        resp = conn.getresponse()
        js = resp.read().decode("utf-8")
        assert resp.status == 200
        assert "EventSource" in js

        conn.request("GET", "/static/styles.css")
        resp = conn.getresponse()
        css = resp.read().decode("utf-8")
        assert resp.status == 200
        assert ".panel" in css

        conn.request("GET", "/api/state")
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200
        assert data["level"] == "L2"
        assert len(data["agents"]) == 8

        body = json.dumps({
            "action": "observation.submit",
            "payload": {"seam_id": "HMI-HTTP-1", "keyhole_mean_mm": 1.2},
        })
        conn.request("POST", "/api/command", body=body,
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        res = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200
        assert res["ok"] is True
        assert res["result"]["outcome"] == "不建议调整"
        assert res["state"]["revision"] > data["revision"]
        assert res["state"]["seams"][-1]["seam_id"] == "HMI-HTTP-1"

        conn.request("POST", "/api/command", body=json.dumps({"action": "bogus"}),
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        err = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 400
        assert err["ok"] is False

        conn.request("GET", "/nope")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 404
        conn.close()

        conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        conn2.request("GET", "/api/stream", headers={"Accept": "text/event-stream"})
        resp = conn2.getresponse()
        assert resp.status == 200
        assert resp.getheader("Content-Type", "").startswith("text/event-stream")
        lines: list[str] = []
        for _ in range(10):
            line = resp.fp.readline().decode("utf-8")
            lines.append(line)
            if line.startswith("data:"):
                payload = json.loads(line[5:].strip())
                assert "level" in payload and "seams" in payload
                break
        assert any(line.startswith("event: state") for line in lines)
        conn2.close()


def test_build_state_pure_helper(hmi):
    s = hmi(auto_confirm=True, evolution_enabled=False)
    st = build_state(s.system, revision=7, session_meta={"sim_running": False})
    assert st["revision"] == 7
    assert st["session"]["sim_running"] is False
    assert st["evolution"]["enabled"] is False
    assert st["evolution"]["candidates"] == []
    json.dumps(st, ensure_ascii=False, allow_nan=False)
