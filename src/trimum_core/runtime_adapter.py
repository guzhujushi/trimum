"""R1-10b 第一片：AgentManager.spawn / delegation.run_agent 的请求归一化与结果契约适配层。

纯适配层，本片**不接线**：

- 直接复用 R1-10a 冻结的最小请求 / 结果契约（:mod:`trimum_core.runtime_contract`），
  把两条入口路径的请求归一化（request_id / source / payload）、policy / sandbox /
  resource 证据与结果 schema 收敛到同一套口径；
- 不修改 ``agent_manager`` / ``delegation`` / ``models`` / ``agent_launcher``，
  不接任何执行链、不接 Tool Gateway、不改 sandbox / policy / audit 语义；
  下一片才让两条路径调用本适配层。

资源证据口径复用 :mod:`trimum_core.resource_controller` 的
``resource_limits_from_config`` / ``resource_enforcement_from_config`` /
``default_resource_enforcement``；delegation 状态常量的取值在本层内联
（不反向依赖 :mod:`trimum_core.delegation`），由测试对照真值守卫。
"""

from __future__ import annotations

import copy
import dataclasses
import uuid
from dataclasses import dataclass, replace
from typing import Any, Mapping

from .resource_controller import (
    default_resource_enforcement,
    resource_enforcement_from_config,
    resource_limits_from_config,
)
from .runtime_contract import (
    PolicyDecision,
    PolicyOutcome,
    ResourceDecision,
    RuntimeEntry,
    RuntimeFailureClass,
    RuntimeFailureStage,
    RuntimeRequestContract,
    RuntimeResultContract,
    RuntimeStatus,
    SandboxState,
)

SPAWN_SOURCE = "agent_manager.spawn"
DELEGATION_SOURCE = "delegation.delegate"

# delegation 状态常量在本层内联：适配层不得反向依赖 delegation（接线后会成环）。
# 取值必须与 :mod:`trimum_core.delegation` 一致；tests/test_runtime_adapter.py
# 直接拿 delegation 的真值做对照，漂移即变红。
PLAN_READY = "ready"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CRASHED = "crashed"
STATUS_REJECTED = "rejected"
STATUS_BUDGET_EXHAUSTED = "budget_exhausted"

__all__ = [
    "DELEGATION_SOURCE",
    "SPAWN_SOURCE",
    "AgentRuntimeAdmission",
    "delegation_result_contract",
    "new_request_id",
    "prepare_delegation",
    "prepare_spawn",
    "sandbox_state_from_launch",
    "spawn_result_contract",
]

# sandbox 取值表示「未强制隔离」（不计入 enforcing=True）
_NO_ENFORCEMENT_SANDBOXES = {"off", "unsupported"}

# 旧状态 → RuntimeStatus 的唯一映射（大小写不敏感，先归一化再查表）
_SPAWN_STATUS_MAP: dict[str, RuntimeStatus] = {
    "initialized": RuntimeStatus.RUNNING,
    "running": RuntimeStatus.RUNNING,
    "waiting_tool": RuntimeStatus.RUNNING,
    "completed": RuntimeStatus.SUCCEEDED,
    "failed": RuntimeStatus.FAILED,
    "stopped": RuntimeStatus.CANCELLED,
}

_DELEGATION_STATUS_MAP: dict[str, RuntimeStatus] = {
    STATUS_COMPLETED: RuntimeStatus.SUCCEEDED,
    STATUS_FAILED: RuntimeStatus.FAILED,
    STATUS_CRASHED: RuntimeStatus.FAILED,
    STATUS_REJECTED: RuntimeStatus.DENIED,
    STATUS_BUDGET_EXHAUSTED: RuntimeStatus.FAILED,
}


def new_request_id(prefix: str) -> str:
    """生成带前缀的全局唯一 request_id（``<prefix>-<uuid hex 16>``）。"""
    tag = str(prefix or "").strip().lower() or "req"
    return f"{tag}-{uuid.uuid4().hex[:16]}"


@dataclass(frozen=True)
class AgentRuntimeAdmission:
    """两条入口路径准入后的统一证据：请求契约 + policy + resource。"""

    request: RuntimeRequestContract
    policy: PolicyDecision
    resource: ResourceDecision


def _status_value(status: Any) -> str:
    """归一化旧状态：优先取 ``.value``，转小写字符串；None 返回空串。"""
    value = getattr(status, "value", None)
    if not isinstance(value, str):
        value = status
    if value is None:
        return ""
    return str(value).strip().lower()


def _resource_decision_from_config(
    config: Mapping[str, Any] | None,
    default_enforcement: str | None = None,
) -> ResourceDecision:
    """从任意形状的 resource config 构造准入期 ResourceDecision。

    准入阶段只给「申请值」证据：``verified=None``（尚未执行读回）、
    ``degraded=False``。hard 模式下 ``verified is None`` ⇒
    ``requires_refusal is True``，绝不把 hard 伪装成已验证。
    """
    cfg: dict[str, Any] = dict(config) if config else {}
    if default_enforcement is None:
        default_enforcement = default_resource_enforcement()
    enforcement = resource_enforcement_from_config(
        cfg, default=default_enforcement
    )
    requested = dataclasses.asdict(resource_limits_from_config(cfg))
    return ResourceDecision(
        enforcement=enforcement,
        requested=requested,
        verified=None,
        degraded=False,
        detail="",
    )


def prepare_spawn(
    request: Any,
    *,
    request_id: str = "",
    source: str = SPAWN_SOURCE,
    source_type: str = "agent",
    default_enforcement: str | None = None,
    run_id: str | None = None,
    workflow_id: str | None = None,
) -> AgentRuntimeAdmission:
    """把 ``AgentManager.spawn`` 的 ``SpawnRequest`` 归一化为统一准入证据。"""
    rid = request_id if request_id else new_request_id("spawn")
    src = source or SPAWN_SOURCE
    config = getattr(request, "config", None)
    payload: dict[str, Any] = {
        "agent_type": getattr(request, "agent_type", "") or "",
        "config": copy.deepcopy(dict(config)) if isinstance(config, dict) else {},
    }
    contract = RuntimeRequestContract(
        entry=RuntimeEntry.AGENT_MANAGER_SPAWN,
        request_id=rid,
        source=src,
        source_type=source_type,
        agent_id=getattr(request, "agent_id", None),
        run_id=run_id,
        workflow_id=workflow_id,
        payload=payload,
    )
    policy = PolicyDecision(
        outcome=PolicyOutcome.ALLOW,
        reason="spawn admitted",
        source=src,
    )
    resource = _resource_decision_from_config(config, default_enforcement)
    return AgentRuntimeAdmission(request=contract, policy=policy, resource=resource)


def prepare_delegation(
    plan: Any,
    *,
    resource_config: Mapping[str, Any] | None = None,
    request_id: str = "",
    source: str = DELEGATION_SOURCE,
    source_type: str = "agent",
    default_enforcement: str | None = None,
    run_id: str | None = None,
    workflow_id: str | None = None,
) -> AgentRuntimeAdmission:
    """把 ``delegation.run_agent`` 的 ``DelegationPlan`` 归一化为统一准入证据。

    ``status==PLAN_READY`` ⇒ 准入（ALLOW）；其他状态 ⇒ DENY（reason 原样带出）。
    ``resource_config=None`` 等价于空 config：走默认值，不抛异常。
    """
    task_id = getattr(plan, "task_id", "") or ""
    rid = request_id or (task_id if task_id else new_request_id("delegation"))
    src = source or DELEGATION_SOURCE
    budget = getattr(plan, "budget", None)
    budget_payload: dict[str, Any] = {}
    if budget is not None:
        budget_payload = {
            "steps": getattr(budget, "steps", None),
            "tokens": getattr(budget, "tokens", None),
        }
    payload: dict[str, Any] = {
        "task_id": task_id,
        "agent_type": getattr(plan, "agent_type", "") or "",
        "task": getattr(plan, "task", "") or "",
        "capabilities": copy.deepcopy(getattr(plan, "capabilities", None) or {}),
        "budget": budget_payload,
    }
    contract = RuntimeRequestContract(
        entry=RuntimeEntry.DELEGATION_RUN_AGENT,
        request_id=rid,
        source=src,
        source_type=source_type,
        agent_id=getattr(plan, "agent_id", None),
        run_id=run_id,
        workflow_id=workflow_id,
        payload=payload,
    )
    if _status_value(getattr(plan, "status", None)) == PLAN_READY:
        policy = PolicyDecision(
            outcome=PolicyOutcome.ALLOW,
            reason="delegation admitted",
            source=src,
        )
    else:
        policy = PolicyDecision(
            outcome=PolicyOutcome.DENY,
            reason=str(getattr(plan, "reason", "") or ""),
            source=src,
        )
    resource = _resource_decision_from_config(resource_config, default_enforcement)
    return AgentRuntimeAdmission(request=contract, policy=policy, resource=resource)


def sandbox_state_from_launch(launch: Any, *, detail: str = "") -> SandboxState:
    """从 launch 返回体提取 sandbox / seccomp 证据；``launch=None`` 时全部未知。"""
    if launch is None:
        return SandboxState(detail=detail)
    sandbox = str(getattr(launch, "sandbox", "") or "")
    seccomp = str(getattr(launch, "seccomp", "") or "")
    if not sandbox:
        enforcing: bool | None = None
    else:
        enforcing = (
            sandbox not in _NO_ENFORCEMENT_SANDBOXES
            and not sandbox.endswith("_failed")
        )
    if not detail:
        detail = str(getattr(launch, "error", "") or "")
    return SandboxState(
        sandbox=sandbox, seccomp=seccomp, enforcing=enforcing, detail=detail
    )


def spawn_result_contract(
    admission: AgentRuntimeAdmission,
    response: Any,
    *,
    launch: Any = None,
    verified: bool | None = None,
    degraded: bool = False,
    detail: str = "",
    failure_stage: RuntimeFailureStage = RuntimeFailureStage.EXECUTION,
) -> RuntimeResultContract:
    """把 ``SpawnResponse`` 收敛成统一结果契约（spawn 路径）。"""
    request = admission.request
    status = _SPAWN_STATUS_MAP.get(
        _status_value(getattr(response, "status", None)),
        RuntimeStatus.UNKNOWN,
    )
    message = str(getattr(response, "message", "") or "")
    if status is RuntimeStatus.FAILED:
        failure_class = RuntimeFailureClass.EXECUTION
        stage = failure_stage
    else:
        failure_class = RuntimeFailureClass.NONE
        stage = RuntimeFailureStage.NONE
    return RuntimeResultContract(
        entry=request.entry,
        request_id=request.request_id,
        status=status,
        run_id=request.run_id,
        agent_id=request.agent_id,
        workflow_id=request.workflow_id,
        tool_call_id=request.tool_call_id,
        policy=admission.policy,
        sandbox=sandbox_state_from_launch(launch, detail=detail),
        resource=replace(
            admission.resource,
            verified=verified,
            degraded=degraded,
            detail=detail or admission.resource.detail,
        ),
        failure_class=failure_class,
        failure_stage=stage,
        exit_code=None,
        error=message,
        payload={
            "agent_type": request.payload.get("agent_type", ""),
            "message": message,
        },
    )


def delegation_result_contract(
    admission: AgentRuntimeAdmission,
    result: Any,
    *,
    launch: Any = None,
    verified: bool | None = None,
    degraded: bool = False,
    detail: str = "",
) -> RuntimeResultContract:
    """把 ``DelegationResult`` 收敛成统一结果契约（delegation 路径）。

    失败语义：completed / rejected ⇒ NONE/NONE（rejected 是 DENIED，不是执行
    失败）；failed / crashed / 未知 ⇒ EXECUTION/EXECUTION；
    budget_exhausted ⇒ EXECUTION/RESOURCE。
    """
    request = admission.request
    status_value = _status_value(getattr(result, "status", None))
    status = _DELEGATION_STATUS_MAP.get(status_value, RuntimeStatus.UNKNOWN)
    if status_value == STATUS_REJECTED:
        policy = PolicyDecision(
            outcome=PolicyOutcome.DENY,
            reason=str(getattr(result, "reason", "") or ""),
            source=admission.policy.source,
        )
    else:
        policy = admission.policy
    if status_value in (STATUS_COMPLETED, STATUS_REJECTED):
        failure_class = RuntimeFailureClass.NONE
        stage = RuntimeFailureStage.NONE
    elif status_value == STATUS_BUDGET_EXHAUSTED:
        failure_class = RuntimeFailureClass.EXECUTION
        stage = RuntimeFailureStage.RESOURCE
    else:
        failure_class = RuntimeFailureClass.EXECUTION
        stage = RuntimeFailureStage.EXECUTION
    payload: dict[str, Any] = {
        "task_id": getattr(result, "task_id", "") or request.payload.get("task_id", ""),
        "agent_type": (
            getattr(result, "agent_type", "") or request.payload.get("agent_type", "")
        ),
        "status": status_value,
        "reason": str(getattr(result, "reason", "") or ""),
    }
    events = getattr(result, "events", None)
    if events is not None:
        payload["events"] = list(events)
    audit = getattr(result, "audit", None)
    if audit is not None:
        payload["audit"] = dict(audit)
    return RuntimeResultContract(
        entry=request.entry,
        request_id=request.request_id,
        status=status,
        run_id=request.run_id,
        agent_id=request.agent_id,
        workflow_id=request.workflow_id,
        tool_call_id=request.tool_call_id,
        policy=policy,
        sandbox=sandbox_state_from_launch(launch, detail=detail),
        resource=replace(
            admission.resource,
            verified=verified,
            degraded=degraded,
            detail=detail or admission.resource.detail,
        ),
        failure_class=failure_class,
        failure_stage=stage,
        exit_code=None,
        error=str(getattr(result, "error", "") or ""),
        payload=payload,
    )
