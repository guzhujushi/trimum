"""RuntimeKernel 最小请求/结果公共字段契约（R1-10a 冻结）。

纯数据模块：不 import 任何执行模块，不读写文件 / 环境变量 / 网络 / 进程。
只定义数据形状与构造期不变式；不接入任何调用链、不接 Tool Gateway、
不改 sandbox / policy / audit 语义。R1-10b / R1-10c 才做适配。
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

RUNTIME_CONTRACT_SCHEMA = "trimum.runtime/v1"

_RESOURCE_ENFORCEMENTS = ("hard", "soft", "unknown")


class RuntimeEntry(str, Enum):
    """六个兼容入口的标识。"""

    ASK = "ask"
    EXEC = "exec"
    HTTP_EXECUTE = "http.execute"
    AGENT_MANAGER_SPAWN = "agent_manager.spawn"
    DELEGATION_RUN_AGENT = "delegation.run_agent"
    WORKFLOW_RUNTIME = "workflow.runtime"


class PolicyOutcome(str, Enum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    DENY = "deny"
    NOT_APPLICABLE = "not_applicable"
    UNKNOWN = "unknown"


class RuntimeStatus(str, Enum):
    UNKNOWN = "unknown"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DENIED = "denied"
    CANCELLED = "cancelled"


class RuntimeFailureClass(str, Enum):
    NONE = "none"
    EXECUTION = "execution"
    OBSERVABILITY = "observability"
    SECURITY_AUDIT = "security_audit"
    RESOURCE = "resource"


class RuntimeFailureStage(str, Enum):
    NONE = "none"
    REQUEST = "request"
    POLICY = "policy"
    SANDBOX = "sandbox"
    RESOURCE = "resource"
    EXECUTION = "execution"
    OBSERVATION = "observation"
    AUDIT = "audit"


def _coerce_enum(enum_cls, value, field_name):
    """把枚举成员或其字符串值归一化为枚举成员；非法值抛 ValueError。"""
    if isinstance(value, enum_cls):
        return value
    if isinstance(value, str):
        try:
            return enum_cls(value)
        except ValueError as exc:
            valid = [member.value for member in enum_cls]
            raise ValueError(
                f"invalid {field_name}: {value!r}; expected one of {valid}"
            ) from exc
    raise ValueError(
        f"invalid {field_name}: {value!r}; expected a {enum_cls.__name__} "
        "member or its string value"
    )


@dataclass(frozen=True)
class PolicyDecision:
    """策略裁决的最小证据字段。"""

    outcome: PolicyOutcome = PolicyOutcome.UNKNOWN
    risk: str = ""
    action: str = ""
    reason: str = ""
    source: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "outcome", _coerce_enum(PolicyOutcome, self.outcome, "outcome")
        )


@dataclass(frozen=True)
class SandboxState:
    """沙箱 / seccomp 证据字段。"""

    sandbox: str = ""
    seccomp: str = ""
    enforcing: bool | None = None
    detail: str = ""


@dataclass(frozen=True)
class ResourceDecision:
    """资源策略裁决证据字段。"""

    enforcement: str = "unknown"
    requested: Mapping[str, Any] | None = None
    cpu_max: str = ""
    memory_max: str = ""
    verified: bool | None = None
    degraded: bool = False
    detail: str = ""

    def __post_init__(self) -> None:
        enforcement = self.enforcement
        if not isinstance(enforcement, str):
            raise ValueError(
                f"invalid enforcement: {enforcement!r}; expected one of "
                f"{list(_RESOURCE_ENFORCEMENTS)}"
            )
        enforcement = enforcement.lower()
        if enforcement not in _RESOURCE_ENFORCEMENTS:
            raise ValueError(
                f"invalid enforcement: {enforcement!r}; expected one of "
                f"{list(_RESOURCE_ENFORCEMENTS)}"
            )
        object.__setattr__(self, "enforcement", enforcement)
        if enforcement == "hard" and self.degraded:
            raise ValueError(
                "ResourceDecision(enforcement='hard', degraded=True) is invalid; "
                "hard enforcement cannot be degraded"
            )

    @property
    def requires_refusal(self) -> bool:
        """当且仅当 enforcement == 'hard' 且 verified 不是 True（None/False 均拒绝）时为 True。"""
        return self.enforcement == "hard" and self.verified is not True


@dataclass(frozen=True)
class RuntimeRequestContract:
    """RuntimeKernel 公共请求契约（六个入口共用最小字段）。"""

    entry: RuntimeEntry
    request_id: str
    source: str
    source_type: str = "unknown"
    argv: tuple[str, ...] = ()
    cwd: str | None = None
    environment: Mapping[str, str] = field(default_factory=dict)
    limits: Mapping[str, Any] = field(default_factory=dict)
    run_id: str | None = None
    agent_id: str | None = None
    workflow_id: str | None = None
    tool_call_id: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "entry", _coerce_enum(RuntimeEntry, self.entry, "entry")
        )
        if not isinstance(self.request_id, str) or not self.request_id.strip():
            raise ValueError(
                "request_id must be a non-empty, non-whitespace string"
            )
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError(
                "source must be a non-empty, non-whitespace string"
            )
        if isinstance(self.argv, list):
            object.__setattr__(self, "argv", tuple(self.argv))


@dataclass(frozen=True)
class RuntimeResultContract:
    """RuntimeKernel 公共结果契约（六个入口共用最小字段）。"""

    entry: RuntimeEntry
    request_id: str
    status: RuntimeStatus = RuntimeStatus.UNKNOWN
    run_id: str | None = None
    agent_id: str | None = None
    workflow_id: str | None = None
    tool_call_id: str | None = None
    policy: PolicyDecision = field(default_factory=PolicyDecision)
    sandbox: SandboxState = field(default_factory=SandboxState)
    resource: ResourceDecision = field(default_factory=ResourceDecision)
    failure_class: RuntimeFailureClass = RuntimeFailureClass.NONE
    failure_stage: RuntimeFailureStage = RuntimeFailureStage.NONE
    exit_code: int | None = None
    error: str = ""
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "entry", _coerce_enum(RuntimeEntry, self.entry, "entry")
        )
        object.__setattr__(
            self, "status", _coerce_enum(RuntimeStatus, self.status, "status")
        )
        object.__setattr__(
            self,
            "failure_class",
            _coerce_enum(RuntimeFailureClass, self.failure_class, "failure_class"),
        )
        object.__setattr__(
            self,
            "failure_stage",
            _coerce_enum(RuntimeFailureStage, self.failure_stage, "failure_stage"),
        )
        if not isinstance(self.request_id, str) or not self.request_id.strip():
            raise ValueError(
                "request_id must be a non-empty, non-whitespace string"
            )
        class_is_none = self.failure_class is RuntimeFailureClass.NONE
        stage_is_none = self.failure_stage is RuntimeFailureStage.NONE
        if class_is_none != stage_is_none:
            raise ValueError(
                "failure_class and failure_stage must both be NONE or both non-NONE"
            )
        if (
            self.status is RuntimeStatus.SUCCEEDED
            and self.failure_class
            in (
                RuntimeFailureClass.EXECUTION,
                RuntimeFailureClass.RESOURCE,
                RuntimeFailureClass.SECURITY_AUDIT,
            )
        ):
            raise ValueError(
                "status=succeeded cannot carry EXECUTION, RESOURCE or "
                "SECURITY_AUDIT "
                "failure_class"
            )

    @property
    def blocks_success(self) -> bool:
        """EXECUTION / RESOURCE / SECURITY_AUDIT 阻断成功；NONE / OBSERVABILITY 不阻断。"""
        return self.failure_class in (
            RuntimeFailureClass.EXECUTION,
            RuntimeFailureClass.RESOURCE,
            RuntimeFailureClass.SECURITY_AUDIT,
        )
