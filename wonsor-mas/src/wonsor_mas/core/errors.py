"""统一异常体系。"""
from __future__ import annotations


class WonsorError(Exception):
    """项目内所有业务异常的基类。"""


# ---- 记忆 / 契约 ----
class SingleWriterViolation(PermissionError):
    """违反单一写者：非授权写者尝试写入共享资产。"""


class InvalidConclusionError(ValueError):
    """结论四要素不全（产出子体 / 生效契约版本 / 证据编号 / 执行时刻）。"""


class LabelMissingError(ValueError):
    """试验库样本缺四元标签（材料 / 板厚 / 接头形式 / 设备状态）。"""


class DuplicateRecordError(ValueError):
    """主键重复：共享资产只追加不改写，不允许覆盖。"""


class ContractViolationError(ValueError):
    """契约消息或版本变更违反兼容规则。"""


# ---- 预算 / 权限 / 工具 ----
class BudgetExceeded(WonsorError):
    """预算超限：编排器必须中止并标注降级结果。"""

    def __init__(self, spec_name: str, reason: str, used, limit):
        self.spec_name = spec_name
        self.reason = reason
        self.used = used
        self.limit = limit
        super().__init__(f"预算超限[{spec_name}] {reason}: used={used} limit={limit}")


class PermissionDeniedError(PermissionError):
    """权限分级（L0–L4）拒绝。"""


class ToolPermissionDenied(PermissionDeniedError):
    """工具调用者不在白名单内。"""


class ToolTimeoutError(WonsorError):
    """工具调用超时。"""


class WriteTimeoutError(WonsorError):
    """应用总线写超时（500ms 即失败并回滚）。"""


class BusUnavailableError(WonsorError):
    """总线离线 / 不可用。"""


class VetoError(PermissionError):
    """SA-07 守门否决，不可被上层覆盖。"""


class ApprovalError(WonsorError):
    """G6 授权令牌无效 / 过期 / 越权。"""


class ConclusionOverrideError(WonsorError):
    """SA-06 试图改写 SA-03 的结构化结论。"""


# ---- 记忆库具体异常 ----
class NoProcessCardError(WonsorError):
    """未找到匹配的工艺卡。"""


class NoActiveModelError(WonsorError):
    """模型仓库没有现役版本。"""
