"""契约注册表与版本兼容规则（表 5-2）。

规则：
- 同一大版本内只增字段、不改语义 → 1.x 双向兼容（旧客户端忽略未知字段）。
- 破坏性变更必须升主版本；旧版可运行两个大版本。
- 工具调用契约 `tool.invoke` 携带版本号，新旧工具可并存 90 天。
- 审计契约只追加字段；审计流不允许丢弃。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from ..core.errors import ContractViolationError
from .envelope import Message


def _ver_tuple(v: str) -> tuple[int, int]:
    parts = v.split(".")
    if len(parts) != 2:
        raise ContractViolationError(f"版本号应为 主.次 形式: {v}")
    return int(parts[0]), int(parts[1])


@dataclass(frozen=True)
class FieldSpec:
    name: str
    required_from: str | None = None  # None 表示可选字段
    note: str = ""


@dataclass(frozen=True)
class ContractSpec:
    name: str
    versions: tuple[str, ...]
    fields: tuple[FieldSpec, ...]
    semantic: str
    keep_major_back: int = 2
    coexist_days: int | None = None

    @property
    def current_version(self) -> str:
        return self.versions[-1]

    def required_fields(self, version: str) -> tuple[str, ...]:
        v = _ver_tuple(version)
        out = []
        for f in self.fields:
            if f.required_from is None:
                continue
            if _ver_tuple(f.required_from) <= v:
                out.append(f.name)
        return tuple(out)

    def known_fields(self, version: str) -> tuple[str, ...]:
        v = _ver_tuple(version)
        out = []
        for f in self.fields:
            if f.required_from is None or _ver_tuple(f.required_from) <= v:
                out.append(f.name)
        return tuple(out)

    def max_major(self) -> int:
        return max(_ver_tuple(v)[0] for v in self.versions)


CURRENT_VERSIONS: dict[str, str] = {
    "weld.result": "1.2",
    "param.suggest": "1.1",
    "param.applied": "1.1",
    "verify.done": "1.0",
    "audit.record": "1.0",
    "tool.invoke": "2.0",
    "drift.alert": "1.0",
    "calibration.done": "1.0",
    "knowledge.query": "1.0",
    "knowledge.answer": "1.0",
}

CONTRACTS: dict[str, ContractSpec] = {
    "weld.result": ContractSpec(
        name="weld.result",
        versions=("1.0", "1.1", "1.2"),
        semantic="检测→调参；焊缝判定结果，v1.1 增加置信区间，v1.2 增加拒判/偏差/健康度",
        fields=(
            FieldSpec("seam_id", "1.0"),
            FieldSpec("penetration_mm", "1.0"),
            FieldSpec("verdict", "1.0", "OK / SUSPECT / NG / REJECT"),
            FieldSpec("confidence", "1.1"),
            FieldSpec("ci_low_mm", "1.1"),
            FieldSpec("ci_high_mm", "1.1"),
            FieldSpec("model_version", "1.1"),
            FieldSpec("rejected", "1.2"),
            FieldSpec("bias_mm", "1.2"),
            FieldSpec("sensor_health", "1.2"),
            FieldSpec("threshold_version", "1.2"),
            FieldSpec("reason", None),
            FieldSpec("untrusted", None),
            FieldSpec("physics", None),
            FieldSpec("features", None),
        ),
    ),
    "param.suggest": ContractSpec(
        name="param.suggest",
        versions=("1.0", "1.1"),
        semantic="调参→人工；候选参数建议，v1.1 增加变更序号",
        fields=(
            FieldSpec("seam_id", "1.0"),
            FieldSpec("params", "1.0"),
            FieldSpec("changes", "1.0"),
            FieldSpec("basis", "1.0"),
            FieldSpec("worst_consequence", "1.0"),
            FieldSpec("suggested_level", "1.0"),
            FieldSpec("change_seq", "1.1"),
            FieldSpec("reason", None),
        ),
    ),
    "param.applied": ContractSpec(
        name="param.applied",
        versions=("1.0", "1.1"),
        semantic="调参→检测；实际写入值+回读确认，v1.1 增加回读状态码",
        fields=(
            FieldSpec("seam_id", "1.0"),
            FieldSpec("params", "1.0"),
            FieldSpec("readback_ok", "1.0"),
            FieldSpec("effective_at_ms", "1.0"),
            FieldSpec("change_seq", "1.0"),
            FieldSpec("readback_status_code", "1.1"),
            FieldSpec("dimension", None),
        ),
    ),
    "verify.done": ContractSpec(
        name="verify.done",
        versions=("1.0",),
        semantic="检测→调参；预测 vs 实测、是否收敛、建议保留或回滚",
        fields=(
            FieldSpec("seam_id", "1.0"),
            FieldSpec("predicted_mm", "1.0"),
            FieldSpec("measured_mm", "1.0"),
            FieldSpec("converged", "1.0"),
            FieldSpec("recommendation", "1.0"),
        ),
    ),
    "audit.record": ContractSpec(
        name="audit.record",
        versions=("1.0",),
        semantic="审计流：WORM 只追加、不允许丢弃，保留 ≥3 年",
        fields=(
            FieldSpec("actor", "1.0"),
            FieldSpec("action", "1.0"),
            FieldSpec("trace_key", "1.0"),
            FieldSpec("evidence_id", "1.0"),
            FieldSpec("contract_version", "1.0"),
            FieldSpec("executed_at_ms", "1.0"),
            FieldSpec("detail", "1.0"),
        ),
    ),
    "tool.invoke": ContractSpec(
        name="tool.invoke",
        versions=("1.0", "2.0"),
        semantic="工具调用 RPC（带版本号）；新旧工具可并存 90 天",
        fields=(
            FieldSpec("tool_name", "1.0"),
            FieldSpec("caller", "1.0"),
            FieldSpec("arguments", "1.0"),
            FieldSpec("timeout_ms", "1.0"),
            FieldSpec("tool_version", "2.0"),
        ),
        coexist_days=90,
    ),
    "drift.alert": ContractSpec(
        name="drift.alert",
        versions=("1.0",),
        semantic="SA-08 漂移告警事件",
        fields=(
            FieldSpec("alert_id", "1.0"),
            FieldSpec("metric", "1.0"),
            FieldSpec("value", "1.0"),
            FieldSpec("threshold", "1.0"),
            FieldSpec("window", "1.0"),
            FieldSpec("severity", "1.0"),
            FieldSpec("model_version", "1.0"),
        ),
    ),
    "calibration.done": ContractSpec(
        name="calibration.done",
        versions=("1.0",),
        semantic="标定完成回标事件",
        fields=(
            FieldSpec("calibration_id", "1.0"),
            FieldSpec("material", "1.0"),
            FieldSpec("thickness_mm", "1.0"),
            FieldSpec("joint_type", "1.0"),
            FieldSpec("sample_count", "1.0"),
            FieldSpec("model_version", "1.0"),
            FieldSpec("metrics", "1.0"),
        ),
    ),
    "knowledge.query": ContractSpec(
        name="knowledge.query",
        versions=("1.0",),
        semantic="人工发起问询",
        fields=(
            FieldSpec("query", "1.0"),
            FieldSpec("requester", "1.0"),
        ),
    ),
    "knowledge.answer": ContractSpec(
        name="knowledge.answer",
        versions=("1.0",),
        semantic="SA-06 知识问答输出：带出处回答，无出处即回答不确定",
        fields=(
            FieldSpec("answer", "1.0"),
            FieldSpec("certain", "1.0"),
            FieldSpec("citations", "1.0"),
        ),
    ),
}


class ChangeKind(str, Enum):
    ADD_OPTIONAL_FIELD = "add_optional_field"
    ADD_MESSAGE = "add_message"
    DEPRECATE = "deprecate"
    REMOVE_FIELD = "remove_field"
    RENAME_FIELD = "rename_field"
    CHANGE_SEMANTICS = "change_semantics"


_DESTRUCTIVE = {ChangeKind.REMOVE_FIELD, ChangeKind.RENAME_FIELD, ChangeKind.CHANGE_SEMANTICS}
_MINOR_OK = {ChangeKind.ADD_OPTIONAL_FIELD, ChangeKind.ADD_MESSAGE, ChangeKind.DEPRECATE}


@dataclass
class ValidationReport:
    contract: str
    version: str
    unknown_fields: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class ContractRegistry:
    """契约版本的校验、兼容检查与变更审查。"""

    def __init__(self, specs: dict[str, ContractSpec] | None = None):
        self.specs = specs or CONTRACTS

    def spec(self, contract: str) -> ContractSpec:
        if contract not in self.specs:
            raise ContractViolationError(f"未知契约: {contract}")
        return self.specs[contract]

    def current_version(self, contract: str) -> str:
        return self.spec(contract).current_version

    def supported_majors(self, contract: str) -> set[int]:
        spec = self.spec(contract)
        top = spec.max_major()
        return set(range(max(1, top - spec.keep_major_back + 1), top + 1))

    def is_supported(self, contract: str, version: str) -> bool:
        spec = self.spec(contract)
        if version not in spec.versions:
            return False
        major, _ = _ver_tuple(version)
        return major in self.supported_majors(contract)

    def validate(self, msg: Message) -> ValidationReport:
        spec = self.spec(msg.contract)
        if msg.version not in spec.versions:
            raise ContractViolationError(
                f"{msg.contract} 不支持的版本 {msg.version}（可用: {spec.versions}）"
            )
        if not self.is_supported(msg.contract, msg.version):
            raise ContractViolationError(f"{msg.contract}@{msg.version} 已超出两个大版本的支持窗口")
        report = ValidationReport(contract=msg.contract, version=msg.version)
        for name in spec.required_fields(msg.version):
            if name not in msg.payload or msg.payload[name] is None:
                raise ContractViolationError(
                    f"{msg.contract}@{msg.version} 缺少必填字段: {name}"
                )
        known = set(spec.known_fields(msg.version)) | {"seam_id", "task_id"}
        report.unknown_fields = sorted(k for k in msg.payload if k not in known)
        return report

    def validate_or_raise(self, msg: Message) -> None:
        self.validate(msg)

    def assert_change(
        self,
        contract: str,
        old_version: str,
        new_version: str,
        changes: list[ChangeKind],
        *,
        declared_major_bump: bool | None = None,
    ) -> dict[str, Any]:
        """审查一次契约变更是否合规；违规即抛 ContractViolationError。"""
        spec = self.spec(contract)
        old_major, _ = _ver_tuple(old_version)
        new_major, new_minor = _ver_tuple(new_version)
        old_minor = _ver_tuple(old_version)[1]
        major_bumped = new_major > old_major
        if declared_major_bump is not None:
            major_bumped = declared_major_bump

        destructive = [c for c in changes if c in _DESTRUCTIVE]
        additive = [c for c in changes if c in _MINOR_OK]
        if destructive:
            if not major_bumped:
                raise ContractViolationError(
                    f"{contract}: 破坏性变更 {[c.value for c in destructive]} 必须升主版本"
                )
            return {"ok": True, "action": "major_bump", "new_version": new_version}
        if not additive:
            raise ContractViolationError(f"{contract}: 未声明任何变更类型")
        if major_bumped:
            return {"ok": True, "action": "major_bump", "new_version": new_version}
        if new_major == old_major and new_minor > old_minor:
            return {"ok": True, "action": "minor_bump", "new_version": new_version}
        raise ContractViolationError(
            f"{contract}: 增量变更（{[c.value for c in additive]}）必须提升次版本号 "
            f"（当前 {old_version} → 提议 {new_version}）"
        )

    def cross_major_compatible(self, contract: str, producer_version: str, consumer_version: str) -> bool:
        """两个版本能否在同一系统内共存（同大版本双向兼容；旧大版本仍在支持窗口内）。"""
        spec = self.spec(contract)
        if producer_version not in spec.versions or consumer_version not in spec.versions:
            return False
        pm, _ = _ver_tuple(producer_version)
        cm, _ = _ver_tuple(consumer_version)
        if pm == cm:
            return True
        supported = self.supported_majors(contract)
        return pm in supported and cm in supported

    def old_client_view(self, msg: Message, client_version: str) -> dict[str, Any]:
        """模拟旧版客户端：只读取自己认识的字段，忽略未知字段。"""
        spec = self.spec(msg.contract)
        known = set(spec.known_fields(client_version)) | {"seam_id", "task_id"}
        return {k: v for k, v in msg.payload.items() if k in known}
