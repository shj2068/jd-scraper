"""验收二：编排正确性 —— 五类事件固定 DAG（无回边、≤6 跳）、200 条回放 100% 路由、幂等、挂起告警、优先级。"""
from __future__ import annotations

from collections import Counter

from wonsor_mas.orchestrator.events import Event
from wonsor_mas.orchestrator.router import MAX_HOPS, ROUTES, path_matches, validate_routes
from wonsor_mas.runtime import make_observation

EXPECTED_STAGES = {
    "weld.result": ("SA-01", "SA-02", "SA-03", "SA-04", "SA-07"),
    "judgement.ng": ("SA-03", "SA-06", "SA-05"),
    "drift.alert": ("SA-08", "SA-03", "SA-06"),
    "calibration.done": ("SA-05", "SA-08", "SA-02"),
    "knowledge.query": ("SA-06",),
}


def _replay_specs(n: int = 200) -> list[dict]:
    specs = []
    for i in range(n):
        kw: dict = {"seam_id": f"R-{i:03d}", "weld_seq": i + 1}
        if i % 10 == 9:
            kw["signal_loss_ratio"] = 0.3          # 拒判转人工
        elif i % 4 == 3:
            kw["keyhole_mean_mm"] = 0.85           # NG（未熔透）
        else:
            kw["keyhole_mean_mm"] = 1.2            # OK
        specs.append(kw)
    return specs


def _run_replay(system, token, specs):
    tasks = []
    for kw in specs:
        t = system.run_observation(auth_token=token, **kw)
        assert t is not None
        tasks.append(t)
    return tasks


def _grant_long(system, **kwargs):
    return system.grant_token(
        "L2", {"power_kw": 0.1, "speed_m_per_min": 0.1},
        ["process_engineer", "shift_confirm"], ttl_ms=1_000_000_000.0, **kwargs,
    )


def test_route_table_fixed_dag_and_priority():
    assert set(ROUTES) == set(EXPECTED_STAGES)
    for event_type, stages in EXPECTED_STAGES.items():
        assert ROUTES[event_type].stages == stages
        assert len(stages) <= MAX_HOPS
    assert [ROUTES[e].priority for e in ("weld.result", "judgement.ng", "drift.alert", "calibration.done")] == [0, 1, 2, 3]
    assert ROUTES["knowledge.query"].priority == 2
    report = validate_routes()
    assert set(report) == set(EXPECTED_STAGES)
    for event_type, row in report.items():
        assert row["hops"] <= MAX_HOPS
        assert len(row["stages"]) == len(set(row["stages"]))
        assert tuple(row["stages"]) == EXPECTED_STAGES[event_type]


def test_path_matches_rejects_back_edge_repeat_order_and_missing_dependency():
    weld = ROUTES["weld.result"]
    assert path_matches(weld, ["SA-01", "SA-02", "SA-04", "SA-07"])
    assert path_matches(weld, ["SA-01", "SA-02", "SA-03", "SA-04", "SA-07"])
    assert path_matches(weld, ["SA-01", "SA-02"])          # 降级：跳过 SA-03/04/07
    assert path_matches(weld, ["SA-01"])                   # 降级：仅感知
    assert not path_matches(weld, ["SA-01", "SA-02", "SA-01"])   # 回边（重复节点）
    assert not path_matches(weld, ["SA-02", "SA-01"])            # 乱序
    assert not path_matches(weld, ["SA-01", "SA-04"])            # 缺 SA-02 不得调参
    assert not path_matches(weld, [])
    ng = ROUTES["judgement.ng"]
    assert path_matches(ng, ["SA-03", "SA-06", "SA-05"])
    assert path_matches(ng, ["SA-03", "SA-06"])                  # 降级跳过 SA-05
    assert not path_matches(ng, ["SA-06", "SA-03"])
    assert not path_matches(ng, ["SA-03", "SA-06", "SA-03"])
    assert not path_matches(ng, ["SA-03", "SA-06", "SA-05", "SA-02"])  # 路由外节点


def test_replay_200_events_all_routed_without_back_edge(system):
    token = _grant_long(system)
    specs = _replay_specs(200)
    _run_replay(system, token, specs)

    tasks = system.tasks()
    weld_tasks = system.orchestrator.tasks_of("weld.result")
    ng_tasks = system.orchestrator.tasks_of("judgement.ng")
    assert len(weld_tasks) == 200
    assert len(ng_tasks) == 40           # 40 条 NG 缝各自触发异常闭环
    assert len(tasks) == 240
    assert system.orchestrator.unroutable == []

    for t in tasks:
        route = ROUTES[t.event_type]
        assert path_matches(route, t.path), (t.event_type, t.path)
        assert t.hops == len(t.path) <= MAX_HOPS
        assert len(set(t.path)) == len(t.path)          # 无回边：节点不重复
        assert t.status in ("SUCCEEDED", "DEGRADED"), (t.event_type, t.status, t.result, t.annotations)
        assert t.finished_at_ms is not None

    # weld.result 首跳固定 SA-01；发生写入时路径必经 SA-07 仲裁
    assert all(t.path[0] == "SA-01" for t in weld_tasks)
    applied = [t for t in weld_tasks if t.result.get("outcome") == "param.applied"]
    assert applied, "回放 200 条至少应有一次参数写入成功"
    assert all("SA-07" in t.path for t in applied)

    outcomes = Counter(t.result.get("outcome") for t in weld_tasks)
    assert outcomes["拒判转人工"] == 20
    assert outcomes["不建议调整"] >= 140
    assert outcomes.get("param.applied", 0) + outcomes.get("排队待人工确认", 0) >= 1

    closure_outcomes = Counter(t.result.get("outcome") for t in ng_tasks)
    assert all(o == "8D初稿＋抽检加严任务" for o in closure_outcomes), closure_outcomes

    # 每条焊缝的判定结论都入档；审计链完整
    assert system.archive.count_seams() == 200
    assert system.audit.verify_integrity() is True


def test_replay_is_deterministic_across_fresh_systems(make_system):
    def summarize():
        sys_ = make_system("L2")
        token = _grant_long(sys_)
        _run_replay(sys_, token, _replay_specs(60))
        return [
            (t.event_type, t.status, t.result.get("outcome"), tuple(t.path))
            for t in sys_.tasks()
        ]

    assert summarize() == summarize()


def test_duplicate_idempotency_key_processed_once(system, ok_obs):
    obs1 = make_observation(seam_id="D-1", **ok_obs)
    t1 = system.submit_event("weld.result", {"observation": obs1}, idempotency_key="idem-1")
    assert t1 is not None and t1.status == "SUCCEEDED"
    n_tasks = len(system.tasks())

    obs2 = make_observation(seam_id="D-2", **ok_obs)
    t2 = system.submit_event("weld.result", {"observation": obs2}, idempotency_key="idem-1")
    assert t2 is None
    assert len(system.tasks()) == n_tasks
    assert system.archive.count_seams() == 1
    assert system.world.event_bus.stats["duplicates_skipped"] >= 1

    # 同 event_id 重放同样只处理一次
    t3 = system.submit_event("weld.result", {"observation": obs2}, event_id="EVT-FIXED-1")
    assert t3 is not None
    skips_before = system.world.event_bus.stats["duplicates_skipped"]
    t4 = system.submit_event("weld.result", {"observation": obs2}, event_id="EVT-FIXED-1")
    assert t4 is not None and t4.task_id == t3.task_id      # 返回既有任务，不重复处理
    assert len(system.tasks()) == n_tasks + 1
    assert system.world.event_bus.stats["duplicates_skipped"] == skips_before + 1

    # 编排器自身对重复幂等键也留痕（直接重入 on_event）
    ev = Event(event_type="knowledge.query", payload={"query": "未熔透"}, idempotency_key="k-dup")
    system.orchestrator.on_event(ev)
    n_after = len(system.tasks())
    system.orchestrator.on_event(ev)
    assert len(system.tasks()) == n_after
    assert any(r.action == "orchestrator.event.duplicate" for r in system.audit.records())


def test_unknown_event_type_held_and_alarmed(system):
    n_tasks = len(system.tasks())
    result = system.submit_event("mystery.event", {"x": 1})
    assert result is None
    assert len(system.tasks()) == n_tasks
    assert len(system.orchestrator.unroutable) == 1
    held = system.orchestrator.unroutable[0]
    assert held["event_type"] == "mystery.event"
    assert held["payload"] == {"x": 1}
    recs = [r for r in system.audit.records() if r.action == "orchestrator.unroutable"]
    assert len(recs) == 1
    assert recs[0].detail.get("action") == "hold_and_alarm"


def test_submit_batch_orders_by_priority(system, ok_obs):
    obs = make_observation(seam_id="B-1", **ok_obs)
    alert = {"alert_id": "D-B1", "metric": "reject_rate", "value": 0.12, "threshold": 0.1, "severity": "low"}
    out = system.orchestrator.submit_batch([
        ("knowledge.query", {"query": "未熔透"}),
        ("drift.alert", {"alert": alert}),
        ("weld.result", {"observation": obs}),
    ])
    # 输入顺序：knowledge.query(2) → drift.alert(2) → weld.result(0)；稳定排序后 weld 最前，同优先级保持原相对顺序
    assert [t.event_type for t in out] == ["weld.result", "knowledge.query", "drift.alert"]
    assert [t.event_type for t in system.tasks()] == ["weld.result", "knowledge.query", "drift.alert"]
    assert out[0].priority == 0 and out[1].priority == 2 and out[2].priority == 2
    assert out[0].status == "SUCCEEDED"


def test_single_seam_budget_snapshot_within_limits(system, ok_obs):
    t = system.run_observation(seam_id="BG-1", **ok_obs)
    assert t.status == "SUCCEEDED"
    snap = t.budget_snapshots["单缝判定"]
    assert snap["latency_limit_ms"] == 200.0
    assert snap["calls"] == 0 and snap["calls_limit"] == 0
    assert snap["latency_ms"] <= snap["latency_limit_ms"]
    assert snap["compute_peak_pct"] <= snap["compute_limit_pct"] == 30.0
