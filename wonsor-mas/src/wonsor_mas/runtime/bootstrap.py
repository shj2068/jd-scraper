"""系统引导：载入工艺卡（外部只读）、现役模型、试验样本、失效模式库与传感器档案。"""
from __future__ import annotations

from typing import Any

from ..compliance.sources import load_json
from ..tools.implementations import DEFAULT_BASELINE_PARAMS

DEFAULT_MODEL_VERSION = "M-20261217-01"

_COMMON_WINDOWS: dict[str, list[float]] = {
    "defocus_mm": [-3.0, 3.0],
    "wobble_amp_mm": [0.0, 2.0],
    "wobble_freq_hz": [0.0, 300.0],
    "gas_flow_lpm": [10.0, 25.0],
}


def default_cards() -> list[dict[str, Any]]:
    al_baseline = {k: float(v) for k, v in DEFAULT_BASELINE_PARAMS.items()}
    cs_baseline = {
        "power_kw": 4.2, "speed_m_per_min": 2.5, "defocus_mm": 0.0,
        "wobble_amp_mm": 0.6, "wobble_freq_hz": 120.0, "gas_flow_lpm": 15.0,
    }
    ss_baseline = {
        "power_kw": 2.5, "speed_m_per_min": 3.5, "defocus_mm": 0.0,
        "wobble_amp_mm": 0.4, "wobble_freq_hz": 100.0, "gas_flow_lpm": 16.0,
    }
    return [
        {
            "card_no": "PC-AL-1.5-BUTT", "version": "V1.0",
            "material": "aluminum", "thickness_mm": 1.5, "joint_type": "butt",
            "penetration_window_mm": [1.0, 1.8],
            "baseline_params": al_baseline,
            "param_windows": {
                "power_kw": [2.7, 3.3], "speed_m_per_min": [2.7, 3.3], **_COMMON_WINDOWS,
            },
            "rules": [
                {"rule_id": "R-AL-01", "clause": "工艺卡 5.2", "param": "gas_flow_lpm",
                 "op": ">=", "value": 12.0, "description": "保护气流量不低于 12 L/min"},
                {"rule_id": "R-AL-02", "clause": "工艺卡 5.4", "param": "power_kw",
                 "op": "<=", "value": 3.25, "description": "功率上限 3.25 kW"},
            ],
        },
        {
            "card_no": "PC-CS-2.0-BUTT", "version": "V1.0",
            "material": "carbon_steel", "thickness_mm": 2.0, "joint_type": "butt",
            "penetration_window_mm": [1.4, 2.2],
            "baseline_params": cs_baseline,
            "param_windows": {
                "power_kw": [3.8, 4.6], "speed_m_per_min": [2.25, 2.75], **_COMMON_WINDOWS,
            },
            "rules": [
                {"rule_id": "R-CS-01", "clause": "工艺卡 5.3", "param": "gas_flow_lpm",
                 "op": ">=", "value": 12.0, "description": "保护气流量不低于 12 L/min"},
            ],
        },
        {
            "card_no": "PC-SS-1.2-LAP", "version": "V1.0",
            "material": "stainless", "thickness_mm": 1.2, "joint_type": "lap",
            "penetration_window_mm": [0.8, 1.4],
            "baseline_params": ss_baseline,
            "param_windows": {
                "power_kw": [2.25, 2.75], "speed_m_per_min": [3.15, 3.85], **_COMMON_WINDOWS,
            },
            "rules": [
                {"rule_id": "R-SS-01", "clause": "工艺卡 5.5", "param": "gas_flow_lpm",
                 "op": ">=", "value": 12.0, "description": "保护气流量不低于 12 L/min"},
            ],
        },
    ]


def seed_process_cards(world) -> int:
    for card in default_cards():
        world.cards.import_card(card, writer="EXTERNAL")
    return world.cards.count()


def default_bundle(
    version: str = DEFAULT_MODEL_VERSION,
    *,
    prompt_set_version: str = "",
    policy_set_version: str = "",
    **judgement_overrides: Any,
) -> dict[str, Any]:
    judgement = {
        "slope": 0.99, "intercept": 0.02,
        "confidence_threshold": 0.45, "suspect_confidence": 0.75,
        "bias_mm": 0.01, "ng_margin_ratio": 0.05,
        "j_min_ok": 10.0, "j_max_ok": 250.0, "physics_tolerance_mm": 0.5,
        "ci_z": 1.96,
    }
    judgement.update(judgement_overrides)
    bundle: dict[str, Any] = {
        "version": version,
        "judgement": judgement,
        "threshold_version": "TH-1.0",
        "feature_version": "FE-1.0",
        "response_surface": "RS-20261217-01",
        "policy": "POL-1.0",
    }
    # 可选字段：引用自进化提示词/策略集合版本（未启用进化时不写入，保持旧 bundle 形状）
    if prompt_set_version:
        bundle["prompt_set_version"] = prompt_set_version
    if policy_set_version:
        bundle["policy_set_version"] = policy_set_version
    return bundle


def seed_model(world, version: str = DEFAULT_MODEL_VERSION, **judgement_overrides: Any) -> dict[str, Any]:
    prompt_set_version = ""
    policy_set_version = ""
    prompts = getattr(world, "prompts", None)
    prompt_registry = getattr(prompts, "registry", None) if prompts is not None else None
    if prompt_registry is not None:
        try:
            prompt_set_version = prompt_registry.prompt_set_version()
        except KeyError:
            prompt_set_version = ""
    policies = getattr(world, "policies", None)
    policy_registry = getattr(policies, "registry", None) if policies is not None else None
    if policy_registry is not None:
        try:
            policy_set_version = policy_registry.policy_set_version()
        except KeyError:
            policy_set_version = ""
    bundle = default_bundle(
        version,
        prompt_set_version=prompt_set_version,
        policy_set_version=policy_set_version,
        **judgement_overrides,
    )
    stored = world.models.publish(bundle, writer="SA-05")
    world.models.activate(version, writer="SA-08", reason="bootstrap")
    return stored


def _linspace(lo: float, hi: float, n: int) -> list[float]:
    if n <= 1:
        return [round((lo + hi) / 2.0, 6)]
    step = (hi - lo) / (n - 1)
    return [round(lo + i * step, 6) for i in range(n)]


def seed_experiments(world) -> int:
    """每个工艺卡按其功率×焊速窗口播种 5×5=25 对参数—熔深样本（四元标签齐全）。"""
    written = 0
    for card in default_cards():
        windows = card["param_windows"]
        powers = _linspace(*windows["power_kw"], 5)
        speeds = _linspace(*windows["speed_m_per_min"], 5)
        baseline = card["baseline_params"]
        thickness = float(card["thickness_mm"])
        lo, hi = card["penetration_window_mm"]
        four_tags = {
            "material": card["material"], "thickness_mm": thickness,
            "joint_type": card["joint_type"], "equipment_state": "normal",
        }
        idx = 0
        for p in powers:
            for v in speeds:
                idx += 1
                j = 60.0 * p / (v * thickness)
                pen = round(0.03 * j, 6)
                params = {
                    "power_kw": p, "speed_m_per_min": v,
                    "defocus_mm": float(baseline["defocus_mm"]),
                    "wobble_amp_mm": float(baseline["wobble_amp_mm"]),
                    "wobble_freq_hz": float(baseline["wobble_freq_hz"]),
                    "gas_flow_lpm": float(baseline["gas_flow_lpm"]),
                }
                world.experiments.submit(
                    writer="SA-04",
                    seam_id=f"SEED-{card['card_no']}-{idx:02d}",
                    param_seq=0, params=params,
                    result={
                        "penetration_mm": pen,
                        "verdict": "OK" if lo <= pen <= hi else "NG",
                        "confidence": 0.9,
                    },
                    four_tags=dict(four_tags),
                    evidence_id=f"EV-SEED-{card['card_no']}-{idx:02d}",
                    executed_at_ms=0.0, source="seed",
                )
                written += 1
    return written


def seed_failure_modes(world) -> int:
    entries = [
        {
            "mode_code": "FM-001", "name": "未熔透（熔深不足）", "category": "parameter",
            "attribution_category": "parameter",
            "root_cause": "热输入不足或焊速偏快导致熔深低于下限",
            "countermeasure": "在工艺窗口内提高功率/降低焊速，并经 G1–G7 门控与仿真预演后验证",
            "clause_ref": "工艺卡 5.4", "keywords": ["未熔透", "熔深不足", "below_lower_limit", "熔深低于下限"],
            "symptoms": ["熔深低于下限", "焊缝根部未焊透"], "source_refs": ["工艺卡 5.4", "ISO 13919-1"],
        },
        {
            "mode_code": "FM-002", "name": "气孔（保护气不足）", "category": "parameter",
            "attribution_category": "parameter",
            "root_cause": "保护气流量不足或气路泄漏引入气孔",
            "countermeasure": "核查保护气流量 ≥12 L/min 与气路密封",
            "clause_ref": "工艺卡 5.2", "keywords": ["气孔", "保护气", "porosity", "保护气流量不足"],
            "symptoms": ["焊缝表面气孔", "飞溅增多"], "source_refs": ["工艺卡 5.2"],
        },
        {
            "mode_code": "FM-003", "name": "焊偏/对中偏差", "category": "equipment",
            "attribution_category": "equipment",
            "root_cause": "夹具重复定位偏差或光路偏移导致焊缝对中不良",
            "countermeasure": "校准夹具与光路对中，复核设备状态",
            "clause_ref": "工艺卡 6.1", "keywords": ["焊偏", "对中", "偏焊", "对中偏差"],
            "symptoms": ["焊缝偏移", "熔宽不均"], "source_refs": ["工艺卡 6.1"],
        },
        {
            "mode_code": "FM-004", "name": "检测偏差超限", "category": "detection",
            "attribution_category": "detection",
            "root_cause": "光学件污损或标定漂移导致熔深检测偏差 |b|>0.1mm",
            "countermeasure": "清洁或更换光学件并重标定，金相复核",
            "clause_ref": "检测规范 4.1", "keywords": ["检测偏差", "bias", "偏差超限", "重标定"],
            "symptoms": ["|b|>0.1mm", "置信度下降"], "source_refs": ["检测规范 4.1"],
        },
    ]
    for e in entries:
        world.failure_modes.add_entry(
            writer="SA-03", mode_code=e["mode_code"], entry=e,
            evidence_id=f"EV-{e['mode_code']}", executed_at_ms=0.0,
        )
    return world.failure_modes.count()


def seed_sensor_profiles(world) -> int:
    data = load_json("sensor_profiles")
    world.sensor_profiles = list(data.get("series") or [])
    return len(world.sensor_profiles)


def seed_all(world) -> dict[str, int]:
    cards = seed_process_cards(world)
    seed_model(world)
    models = len(world.models.all_versions())
    experiments = seed_experiments(world)
    failure_modes = seed_failure_modes(world)
    sensor_profiles = seed_sensor_profiles(world)
    return {
        "cards": cards,
        "models": models,
        "experiments": experiments,
        "failure_modes": failure_modes,
        "sensor_profiles": sensor_profiles,
    }
