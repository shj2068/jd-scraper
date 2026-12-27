"""SA-04 调参（缝间节拍 0.5–5s，L1 仅建议 / L2 限幅内自动写 / L3 窗口迁移）。

状态机：IDLE → ANALYZE → PROPOSE → GATE → APPLY → VERIFY → COMMIT / ABORT → FREEZE
- 写入试验库（参数—结果样本对，四元标签必填，缺失挂起）；
- 响应面（物理先验 GP）生成候选 ≤5 组，逐组过 G1–G7（SA-07 执行），任一拒绝整体拒绝；
- G2 超限按限幅截断后重新评估；G6 缺失/无效转人工队列不执行；
- 写入走 parameter_write 工具（经应用总线串行写 + 回读），不一致回滚重试 ≤2；
- 下一条缝验证 COMMIT/ABORT，连续 2 次不收敛冻结；
- 累计相对基线偏移 ±8% 触发红线三冻结，需人工复位。
"""
from __future__ import annotations

from typing import Any

from ..contracts import CURRENT_VERSIONS, make_message
from ..core.errors import (
    BudgetExceeded,
    DuplicateRecordError,
    LabelMissingError,
    NoProcessCardError,
)
from ..core.ids import new_evidence_id
from ..governance.gates import HARD_LIMITS, GateContext
from ..governance.redlines import PCT_DIMS, cumulative_offsets
from ..governance.auth import validate_token
from ..models.surrogate import ResponseSurface
from .base import AgentResult, SubAgent

VERIFY_TOLERANCE_MM = 0.2
MAX_CANDIDATES = 5
CANDIDATE_OFFSETS: list[dict[str, float]] = [
    {"power_kw": 0.01},
    {"power_kw": -0.01},
    {"power_kw": 0.02},
    {"power_kw": -0.02},
    {"speed_m_per_min": -0.01},
    {"speed_m_per_min": 0.01},
    {"speed_m_per_min": -0.02},
    {"speed_m_per_min": 0.02},
    {"power_kw": 0.01, "speed_m_per_min": -0.01},
    {"power_kw": -0.01, "speed_m_per_min": 0.01},
]


class SA04Tuning(SubAgent):
    agent_id = "SA-04"
    name = "调参"
    question = "怎么调"
    nominal_latency_ms = 400.0
    gpu_pct = 0.0
    uses_llm = False

    def __init__(self, world):
        super().__init__(world)
        self._change_seq = 0
        self.change_history: list[dict[str, Any]] = []
        self.last_change_seam_index: int | None = None
        self.pending_verify: dict[str, Any] | None = None
        self.non_convergence_streak = 0
        self.current_param_seq = 0
        self.seam_index_counter = 0
        self.decisions: list[dict[str, Any]] = []

    def _candidate_pool_size(self) -> int:
        return int(self.policy_value(
            "policy:SA-04:candidate_pool_size",
            MAX_CANDIDATES,
            min_value=1,
            max_value=MAX_CANDIDATES,
            integer=True,
        ))

    def _select_candidates(self, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return list(candidates)[: self._candidate_pool_size()]

    # ------------------------------------------------------------------ 主流程
    def handle(self, task_input: dict[str, Any], ctx: dict[str, Any]) -> AgentResult:
        if not (
            self.world.has("SA-04", "suggest")
            or self.world.has("SA-04", "write_within_limits")
        ):
            return AgentResult(status="denied", annotation="权限拒绝：SA-04 在当前等级不可用")

        seam_id = task_input["seam_id"]
        weld = task_input.get("weld_result") or {}
        context = dict(task_input.get("context") or {})
        attribution = task_input.get("attribution")
        trace_key = ctx.get("trace_key", "")
        task_id = ctx.get("task_id")
        budget = ctx.get("budget")
        level = ctx.get("level") or self.world.level
        seam_index = int(task_input.get("seam_index", self.seam_index_counter))
        self.seam_index_counter = max(self.seam_index_counter, seam_index)

        material = context.get("material")
        thickness = float(context.get("thickness_mm") or 0.0)
        joint = context.get("joint_type")
        params_current = {
            k: float(v)
            for k, v in (task_input.get("params") or context.get("params") or {}).items()
        }
        four_tags = {
            "material": material,
            "thickness_mm": thickness,
            "joint_type": joint,
            "equipment_state": context.get("equipment_state", "normal"),
        }
        verdict = weld.get("verdict")
        transitions = ["IDLE"]
        notes: list[str] = []

        # 1) 试验库入库：当前缝（参数 → 结果）样本对
        try:
            self.world.experiments.submit(
                writer="SA-04", seam_id=seam_id, param_seq=self.current_param_seq,
                params=params_current,
                result={
                    "penetration_mm": weld.get("penetration_mm"),
                    "verdict": verdict,
                    "confidence": weld.get("confidence"),
                },
                four_tags=four_tags, evidence_id=new_evidence_id(),
                executed_at_ms=self.clock.now_ms(), trace_key=trace_key,
                source="production",
            )
        except LabelMissingError as exc:
            notes.append(f"样本挂起：{exc}")
        except DuplicateRecordError as exc:
            notes.append(f"样本已存在：{exc}")

        # 2) 早退：合格 / 拒判 / 其它
        if verdict == "OK":
            transitions.append("ANALYZE")
            return self._result("no_action", "in_window_ok", transitions, notes)
        if verdict == "REJECT":
            transitions.append("ANALYZE")
            return self._result("no_action", "verdict_rejected_no_tuning", transitions, notes)
        if verdict not in ("NG", "SUSPECT"):
            transitions.append("ANALYZE")
            return self._result("no_action", f"verdict_{verdict}_no_action", transitions, notes)

        # 3) 冲突仲裁：非参数原因 / 检测不可信 禁止调参
        if attribution is not None:
            if attribution.get("detection_untrusted") or attribution.get("category") == "detection":
                transitions.append("ANALYZE")
                return self._result(
                    "no_action", "detection_untrusted_no_tuning", transitions, notes,
                    extra={"arbitration": "SA-03 判检测不可信，SA-04 不调参"},
                )
            if not attribution.get("is_parameter"):
                transitions.append("ANALYZE")
                return self._result(
                    "no_action", f"non_parameter_cause:{attribution.get('category')}", transitions, notes,
                    extra={"arbitration": "非参数原因未排除前禁止调参"},
                )

        # 4) 冻结检查（G7 看门狗 / R-2 / R-3）
        if self.world.guardian.is_frozen():
            transitions.append("ANALYZE")
            transitions.append("FREEZE")
            return self._result(
                "no_action", f"guardian_frozen:{self.world.guardian.freeze_reason}",
                transitions, notes,
            )

        # 5) 工艺卡、基线、覆盖凸包、响应面
        try:
            card = self.world.cards.get_active(material, thickness, joint)
        except NoProcessCardError as exc:
            return AgentResult(status="error", annotation=f"无生效工艺卡：{exc}")
        baseline = {k: float(v) for k, v in card["baseline_params"].items()}
        card_windows = {k: tuple(v) for k, v in (card.get("param_windows") or {}).items()}
        param_windows = {**HARD_LIMITS, **card_windows}
        coverage = self.world.experiments.coverage(four_tags)
        window = [float(x) for x in card["penetration_window_mm"]]
        lo, hi = window[0], window[1]
        center = (lo + hi) / 2.0

        surface: ResponseSurface | None = None
        if not self.world.surfaces.invalid:
            surface = ResponseSurface(four_tags, self.world.experiments.samples_for(four_tags), min_samples=3)
            surface.fit()
            if not surface.available:
                surface = None
        rule_degraded = surface is None

        # 6) 候选生成（受策略槽位 candidate_pool_size 限制，且永久 ≤5 组）
        pool_size = self._candidate_pool_size()
        candidates = self._select_candidates(
            self._generate_candidates(params_current, surface, center, lo, hi, weld)
        )
        self.note_task_evidence(ctx, "sa04", {
            "candidate_count": len(candidates),
            "candidate_pool_size": pool_size,
            "gate_invoked": False,
            "gate_results": [],
            "gate_rejections": [],
        })
        transitions.append("ANALYZE")
        if not candidates:
            return self._result("no_action", "no_candidate", transitions, notes)

        # 7) 逐组过 G1–G7（SA-07 执行）
        transitions.append("PROPOSE")
        transitions.append("GATE")
        token_cache = self._pick_tokens(task_input, seam_id, level, params_current)
        chosen: dict[str, Any] | None = None
        queue_option: dict[str, Any] | None = None
        reject_reasons: list[str] = []
        gate_results: list[dict[str, Any]] = []
        gate_invoked = False

        def _note_gate() -> None:
            self.note_task_evidence(ctx, "sa04", {
                "gate_invoked": gate_invoked,
                "gate_results": list(gate_results),
                "gate_rejections": list(reject_reasons),
            })

        for cand in candidates:
            effective = dict(cand["params"])
            gctx = self._build_gate_ctx(
                seam_id=seam_id, trace_key=trace_key, level=level, material=material,
                thickness=thickness, joint=joint, context=context, baseline=baseline,
                current=params_current, candidate=effective, card=card,
                param_windows=param_windows, coverage=coverage, seam_index=seam_index,
                budget=budget, task_input=task_input, token_cache=token_cache,
            )
            gate_invoked = True
            decision = self.world.guardian.evaluate_and_authorize(gctx)
            self.decisions.append({"seam_id": seam_id, "decision": decision.to_dict()})
            gate_results.append({"decision": decision.decision, "reason": decision.reason})
            entry = {"cand": cand, "params": effective, "decision": decision, "gctx": gctx}
            if decision.freeze_requested:
                _note_gate()
                return self._result(
                    "no_action", decision.reason, transitions + ["FREEZE"], notes,
                    extra={"gate_invoked": gate_invoked, "gate_decision": decision.to_dict()},
                )
            if decision.decision == "APPLY":
                chosen = entry
                _note_gate()
                break
            if decision.decision == "QUEUE":
                if queue_option is None:
                    queue_option = entry
                reject_reasons.append(decision.reason)
                _note_gate()
                continue
            reject_reasons.append(decision.reason)
            _note_gate()

        common_extra = {"gate_invoked": gate_invoked}

        # 8) 无候选通过
        if chosen is None:
            if queue_option is not None:
                transitions.append("QUEUE")
                msg, payload = self._suggest_message(
                    queue_option, params_current, seam_id, trace_key, task_id, level,
                    basis="response_surface+gate_queue", reason=queue_option["decision"].reason,
                )
                out = self._result(
                    "queued", queue_option["decision"].reason, transitions, notes,
                    extra={**common_extra, "suggest": payload,
                           "gate_decision": queue_option["decision"].to_dict()},
                )
                out.messages = [msg]
                out.annotation = "G6 双签缺失/无效，已转人工确认队列（不执行写入）"
                return out
            reason = "; ".join(dict.fromkeys(reject_reasons)) or "all_candidates_rejected"
            return self._result(
                "no_action", f"all_candidates_rejected:{reason}", transitions, notes,
                extra={**common_extra, "rejections": reject_reasons},
            )

        # 9) APPLY 分支
        decision = chosen["decision"]
        effective = dict(chosen["params"])
        cand = chosen["cand"]
        if not self.world.has("SA-04", "write_within_limits"):
            transitions.append("SUGGEST")
            msg, payload = self._suggest_message(
                chosen, params_current, seam_id, trace_key, task_id, level,
                basis="response_surface+simulation", reason="level_suggest_only",
            )
            out = self._result(
                "suggested", "level_suggest_only", transitions, notes,
                extra={**common_extra, "suggest": payload, "gate_decision": decision.to_dict()},
            )
            out.messages = [msg]
            return out

        # 红线三前置检查：相对基线累计偏移 ≥8% 一律冻结
        offs = cumulative_offsets(effective, baseline)
        for dim in PCT_DIMS:
            if dim in offs and abs(offs[dim]) >= 8.0:
                self.world.guardian.freeze(
                    f"cumulative_offset_8pct:{dim}:{offs[dim]:.2f}%",
                    {"seam_id": seam_id, "offsets": dict(offs)},
                )
                transitions.append("FREEZE")
                return self._result(
                    "no_action", "cumulative_offset_limit_8pct", transitions, notes,
                    extra={**common_extra, "cumulative_offsets": offs},
                )

        self._change_seq += 1
        change_seq = self._change_seq
        changes = self._changes_dict(params_current, effective)
        write_res = self._write_params(
            seam_id, effective, f"write:{seam_id}:{change_seq}", budget, trace_key,
        )
        if write_res is None:
            transitions.append("ABORT")
            return self._result("no_action", "bus_unavailable", transitions, notes,
                                extra={**common_extra, "gate_decision": decision.to_dict()})
        code = (write_res.data or {}).get("readback_status_code") if write_res.data else None

        if write_res.ok and code == "OK":
            transitions.extend(["APPLY", "VERIFY", "COMMIT"])
            changed_dims = list(changes.keys())
            for dim in changed_dims:
                self.change_history.append({
                    "seam_index": seam_index, "dim": dim, "seam_id": seam_id,
                    "change_seq": change_seq,
                })
            self.last_change_seam_index = seam_index
            self.current_param_seq = change_seq
            sim_out: dict[str, Any] = {}
            g4 = decision.outcome("G4")
            if g4 is not None:
                sim_out = g4.evidence.get("outputs") or {}
            predicted = sim_out.get("predicted_penetration_mm")
            if predicted is None:
                predicted = cand.get("predicted_mm")
            self.pending_verify = {
                "seam_id": seam_id, "predicted_mm": predicted,
                "params": dict(effective), "change_seq": change_seq,
            }
            now = self.clock.now_ms()
            applied_payload = {
                "seam_id": seam_id,
                "params": dict(effective),
                "readback_ok": True,
                "effective_at_ms": now,
                "change_seq": change_seq,
                "readback_status_code": "OK",
                "dimension": ",".join(changed_dims),
            }
            msg = make_message(
                "param.applied", CURRENT_VERSIONS["param.applied"], applied_payload,
                producer="SA-04", trace_key=trace_key, seam_id=seam_id, task_id=task_id,
                created_at_ms=now, idempotency_key=f"param.applied:{seam_id}:{change_seq}",
                evidence_id=new_evidence_id(),
            )
            self.world.guardian.note_applied(seam_id, effective, baseline)
            out = self._result(
                "applied", "all_gates_passed", transitions, notes,
                extra={
                    **common_extra,
                    "applied": applied_payload,
                    "change_seq": change_seq,
                    "gate_decision": decision.to_dict(),
                },
            )
            out.messages = [msg]
            return out

        if code == "UNSUPPORTED":
            transitions.append("APPLY")
            transitions.append("ABORT")
            msg, payload = self._suggest_message(
                chosen, params_current, seam_id, trace_key, task_id, level,
                basis="response_surface+simulation", reason="readback_unsupported",
            )
            out = self._result(
                "suggested", "readback_unsupported", transitions, notes,
                extra={**common_extra, "suggest": payload, "gate_decision": decision.to_dict()},
            )
            out.messages = [msg]
            out.degraded = True
            out.annotation = "回读不支持，自动写已禁用，降级为参数建议"
            return out

        # 总线离线：不进行回滚写，直接中止本次调参
        write_err = (write_res.error or "") if write_res is not None else ""
        if "BusUnavailable" in write_err:
            transitions.append("ABORT")
            self._change_seq -= 1
            return self._result(
                "no_action", "bus_unavailable", transitions, notes,
                extra={**common_extra, "gate_decision": decision.to_dict()},
            )

        # 回读不一致 / 写超时 / 写失败：回滚上一组参数（重试 ≤2）
        rolled_back = self._rollback(seam_id, params_current, change_seq, budget, trace_key)
        transitions.append("ABORT")
        if "WriteTimeout" in write_err:
            reason = "write_timeout_rolled_back" if rolled_back else "write_timeout_rollback_failed"
        else:
            reason = "readback_mismatch_rolled_back" if rolled_back else "readback_mismatch_rollback_failed"
        self._change_seq -= 1
        return self._result(
            "no_action", reason, transitions, notes,
            extra={
                **common_extra, "rolled_back": rolled_back,
                "write_error": write_err or code, "gate_decision": decision.to_dict(),
            },
        )

    # ------------------------------------------------------------- 结果封装
    def _result(self, outcome: str, reason: str, transitions: list[str], notes: list[str],
                extra: dict[str, Any] | None = None) -> AgentResult:
        outputs = {
            "outcome": outcome,
            "reason": reason,
            "state_transitions": list(transitions),
        }
        if extra:
            outputs.update(extra)
        return AgentResult(outputs=outputs, notes=list(notes))

    # ------------------------------------------------------------- 候选生成
    def _generate_candidates(
        self,
        current: dict[str, float],
        surface: ResponseSurface | None,
        center: float,
        lo: float,
        hi: float,
        weld: dict[str, Any],
    ) -> list[dict[str, Any]]:
        cands: list[dict[str, Any]] = []
        seen: set[tuple] = set()
        for offset in CANDIDATE_OFFSETS:
            params = dict(current)
            for dim, delta in offset.items():
                if dim not in params:
                    continue
                params[dim] = round(float(params[dim]) * (1.0 + delta), 6)
            key = tuple(sorted((k, round(v, 6)) for k, v in params.items()))
            if key in seen:
                continue
            seen.add(key)
            cands.append({"params": params, "offset": dict(offset)})

        if surface is None:
            # 无响应面：降级为规则建议（方向：熔深偏低则增功率/降焊速，反之亦然）
            pen = weld.get("penetration_mm")
            rule: list[dict[str, Any]] = []
            if pen is None:
                return []
            direction = 1.0 if pen < lo else (-1.0 if pen > hi else 0.0)
            if direction == 0.0:
                return []
            p = dict(current)
            if "power_kw" in p:
                p["power_kw"] = round(p["power_kw"] * (1.0 + 0.01 * direction), 6)
                rule.append({"params": p, "offset": {"power_kw": 0.01 * direction}, "rule_degraded": True})
            p2 = dict(current)
            if "speed_m_per_min" in p2:
                p2["speed_m_per_min"] = round(p2["speed_m_per_min"] * (1.0 - 0.01 * direction), 6)
                rule.append({"params": p2, "offset": {"speed_m_per_min": -0.01 * direction}, "rule_degraded": True})
            return self._select_candidates(rule)

        scored: list[tuple[tuple, dict[str, Any]]] = []
        for cand in cands:
            mu, sd = surface.predict(cand["params"])
            in_band = lo <= mu <= hi
            magnitude = sum(abs(v) for v in cand["offset"].values())
            score = (
                0 if in_band else 1,
                abs(mu - center),
                sd,
                magnitude,
            )
            cand["predicted_mm"] = round(float(mu), 6)
            cand["predicted_std_mm"] = round(float(sd), 6)
            scored.append((score, cand))
        scored.sort(key=lambda x: x[0])
        return self._select_candidates([c for _, c in scored])

    # ------------------------------------------------------------- 门控构建
    def _pick_tokens(self, task_input: dict[str, Any], seam_id: str, level: str,
                     current: dict[str, float]) -> list:
        tokens = []
        explicit = task_input.get("auth_token")
        if explicit is not None:
            tokens.append(explicit)
        tokens.extend(self.world.approvals.all_tokens())
        return tokens

    def _find_valid_token(self, tokens: list, level: str, seam_id: str,
                          candidate: dict[str, float], current: dict[str, float]) -> Any:
        changes = {
            dim: abs(float(candidate[dim]) - float(current.get(dim, 0.0)))
            for dim in candidate
            if abs(float(candidate[dim]) - float(current.get(dim, 0.0))) > 1e-9
        }
        now = self.clock.now_ms()
        for tok in tokens:
            if tok is None:
                continue
            if tok.seam_id not in (None, seam_id):
                continue
            ok, _ = validate_token(tok, level=level, changes=changes, now_ms=now)
            if ok:
                return tok
        return None

    def _build_gate_ctx(
        self, *, seam_id: str, trace_key: str, level: str, material, thickness: float,
        joint, context: dict, baseline: dict, current: dict, candidate: dict,
        card: dict, param_windows: dict, coverage, seam_index: int, budget,
        task_input: dict, token_cache: list,
    ) -> GateContext:
        def sim_runner(eff: dict[str, float]) -> dict[str, Any]:
            res = self.world.tools.invoke(
                "simulation_preview", "SA-04",
                {
                    "params": dict(eff), "thickness_mm": thickness,
                    "model_version": self.world.models.active_version(),
                },
                budget=budget, trace_key=trace_key,
            )
            if not res.ok and res.error == "timeout":
                return {"timeout": True}
            if not res.ok:
                return {"ok": False, "error": res.error}
            return res.data or {}

        token = self._find_valid_token(token_cache, level, seam_id, candidate, current)
        return GateContext(
            seam_id=seam_id,
            trace_key=trace_key,
            level=level,
            material=str(material),
            thickness_mm=float(thickness),
            joint_type=str(joint),
            equipment_state=str(context.get("equipment_state", "normal")),
            baseline=dict(baseline),
            current=dict(current),
            candidate=dict(candidate),
            process_card=card,
            param_windows={k: tuple(v) for k, v in param_windows.items()},
            coverage=coverage,
            seam_index=seam_index,
            change_history=list(self.change_history),
            cumulative_offsets=cumulative_offsets(candidate, baseline),
            sim_runner=sim_runner,
            auth_token=token,
            watchdog=self.world.guardian.watchdog_state(),
            now_ms=self.clock.now_ms(),
            model_version=self.world.models.active_version(),
            contract_version=f"param.applied/{CURRENT_VERSIONS['param.applied']}",
            card_version=str(card.get("version", "")),
        )

    # ------------------------------------------------------------- 消息与写入
    @staticmethod
    def _changes_dict(current: dict[str, float], candidate: dict[str, float]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for dim, value in candidate.items():
            cur = float(current.get(dim, 0.0))
            if abs(float(value) - cur) <= 1e-9:
                continue
            out[dim] = {
                "from": cur,
                "to": float(value),
                "delta": round(float(value) - cur, 6),
                "pct": round((float(value) - cur) / abs(cur) * 100.0, 4) if cur else None,
            }
        return out

    def _suggest_message(self, entry: dict[str, Any], current: dict[str, float], seam_id: str,
                         trace_key: str, task_id, level: str, *, basis: str,
                         reason: str) -> tuple[Any, dict[str, Any]]:
        effective = entry["params"]
        changes = self._changes_dict(current, effective)
        predicted = entry["cand"].get("predicted_mm")
        worst = (
            f"预测熔深约 {predicted:.3f} mm，若工艺波动可能仍不达标"
            if predicted is not None else "参数变更后仍需人工确认与验证"
        )
        payload = {
            "seam_id": seam_id,
            "params": dict(effective),
            "changes": changes,
            "basis": basis,
            "worst_consequence": worst,
            "suggested_level": level,
            "change_seq": self._change_seq + 1,
            "reason": reason,
        }
        now = self.clock.now_ms()
        msg = make_message(
            "param.suggest", CURRENT_VERSIONS["param.suggest"], payload,
            producer="SA-04", trace_key=trace_key, seam_id=seam_id, task_id=task_id,
            created_at_ms=now,
            idempotency_key=f"param.suggest:{seam_id}:{self._change_seq + 1}:{reason}",
            evidence_id=new_evidence_id(),
        )
        return msg, payload

    def _write_params(self, seam_id: str, params: dict[str, float], idempotency_key: str,
                      budget, trace_key: str):
        try:
            res = self.world.tools.invoke(
                "parameter_write", "SA-04",
                {"seam_id": seam_id, "params": dict(params), "idempotency_key": idempotency_key},
                budget=budget, trace_key=trace_key,
            )
            return res
        except BudgetExceeded:
            raise
        except Exception:  # 总线不可用等
            return None

    def _rollback(self, seam_id: str, previous_params: dict[str, float], change_seq: int,
                  budget, trace_key: str) -> bool:
        for attempt in range(1, 3):
            key = f"rollback:{seam_id}:{change_seq}:{attempt}"
            try:
                res = self.world.tools.invoke(
                    "parameter_write", "SA-04",
                    {"seam_id": seam_id, "params": dict(previous_params), "idempotency_key": key},
                    budget=budget, trace_key=trace_key,
                )
            except BudgetExceeded:
                raise
            except Exception:
                continue
            if res.ok and (res.data or {}).get("readback_status_code") == "OK":
                return True
        return False

    # ------------------------------------------------------------- 缝后验证
    def _verify_tolerance(self) -> float:
        policies = getattr(self.world, "policies", None)
        if policies is None:
            return VERIFY_TOLERANCE_MM
        try:
            return float(policies.value("policy:SA-04:verify_tolerance_mm", VERIFY_TOLERANCE_MM))
        except (TypeError, ValueError):
            return VERIFY_TOLERANCE_MM

    def on_next_result(self, weld_payload: dict[str, Any], *, trace_key: str = "",
                       task_id: str | None = None) -> list[Any]:
        pv = self.pending_verify
        if not pv:
            return []
        seam_id = weld_payload.get("seam_id")
        if seam_id == pv["seam_id"]:
            return []
        self.pending_verify = None
        predicted = pv.get("predicted_mm")
        measured = weld_payload.get("penetration_mm")
        if predicted is None:
            predicted = measured
        tolerance = self._verify_tolerance()
        converged = (
            predicted is not None and measured is not None
            and abs(float(measured) - float(predicted)) <= tolerance
        )
        if converged:
            self.non_convergence_streak = 0
            recommendation = "保留"
        else:
            self.non_convergence_streak += 1
            recommendation = "回滚"
            if self.non_convergence_streak >= 2:
                self.world.guardian.freeze(
                    "SA-04_verify:continuous_non_convergence_x2",
                    {"seam_id": pv["seam_id"], "streak": self.non_convergence_streak},
                )
        now = self.clock.now_ms()
        payload = {
            "seam_id": pv["seam_id"],
            "predicted_mm": predicted,
            "measured_mm": measured,
            "converged": bool(converged),
            "recommendation": recommendation,
        }
        msg = make_message(
            "verify.done", CURRENT_VERSIONS["verify.done"], payload,
            producer="SA-04", trace_key=trace_key or f"{pv['seam_id']}|verify",
            seam_id=pv["seam_id"], task_id=task_id, created_at_ms=now,
            idempotency_key=f"verify.done:{pv['seam_id']}:{pv['change_seq']}",
            evidence_id=new_evidence_id(),
        )
        return [msg]

    # ------------------------------------------------------------- 人工复位
    def apply_manual_reset(self) -> None:
        self.change_history.clear()
        self.last_change_seam_index = None
        self.pending_verify = None
        self.non_convergence_streak = 0
        self.current_param_seq = 0
