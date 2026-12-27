"""工具目录 / 事件总线 / 心跳 / 应用总线 集成测试。

覆盖：工具白名单与调用审计、仿真预演超时降级、参数写入并回读、
事件总线至少一次投递 + 幂等去重 + 死信 + 离线缓冲 + P95 时延、
心跳连续 3 次缺失判失联、应用总线写超时/读回失败/幂等重放。
"""
from __future__ import annotations

import pytest

from wonsor_mas.bus.app_bus import AppBus, WRITE_TIMEOUT_MS, WriteOutcome
from wonsor_mas.bus.event_bus import EventBus
from wonsor_mas.bus.heartbeat import HeartbeatMonitor, MISS_THRESHOLD, PTP_ALIGNMENT_LIMIT_MS
from wonsor_mas.core.clock import Clock
from wonsor_mas.core.errors import BusUnavailableError, ToolPermissionDenied, WriteTimeoutError

EXPECTED_TOOLS = [
    "archive_search",
    "metallography_entry",
    "parameter_write",
    "report_render",
    "simulation_preview",
    "variable_query",
]

EXPECTED_CALLERS = {
    "simulation_preview": {"SA-04", "SA-05"},
    "variable_query": {"SA-01", "SA-04", "SA-07"},
    "parameter_write": {"SA-04"},
    "report_render": {"SA-06"},
    "metallography_entry": {"SA-05"},
    "archive_search": {"SA-03", "SA-06", "SA-08"},
}

EXPECTED_PERMISSIONS = {
    "simulation_preview": ("read", 300.0),
    "variable_query": ("read", 100.0),
    "parameter_write": ("write", 500.0),
    "report_render": ("read", 5000.0),
    "metallography_entry": ("write", 1000.0),
    "archive_search": ("read", 2000.0),
}


# --------------------------------------------------------------------------- 工具目录
def test_tool_catalog_specs(system):
    tools = system.tools
    assert tools.names() == EXPECTED_TOOLS
    for name in EXPECTED_TOOLS:
        assert tools.has(name) is True
        assert tools.callers_of(name) == frozenset(EXPECTED_CALLERS[name])
        spec = tools.spec(name)
        permission, timeout_ms = EXPECTED_PERMISSIONS[name]
        assert spec.permission == permission
        assert spec.timeout_ms == timeout_ms
        assert spec.version == "1.0"
        assert spec.purpose
    assert tools.has("no_such_tool") is False
    with pytest.raises(KeyError):
        tools.spec("no_such_tool")


def test_simulation_preview_ok_and_timeout_degradation(system):
    params = dict(system.plant.read_params())
    r = system.tools.invoke("simulation_preview", "SA-04", {"params": params, "thickness_mm": 1.5})
    assert r.ok is True
    assert r.error is None
    assert r.contract_version == "tool.invoke/2.0"
    assert r.tool_name == "simulation_preview"
    assert r.tool_version == "1.0"
    assert r.elapsed_ms == 30.0
    assert r.data["predicted_penetration_mm"] == pytest.approx(1.2, abs=1e-6)
    assert r.data["forming"] == {"porosity_risk": 0.0, "undercut_risk": 0.0, "spatter_risk": 0.0}
    assert r.data["J"] == pytest.approx(40.0)
    assert r.data["E"] == pytest.approx(60.0)
    assert r.data["model_version"] == "RS-20261217-01"

    sim = system.tool("simulation_preview")
    sim.force_timeout = True
    r2 = system.tools.invoke("simulation_preview", "SA-05", {"params": params, "thickness_mm": 1.5})
    assert r2.ok is False
    assert r2.error == "timeout"
    assert r2.elapsed_ms == 301.0
    assert r2.data == {"timeout": True, "detail": "仿真预演超时（注入）"}
    sim.force_timeout = False

    # SA-03 不在调用者白名单内：拒绝且不产生调用记录
    before = len(system.tools.invocations_for("simulation_preview"))
    with pytest.raises(ToolPermissionDenied) as ei:
        system.tools.invoke("simulation_preview", "SA-03", {"params": params, "thickness_mm": 1.5})
    assert "SA-03" in str(ei.value) and "simulation_preview" in str(ei.value)
    assert len(system.tools.invocations_for("simulation_preview")) == before


def test_variable_query_values_and_permissions(system):
    r = system.tools.invoke("variable_query", "SA-01", {"variables": ["power_kw", "speed_m_per_min", "serving", "nope"]})
    assert r.ok is True
    assert r.data["values"] == {
        "power_kw": 3.0,
        "speed_m_per_min": 3.0,
        "serving": True,
        "nope": None,
    }
    r2 = system.tools.invoke("variable_query", "SA-07", {"names": ["gas_flow_lpm"]})
    assert r2.ok is True
    assert r2.data["values"] == {"gas_flow_lpm": 18.0}
    with pytest.raises(ToolPermissionDenied):
        system.tools.invoke("variable_query", "SA-02", {"variables": ["power_kw"]})


def test_report_render_and_archive_search_and_metallography(system):
    r = system.tools.invoke(
        "report_render", "SA-06",
        {"template": "8d", "fields": {"title": "未熔透", "D1": "小组成员：张工"}},
    )
    assert r.ok is True
    md = r.data["markdown"]
    assert md.startswith("# 8D 报告（未熔透）")
    assert "## D1\n小组成员：张工" in md
    assert "## D2\n（待补充）" in md
    assert "## D8\n（待补充）" in md

    weekly = system.tools.invoke(
        "report_render", "SA-06",
        {"template": "weekly", "fields": {"title": "熔深在线监测", "焊缝数": 10}},
    )
    assert weekly.ok is True
    assert weekly.data["markdown"].startswith("# 周报：熔深在线监测")
    assert "- **焊缝数**：10" in weekly.data["markdown"]

    meta = system.tools.invoke(
        "metallography_entry", "SA-05",
        {"seam_id": "S-META-1", "data": {"penetration_mm": 1.21, "operator": "张工"}},
    )
    assert meta.ok is True
    assert meta.data["seam_id"] == "S-META-1"
    assert meta.data["record_id"].startswith("REC-")
    assert meta.data["evidence_id"].startswith("EV-")

    found = system.tools.invoke("archive_search", "SA-03", {"filters": {"seam_id": "S-META-1"}})
    assert found.ok is True
    assert found.data["count"] == 1
    row = found.data["results"][0]
    assert row["seam_id"] == "S-META-1"
    assert "verdict" in row and "penetration_mm" in row and "params" in row

    limited = system.tools.invoke("archive_search", "SA-06", {"limit": 5})
    assert limited.ok is True
    assert limited.data["count"] == 1

    # 写工具与检索工具的越权拒绝
    with pytest.raises(ToolPermissionDenied):
        system.tools.invoke("metallography_entry", "SA-04", {"seam_id": "S-META-1", "data": {}})
    with pytest.raises(ToolPermissionDenied):
        system.tools.invoke("archive_search", "SA-01", {"filters": {}})
    with pytest.raises(ToolPermissionDenied):
        system.tools.invoke("report_render", "SA-04", {"template": "8d", "fields": {}})


def test_tools_invoked_during_ng_apply_are_audited(system):
    token = system.grant_token(
        "L2", {"power_kw": 0.1, "speed_m_per_min": 0.1},
        ["process_engineer", "shift_confirm"], ttl_ms=1_000_000_000.0,
    )
    t = system.run_observation(seam_id="S-NG-TOOL", keyhole_mean_mm=0.85, auth_token=token)
    assert t.result["outcome"] == "param.applied"
    assert t.result["sa04_outcome"] == "applied"

    assert len(system.tools.invocations_for("simulation_preview")) == 1
    writes = system.tools.invocations_for("parameter_write")
    assert len(writes) == 1
    assert writes[0]["caller"] == "SA-04"
    assert writes[0]["ok"] is True
    assert writes[0]["args"]["seam_id"] == "S-NG-TOOL"
    assert len(system.tools.invocations_for("report_render")) == 1

    recs = system.audit.query(action="tool.invoke")
    assert len(recs) >= 3
    assert {r.detail["tool_name"] for r in recs} >= {"simulation_preview", "parameter_write", "report_render"}
    assert all(r.contract_version == "tool.invoke/2.0" for r in recs)
    pw_rec = [r for r in recs if r.detail["tool_name"] == "parameter_write"][0]
    assert pw_rec.actor == "SA-04"
    assert pw_rec.detail["ok"] is True
    assert pw_rec.detail["arguments"]["seam_id"] == "S-NG-TOOL"


# --------------------------------------------------------------------------- 事件总线
def _clock_bus(**kwargs) -> tuple[Clock, EventBus]:
    clock = Clock()
    return clock, EventBus(clock, **kwargs)


def test_event_bus_idempotent_delivery_per_subscriber():
    _, bus = _clock_bus()
    got1: list[dict] = []
    bus.subscribe("weld.result", got1.append, subscriber_id="sub-1")
    bus.publish("weld.result", {"event_id": "E-1", "idempotency_key": "K-1", "n": 1})
    assert bus.drain() == 1
    assert len(got1) == 1 and got1[0]["n"] == 1

    # 同一幂等键重投：被去重
    bus.publish("weld.result", {"event_id": "E-1-retry", "idempotency_key": "K-1", "n": 1})
    assert bus.drain() == 0
    assert len(got1) == 1
    assert bus.stats["duplicates_skipped"] == 1

    # 新订阅者加入后，同键事件对新订阅者是首次投递
    got2: list[dict] = []
    bus.subscribe("weld.result", got2.append, subscriber_id="sub-2")
    bus.publish("weld.result", {"event_id": "E-2", "idempotency_key": "K-2", "n": 2})
    assert bus.drain() == 2
    assert len(got2) == 1 and got2[0]["n"] == 2
    assert [e["n"] for e in got1] == [1, 2]
    assert bus.stats["delivered"] == 3
    assert bus.snapshot_stats()["published"] == 3


def test_event_bus_handler_failure_retries_then_dead_letters():
    _, bus = _clock_bus(max_attempts=3)
    calls = {"n": 0}

    def boom(_event):
        calls["n"] += 1
        raise RuntimeError("handler故障")

    bus.subscribe("events", boom, subscriber_id="bad")
    bus.publish("events", {"event_id": "E-BAD"})
    assert bus.drain() == 0
    assert calls["n"] == 3
    assert bus.stats["handler_errors"] == 3
    assert bus.stats["dead_letters"] == 1
    assert bus.pending_count() == 0
    assert len(bus.dead_letters) == 1
    dl = bus.dead_letters[0]
    assert dl["topic"] == "events"
    assert dl["event_id"] == "E-BAD"
    assert "RuntimeError: handler故障" in dl["error"]


def test_event_bus_offline_buffer_and_fifo_recovery():
    _, bus = _clock_bus()
    got: list[dict] = []
    bus.subscribe("events", got.append, subscriber_id="sub-1")
    bus.set_offline(True)
    assert bus.offline is True
    bus.publish("events", {"event_id": "E-1", "idempotency_key": "K-1"})
    bus.publish("events", {"event_id": "E-2", "idempotency_key": "K-2"})
    assert bus.pending_count() == 2
    assert bus.stats["offline_published"] == 2
    assert bus.drain() == 0
    assert got == []
    assert bus.pending_count() == 2
    assert [e["event_id"] for e in bus.pending_events()] == ["E-1", "E-2"]

    bus.set_offline(False)
    assert bus.drain() == 2
    assert [e["event_id"] for e in got] == ["E-1", "E-2"]
    assert bus.pending_count() == 0
    snap = bus.snapshot_stats()
    assert set(snap) >= {
        "published", "delivered", "duplicates_skipped", "handler_errors",
        "offline_published", "dead_letters", "pending", "latency_p95_ms", "latency_max_ms",
    }
    assert snap["published"] == 2 and snap["delivered"] == 2 and snap["pending"] == 0


def test_event_bus_latency_p95_within_slo():
    clock, bus = _clock_bus()

    def slow_handler(_event):
        clock.advance(10.0)

    bus.subscribe("events", slow_handler, subscriber_id="slow")
    for i in range(100):
        bus.publish("events", {"event_id": f"E-{i}", "idempotency_key": f"K-{i}"})
        assert bus.drain() == 1
    assert bus.latency_p95_ms() == pytest.approx(10.0)
    assert bus.latency_max_ms() == pytest.approx(10.0)
    assert bus.latency_p95_ms() <= 200.0
    assert bus.snapshot_stats()["latency_p95_ms"] == pytest.approx(10.0)


# --------------------------------------------------------------------------- 心跳
def test_heartbeat_three_misses_declare_lost_and_beat_recovers():
    clock = Clock()
    hb = HeartbeatMonitor(clock=clock)
    assert MISS_THRESHOLD == 3
    assert PTP_ALIGNMENT_LIMIT_MS == 1.0

    hb.register("SA-01")
    hb.beat("SA-01")
    hb.beat("SA-01")
    assert hb.beat_count("SA-01") == 2
    assert hb.missed_count("SA-01") == 0
    assert hb.is_lost("SA-01") is False

    assert hb.mark_missing("SA-01") is False
    assert hb.mark_missing("SA-01") is False
    assert hb.missed_count("SA-01") == 2
    assert hb.is_lost("SA-01") is False
    assert hb.mark_missing("SA-01") is True
    assert hb.missed_count("SA-01") == 3
    assert hb.is_lost("SA-01") is True
    assert hb.lost_channels() == ["SA-01"]

    # 心跳恢复：计数清零、失联解除
    clock.advance(5.0)
    hb.beat("SA-01")
    assert hb.beat_count("SA-01") == 3
    assert hb.missed_count("SA-01") == 0
    assert hb.is_lost("SA-01") is False
    assert hb.lost_channels() == []


def test_heartbeat_consecutive_jump_and_snapshot():
    clock = Clock()
    hb = HeartbeatMonitor(clock=clock)
    hb.register("SA-02")
    hb.register("SA-03")
    hb.beat("SA-03", at_ms=123.5)
    assert hb.mark_missing("SA-02", consecutive=2) is False
    assert hb.mark_missing("SA-02", consecutive=1) is True
    snap = hb.snapshot()
    assert set(snap) == {"SA-02", "SA-03"}
    assert snap["SA-02"] == {"beats": 0, "missed": 3, "last_beat_ms": -1.0, "lost": True}
    assert snap["SA-03"]["beats"] == 1
    assert snap["SA-03"]["lost"] is False
    assert snap["SA-03"]["last_beat_ms"] == 123.5
    assert hb.lost_channels() == ["SA-02"]


# --------------------------------------------------------------------------- 应用总线
def test_appbus_ok_idempotent_replay_and_stats():
    assert WRITE_TIMEOUT_MS == 500.0
    bus = AppBus(Clock())
    calls: list[int] = []

    def perform():
        calls.append(1)
        return WriteOutcome(
            ok=True, applied={"power_kw": 3.05}, readback={"power_kw": 3.05},
            readback_ok=True, readback_status_code="OK", latency_ms=10.0,
        )

    o1 = bus.execute_write("S-1", "SER:1", perform)
    assert o1.ok is True and o1.readback_ok is True
    assert o1.readback_status_code == "OK"
    assert o1.latency_ms == 10.0
    assert "idempotent_replay" not in o1.detail
    assert len(calls) == 1

    o2 = bus.execute_write("S-1", "SER:1", perform)
    assert o2.to_dict()["applied"] == {"power_kw": 3.05}
    assert o2.detail.get("idempotent_replay") is True
    assert len(calls) == 1

    o3 = bus.execute_write("S-1", "SER:2", perform)
    assert o3.ok is True
    assert len(calls) == 2

    assert len(bus.write_log) == 2
    assert all(row["outcome"] == "OK" for row in bus.write_log)
    assert bus.overlaps_detected() is False
    stats = bus.snapshot_stats()
    assert stats == {"writes": 2, "max_concurrent_writers": 1, "overlaps_detected": False, "timeout_ms": 500.0}


def test_appbus_mismatch_not_cached_and_timeout_and_offline():
    bus = AppBus(Clock())
    mismatch_calls: list[int] = []

    def mismatch():
        mismatch_calls.append(1)
        return WriteOutcome(
            ok=False, applied={"power_kw": 3.05}, readback={"power_kw": 3.0},
            readback_ok=False, readback_status_code="MISMATCH", latency_ms=5.0,
        )

    o1 = bus.execute_write("S-M", "K-M", mismatch)
    o2 = bus.execute_write("S-M", "K-M", mismatch)
    assert o1.ok is False and o2.ok is False
    assert o1.readback_status_code == "MISMATCH"
    assert o2.detail.get("idempotent_replay") is None
    assert len(mismatch_calls) == 2
    assert [row["outcome"] for row in bus.write_log] == ["READBACK_FAIL", "READBACK_FAIL"]

    def slow():
        return WriteOutcome(
            ok=True, applied={}, readback={}, readback_ok=True,
            readback_status_code="OK", latency_ms=600.0,
        )

    with pytest.raises(WriteTimeoutError) as ei:
        bus.execute_write("S-T", "K-T", slow)
    assert "写超时" in str(ei.value)
    assert bus.write_log[-1]["outcome"] == "TIMEOUT"
    assert bus.write_log[-1]["seam_id"] == "S-T"

    def status_timeout():
        return WriteOutcome(
            ok=False, applied={}, readback={}, readback_ok=False,
            readback_status_code="TIMEOUT", latency_ms=10.0,
        )

    with pytest.raises(WriteTimeoutError):
        bus.execute_write("S-T2", "K-T2", status_timeout)
    assert bus.write_log[-1]["outcome"] == "TIMEOUT"

    bus.set_offline(True)
    with pytest.raises(BusUnavailableError):
        bus.execute_write("S-OFF", "K-OFF", slow)
    assert bus.offline is True
    assert bus.overlaps_detected() is False
    assert bus.snapshot_stats()["max_concurrent_writers"] == 1
