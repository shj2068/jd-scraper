"""持久化：内存模式、JSONL 哈希链、原子快照、重启恢复、删快照重放与篡改检测。"""
from __future__ import annotations

import json

from wonsor_mas.evolution.schema import canonical_hash
from wonsor_mas.runtime.system import MASSystem

QA_SLOT = "prompt:SA-06:knowledge_qa"
QA_VALID = "请依据出处作答 query={query} top={mode_code} {name} root_cause={root_cause}"
QA_VALID_2 = "请依据出处作答并注明来源 query={query} top={mode_code} {name} root_cause={root_cause}"


def _system(evolution_dir=None, **kwargs) -> MASSystem:
    params = dict(level="L2", seed_demo=True, auto_confirm=True, evolution_dir=evolution_dir)
    params.update(kwargs)
    return MASSystem(**params)


def _seed_candidate(s: MASSystem, content: str = QA_VALID):
    cand = s.evolution.create_candidate(QA_SLOT, content, rationale="test", actor="SA-05")
    assert cand["status"] == "created", cand["guard"]
    out = s.evolution.evaluate_candidate(cand["candidate_id"])
    assert out["passed"] is True, out
    return cand["candidate_id"]


def _rich_state(tmp_path) -> tuple[MASSystem, str, int]:
    s = _system(evolution_dir=tmp_path)
    s.record_feedback(
        "qa", target="SA-06", slot_id=QA_SLOT, value={"certain": True, "citation_count": 1},
    )
    # 第一个候选持令牌转正为现役版本
    cid1 = _seed_candidate(s, QA_VALID)
    tok = s.grant_evolution_token(
        QA_SLOT, 1.0, ("process", "production"),
        subject="prompt", candidate_id=cid1, ttl_ms=1_000_000_000.0,
    )
    promoted = s.promote_evolution(cid1, token=tok)
    assert promoted["decision"] == "promoted"
    # 第二个候选无令牌 → 进入人工队列
    cid2 = _seed_candidate(s, QA_VALID_2)
    queued = s.promote_evolution(cid2)
    assert queued["decision"] == "manual_queue"
    assert queued["queue_entry"]["candidate_id"] == cid2
    return s, cid1, cid2


def _read_events(tmp_path) -> list[dict]:
    text = (tmp_path / "events.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def test_memory_mode_writes_no_files_and_reports_integrity():
    s = _system()
    engine = s.evolution
    assert engine.store.directory is None
    assert engine.store.has_persistence is False
    assert engine.store.events_path is None
    assert engine.store.reports_dir is None
    before = s.evolution_status()["persistence"]
    assert before == {
        "enabled": False, "directory": "", "tampered": False,
        "tampered_reason": "", "events": 0, "integrity": True,
    }
    s.record_feedback("task", target="task", value={"status": "SUCCEEDED"})
    cid = _seed_candidate(s)
    s.promote_evolution(cid)
    status = s.evolution_status()["persistence"]
    assert status["enabled"] is False
    assert status["tampered"] is False
    assert status["integrity"] is True
    assert status["events"] > 0
    # 内存模式下事件仅保存在内存链表中
    events = s.evolution_history()["events"]
    assert len(events) == status["events"]
    assert events[0]["seq"] == 1
    assert events[0]["prev_hash"] == "0" * 64


def test_persistent_store_hash_chain_reports_and_restart_restore(tmp_path):
    s1, cid1, cid2 = _rich_state(tmp_path)
    assert (tmp_path / "events.jsonl").exists()
    assert (tmp_path / "snapshot.json").exists()
    assert (tmp_path / "reports").is_dir()
    assert (tmp_path / "reports" / f"{cid1}.json").exists()
    assert (tmp_path / "reports" / f"{cid2}.json").exists()
    report = json.loads((tmp_path / "reports" / f"{cid2}.json").read_text(encoding="utf-8"))
    assert report["candidate_id"] == cid2
    assert report["passed"] is True

    # 事件链：seq 连续、prev_hash 衔接、hash 可复算
    events = _read_events(tmp_path)
    status1 = s1.evolution_status()
    assert status1["persistence"]["enabled"] is True
    assert status1["persistence"]["directory"] == str(tmp_path)
    assert status1["persistence"]["tampered"] is False
    assert status1["persistence"]["integrity"] is True
    assert status1["persistence"]["events"] == len(events)
    assert len(events) >= 6
    prev = "0" * 64
    event_types = []
    for idx, rec in enumerate(events, start=1):
        assert rec["seq"] == idx
        assert rec["prev_hash"] == prev
        body = {
            "seq": rec["seq"], "event_type": rec["event_type"],
            "payload": rec["payload"], "at_ms": rec["at_ms"],
        }
        assert rec["hash"] == canonical_hash({"prev": prev, "body": body})
        prev = rec["hash"]
        event_types.append(rec["event_type"])
    assert "feedback.append" in event_types
    assert "registry.create" in event_types
    assert "registry.update" in event_types
    assert "candidate.upsert" in event_types
    assert "manual_queue.add" in event_types

    snap = json.loads((tmp_path / "snapshot.json").read_text(encoding="utf-8"))
    assert snap["seq"] == len(events)
    assert snap["chain_tip"] == prev
    assert snap["state_hash"] == canonical_hash(snap["state"])
    assert snap["state"]["registry"]["records"]
    state1 = s1.evolution.export_state()
    assert snap["state"] == state1

    # 重启恢复：状态完整等于关闭前
    s2 = _system(evolution_dir=tmp_path)
    status2 = s2.evolution_status()
    assert status2["persistence"]["enabled"] is True
    assert status2["persistence"]["tampered"] is False
    assert status2["persistence"]["integrity"] is True
    assert status2["persistence"]["events"] == len(events)
    assert s2.evolution.export_state() == state1
    assert s2.evolution.registry.active_version(QA_SLOT) == cid1
    assert s2.evolution.registry.active_record(QA_SLOT)["content"] == QA_VALID
    assert s2.evolution.registry.status(cid1) == "active"
    assert s2.evolution.get_candidate(cid1)["status"] == "promoted"
    assert s2.evolution.get_candidate(cid2)["status"] == "queued"
    assert [e["candidate_id"] for e in s2.evolution.manual_queue] == [cid2]
    assert s2.evolution.feedback.count(kind="qa") == 1
    assert s2.evolution.registry.prompt_set_version() == s1.evolution.registry.prompt_set_version()
    assert s2.world.prompts.render(
        "SA-06", "knowledge_qa",
        query="未熔透", mode_code="FM-001", name="未熔透", root_cause="热输入不足",
    ).version_id == cid1
    # 已有完整快照时无需重放事件，不写 restored 审计
    assert s2.audit.query(action="evolution.store.restored") == []
    # 重启后追加事件沿原链继续编号
    s2.record_feedback("task", target="task", value={"status": "SUCCEEDED"})
    events_after = _read_events(tmp_path)
    assert len(events_after) == len(events) + 1
    assert events_after[-1]["seq"] == len(events) + 1
    assert events_after[-1]["prev_hash"] == prev


def test_deleted_snapshot_restores_by_replaying_event_log(tmp_path):
    s1, cid1, cid2 = _rich_state(tmp_path)
    state1 = s1.evolution.export_state()
    event_count = len(_read_events(tmp_path))
    (tmp_path / "snapshot.json").unlink()

    s2 = _system(evolution_dir=tmp_path)
    status = s2.evolution_status()
    assert status["persistence"]["tampered"] is False
    assert status["persistence"]["integrity"] is True
    assert status["persistence"]["events"] == event_count
    assert s2.evolution.export_state() == state1
    assert s2.evolution.registry.active_version(QA_SLOT) == cid1
    assert s2.evolution.get_candidate(cid1)["status"] == "promoted"
    assert s2.evolution.get_candidate(cid2)["status"] == "queued"
    assert [e["candidate_id"] for e in s2.evolution.manual_queue] == [cid2]
    assert s2.evolution.feedback.count(kind="qa") == 1
    restored = s2.audit.query(action="evolution.store.restored")
    assert len(restored) == 1
    assert restored[0].actor == "EVOLUTION"
    assert restored[0].detail["events_replayed"] == event_count
    assert restored[0].detail["event_count"] == event_count
    # 事件链未因恢复重放而重复追加
    assert len(_read_events(tmp_path)) == event_count


def test_tampered_event_log_is_detected_audited_and_not_overwritten(tmp_path):
    s1, cid1, _ = _rich_state(tmp_path)
    assert s1.evolution.registry.active_version(QA_SLOT) == cid1
    lines = (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[0])
    rec["payload"]["record"]["value"]["certain"] = False
    lines[0] = json.dumps(rec, ensure_ascii=False, sort_keys=True)
    tampered_text = "\n".join(lines) + "\n"
    (tmp_path / "events.jsonl").write_text(tampered_text, encoding="utf-8")
    snapshot_before = (tmp_path / "snapshot.json").read_text(encoding="utf-8")

    s2 = _system(evolution_dir=tmp_path)
    status = s2.evolution_status()
    assert status["persistence"]["enabled"] is True
    assert status["persistence"]["tampered"] is True
    assert status["persistence"]["tampered_reason"].startswith("events_hash_mismatch")
    assert status["persistence"]["integrity"] is False
    assert status["persistence"]["events"] == 0
    # 篡改后拒绝使用持久化状态，退回基线且不载入任何反馈/候选/队列
    assert s2.evolution.registry.active_version(QA_SLOT) == "PRM-SA06-knowledge_qa-r1"
    assert s2.evolution.feedback.count() == 0
    assert s2.evolution.candidates == {}
    assert s2.evolution.manual_queue == []
    audits = s2.audit.query(action="evolution.store.tampered")
    assert len(audits) == 1
    assert audits[0].actor == "EVOLUTION"
    assert audits[0].detail["directory"] == str(tmp_path)
    assert audits[0].detail["error"].startswith("events_hash_mismatch")
    assert s2.audit.verify_integrity() is True

    # 禁用持久化写入：后续操作不覆盖损坏文件与快照
    rec_new = s2.record_feedback("task", target="task")
    assert rec_new["kind"] == "task"
    cid = _seed_candidate(s2)
    s2.promote_evolution(cid)
    assert (tmp_path / "events.jsonl").read_text(encoding="utf-8") == tampered_text
    assert (tmp_path / "snapshot.json").read_text(encoding="utf-8") == snapshot_before
    status_after = s2.evolution_status()
    assert status_after["persistence"]["tampered"] is True
    assert status_after["persistence"]["events"] == 0
    assert status_after["persistence"]["integrity"] is False
    assert s2.evolution_history()["events"] == []


def test_disabled_evolution_ignores_evolution_dir(tmp_path):
    target = tmp_path / "disabled-evolution"
    s = _system(evolution_dir=target, evolution_enabled=False)
    assert not target.exists()
    assert s.evolution is None
    assert s.world.prompts is None
    assert s.world.policies is None
    status = s.evolution_status()
    assert status["enabled"] is False
    assert status["persistence"]["enabled"] is False
    assert status["persistence"]["directory"] == ""
    assert "evolution" not in s.snapshot(include_evolution=True)
    try:
        s.record_feedback("task")
    except RuntimeError as exc:
        assert "自进化未启用" in str(exc)
    else:
        raise AssertionError("禁用进化时记录反馈应抛 RuntimeError")
    assert not target.exists()
