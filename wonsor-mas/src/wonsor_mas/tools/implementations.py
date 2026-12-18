"""六个工具的实现（均无网络依赖，可由集成测试直接驱动）。"""
from __future__ import annotations

from typing import Any, Callable

from ..core.errors import ToolTimeoutError
from ..core.ids import next_secret_number, new_evidence_id
from ..core.clock import Clock
from ..models.physics import line_energy_j_per_mm, normalized_heat_input
from .registry import ToolSpec, ToolRegistry

DEFAULT_BASELINE_PARAMS = {
    "power_kw": 3.0,
    "speed_m_per_min": 3.0,
    "defocus_mm": 0.0,
    "wobble_amp_mm": 0.5,
    "wobble_freq_hz": 100.0,
    "gas_flow_lpm": 18.0,
}


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, float(x)))


class SimulationPreviewTool:
    """仿真预演（只读，300ms）。确定性物理公式 + 成形风险。"""

    def __init__(self, delay_ms: float = 30.0, model_version: str = "RS-20261217-01"):
        self.delay_ms = float(delay_ms)
        self.force_timeout = False
        self.model_version = model_version

    def __call__(self, args: dict) -> tuple[dict, float]:
        if self.force_timeout:
            raise ToolTimeoutError("仿真预演超时（注入）")
        params = args["params"]
        thickness = float(args["thickness_mm"])
        p = float(params["power_kw"])
        v = float(params["speed_m_per_min"])
        e = line_energy_j_per_mm(p, v)
        j = normalized_heat_input(p, v, thickness)
        pen = 0.03 * j
        forming = {
            "porosity_risk": round(_clamp((e - 70.0) / 60.0), 4),
            "undercut_risk": round(_clamp((e - 80.0) / 80.0), 4),
            "spatter_risk": round(_clamp((e - 90.0) / 80.0), 4),
        }
        return {
            "ok": True, "timeout": False,
            "predicted_penetration_mm": round(pen, 6),
            "forming": forming,
            "J": round(j, 4), "E": round(e, 4),
            "model_version": args.get("model_version", self.model_version),
            "sim_ms": self.delay_ms,
        }, self.delay_ms


class VariableQueryTool:
    """变量查询（只读，100ms）。"""

    def __init__(self, reader: Callable[[str], Any], delay_ms: float = 3.0):
        self.reader = reader
        self.delay_ms = float(delay_ms)

    def __call__(self, args: dict) -> tuple[dict, float]:
        names = args.get("variables") or list(args.get("names") or [])
        values = {n: self.reader(n) for n in names}
        return {"ok": True, "values": values}, self.delay_ms


class ParameterWriteTool:
    """参数写入（写，500ms，仅 SA-04 且经 SA-07 放行）：经应用总线写 PLC 并回读。"""

    def __init__(self, app_bus, plant, delay_ms: float = 20.0):
        self.app_bus = app_bus
        self.plant = plant
        self.delay_ms = delay_ms

    def __call__(self, args: dict) -> tuple[dict, float]:
        seam_id = args.get("seam_id", "")
        params = dict(args.get("params") or {})
        idempotency_key = args.get("idempotency_key") or f"write:{seam_id}:{next_secret_number()}"

        def perform():
            self.plant.write_delay_ms = self.delay_ms
            return self.plant.write_params(params)

        outcome = self.app_bus.execute_write(seam_id, idempotency_key, perform)
        return outcome.to_dict(), float(outcome.latency_ms)


class ReportRenderTool:
    """报告渲染（只读，5s）。"""

    def __init__(self, delay_ms: float = 40.0):
        self.delay_ms = float(delay_ms)

    def __call__(self, args: dict) -> tuple[dict, float]:
        template = args.get("template", "8d")
        fields = args.get("fields", {}) or {}
        if template == "8d":
            lines = [f"# 8D 报告（{fields.get('title', '焊接熔深异常')}）", ""]
            for key in ("D1", "D2", "D3", "D4", "D5", "D6", "D7", "D8"):
                lines.append(f"## {key}")
                lines.append(str(fields.get(key, "（待补充）")))
                lines.append("")
            md = "\n".join(lines)
        elif template == "weekly":
            lines = [f"# 周报：{fields.get('title', '熔深在线监测')}", ""]
            for key, value in fields.items():
                lines.append(f"- **{key}**：{value}")
            md = "\n".join(lines)
        else:
            md = str(fields.get("markdown", ""))
        return {"ok": True, "template": template, "markdown": md}, self.delay_ms


class MetallographyEntryTool:
    """金相录入（写，人工触发，仅 SA-05）：金相切片是唯一真值。"""

    def __init__(self, archive, clock, delay_ms: float = 10.0):
        self.archive = archive
        self.clock = clock
        self.delay_ms = float(delay_ms)

    def __call__(self, args: dict) -> tuple[dict, float]:
        seam_id = args["seam_id"]
        data = dict(args.get("data") or {})
        evidence_id = args.get("evidence_id") or new_evidence_id()
        rec = self.archive.append_metallography(
            seam_id, data, writer="SA-05",
            evidence_id=evidence_id,
            contract_version=args.get("contract_version", "internal.metallography/1.0"),
            executed_at_ms=args.get("executed_at_ms", self.clock.now_ms()),
            trace_key=args.get("trace_key"),
        )
        return {
            "ok": True, "record_id": rec.record_id, "seam_id": seam_id, "evidence_id": evidence_id,
        }, self.delay_ms


class ArchiveSearchTool:
    """档案检索（只读，2s）。"""

    def __init__(self, archive, delay_ms: float = 15.0):
        self.archive = archive
        self.delay_ms = float(delay_ms)

    def __call__(self, args: dict) -> tuple[dict, float]:
        results = self.archive.search(filters=args.get("filters"), limit=args.get("limit"))
        return {"ok": True, "results": results, "count": len(results)}, self.delay_ms


def register_default_tools(
    registry: ToolRegistry,
    *,
    archive,
    app_bus,
    plant,
    clock: Clock,
    sim_delay_ms: float = 30.0,
) -> dict[str, Any]:
    """注册六个工具，返回各工具实例以便测试注入故障。"""
    sim = SimulationPreviewTool(delay_ms=sim_delay_ms)
    var = VariableQueryTool(reader=plant.read_variable)
    param_write = ParameterWriteTool(app_bus, plant)
    report = ReportRenderTool()
    metallo = MetallographyEntryTool(archive, clock)
    search = ArchiveSearchTool(archive)

    registry.register(ToolSpec(
        name="simulation_preview", version="1.0",
        purpose="仿真预演：候选参数下的预测熔深与成形风险（只读）",
        callers=frozenset({"SA-04", "SA-05"}), permission="read", timeout_ms=300.0,
    ), sim)
    registry.register(ToolSpec(
        name="variable_query", version="1.0",
        purpose="变量查询：读取产线设备变量与工艺参数（只读）",
        callers=frozenset({"SA-01", "SA-04", "SA-07"}), permission="read", timeout_ms=100.0,
    ), var)
    registry.register(ToolSpec(
        name="parameter_write", version="1.0",
        purpose="参数写入：写 PLC 并回读，经 SA-07 放行后执行（写）",
        callers=frozenset({"SA-04"}), permission="write", timeout_ms=500.0,
    ), param_write)
    registry.register(ToolSpec(
        name="report_render", version="1.0",
        purpose="报告渲染：8D 成文 / 周报渲染（只读）",
        callers=frozenset({"SA-06"}), permission="read", timeout_ms=5000.0,
    ), report)
    registry.register(ToolSpec(
        name="metallography_entry", version="1.0",
        purpose="金相录入：人工触发写入金相回标切片数据（写，唯一真值）",
        callers=frozenset({"SA-05"}), permission="write", timeout_ms=1000.0,
    ), metallo)
    registry.register(ToolSpec(
        name="archive_search", version="1.0",
        purpose="档案检索：按条件检索焊缝档案（只读）",
        callers=frozenset({"SA-03", "SA-06", "SA-08"}), permission="read", timeout_ms=2000.0,
    ), search)
    return {
        "simulation_preview": sim,
        "variable_query": var,
        "parameter_write": param_write,
        "report_render": report,
        "metallography_entry": metallo,
        "archive_search": search,
    }
