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
    resolve_resource_policy,
    resource_enforcement_from_config,
    resource_limits_from_config,
    ResourcePolicy,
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
ASK_SOURCE = "cli.ask"
EXEC_SOURCE = "cli.exec"
HTTP_EXECUTE_SOURCE = "http.execute"
WORKFLOW_RUNTIME_SOURCE = "workflow.runtime"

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
    "ASK_SOURCE",
    "DELEGATION_SOURCE",
    "EXEC_SOURCE",
    "HTTP_EXECUTE_SOURCE",
    "SPAWN_SOURCE",
    "WORKFLOW_RUNTIME_SOURCE",
    "AgentRuntimeAdmission",
    "delegation_result_contract",
    "execution_result_contract",
    "execute_with_runtime",
    "new_request_id",
    "prepare_delegation",
    "prepare_execution",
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
    resource_policy: ResourcePolicy | None = None


def _status_value(status: Any) -> str:
    """归一化旧状态：优先取 ``.value``，转小写字符串；None 返回空串。"""
    value = getattr(status, "value", None)
    if not isinstance(value, str):
        value = status
    if value is None:
        return ""
    return str(value).strip().lower()


def _resolve_policy_for_config(
    config: Mapping[str, Any] | None,
    default_enforcement: str | None = None,
    manager_config: Mapping[str, Any] | None = None,
) -> ResourcePolicy:
    """从任意形状的 resource config 解析唯一的 ResourcePolicy。

    统一走 ``resolve_resource_policy``（默认 → manager → env → 请求），
    保证各入口的 enforcement / limits 逐字段同源；一次 spawn 只解析这一次。
    """
    cfg: dict[str, Any] = dict(config) if isinstance(config, Mapping) else {}
    manager_cfg = (
        dict(manager_config) if isinstance(manager_config, Mapping) else None
    )
    if default_enforcement is None:
        default_enforcement = default_resource_enforcement()
    if manager_cfg is None:
        manager_cfg = {"resource_enforcement": default_enforcement}
    return resolve_resource_policy(
        request_config=cfg or None,
        manager_config=manager_cfg,
        source="runtime",
    )


def _resource_decision_from_policy(policy: ResourcePolicy) -> ResourceDecision:
    """把已解析的 ResourcePolicy 投影为准入期 ResourceDecision。

    准入阶段仍只有申请值：``verified=None``（尚未执行读回）、
    ``degraded=False``；hard 模式下 ``verified is None`` ⇒
    ``requires_refusal is True``，绝不把 hard 伪装成已验证。
    """
    return ResourceDecision(
        enforcement=policy.enforcement,
        requested=dataclasses.asdict(policy.limits),
        verified=None,
        degraded=False,
        detail="",
    )


def _resource_decision_from_config(
    config: Mapping[str, Any] | None,
    default_enforcement: str | None = None,
    manager_config: Mapping[str, Any] | None = None,
) -> ResourceDecision:
    """从任意形状的 resource config 构造准入期 ResourceDecision（兼容入口）。"""
    return _resource_decision_from_policy(
        _resolve_policy_for_config(config, default_enforcement, manager_config)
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
    manager_config: Mapping[str, Any] | None = None,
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
    policy_decision = PolicyDecision(
        outcome=PolicyOutcome.ALLOW,
        reason="spawn admitted",
        source=src,
    )
    resource_policy = _resolve_policy_for_config(
        config, default_enforcement, manager_config
    )
    resource = _resource_decision_from_policy(resource_policy)
    return AgentRuntimeAdmission(
        request=contract,
        policy=policy_decision,
        resource=resource,
        resource_policy=resource_policy,
    )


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
    manager_config: Mapping[str, Any] | None = None,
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
    resource_policy = _resolve_policy_for_config(
        resource_config, default_enforcement, manager_config
    )
    resource = _resource_decision_from_policy(resource_policy)
    return AgentRuntimeAdmission(
        request=contract,
        policy=policy,
        resource=resource,
        resource_policy=resource_policy,
    )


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
    cpu_max: str = "",
    memory_max: str = "",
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
        stage = failure_stage
        failure_class = (
            RuntimeFailureClass.RESOURCE
            if stage is RuntimeFailureStage.RESOURCE
            else RuntimeFailureClass.EXECUTION
        )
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
            cpu_max=cpu_max,
            memory_max=memory_max,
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
    cpu_max: str = "",
    memory_max: str = "",
    failure_stage: RuntimeFailureStage = RuntimeFailureStage.EXECUTION,
) -> RuntimeResultContract:
    """把 ``DelegationResult`` 收敛成统一结果契约（delegation 路径）。

    失败语义：completed / rejected ⇒ NONE/NONE（rejected 是 DENIED，不是执行
    失败）；budget_exhausted、或调用方显式透传的
    ``failure_stage=RESOURCE``（spawn 明确报告的 hard 资源阶段失败）⇒
    RESOURCE/RESOURCE；其余 failed / crashed / 未知 ⇒ EXECUTION/EXECUTION。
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
    # 失败归类基于读回后的最终资源证据（verified 以入参覆盖为准）
    resource = replace(
        admission.resource,
        verified=verified,
        degraded=degraded,
        detail=detail or admission.resource.detail,
        cpu_max=cpu_max,
        memory_max=memory_max,
    )
    if status_value in (STATUS_COMPLETED, STATUS_REJECTED):
        failure_class = RuntimeFailureClass.NONE
        stage = RuntimeFailureStage.NONE
    elif (
        status_value == STATUS_BUDGET_EXHAUSTED
        or failure_stage is RuntimeFailureStage.RESOURCE
    ):
        # 资源维度失败：预算耗尽，或调用方显式透传 spawn 报告的资源阶段失败
        failure_class = RuntimeFailureClass.RESOURCE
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
        resource=resource,
        failure_class=failure_class,
        failure_stage=stage,
        exit_code=None,
        error=str(getattr(result, "error", "") or ""),
        payload=payload,
    )


# ---------------------------------------------------------------------------
# R1-10c：执行入口（ask / exec / http.execute / workflow.runtime）统一契约
# ---------------------------------------------------------------------------

_EXEC_SOURCE_BY_ENTRY: dict[RuntimeEntry, str] = {
    RuntimeEntry.ASK: ASK_SOURCE,
    RuntimeEntry.EXEC: EXEC_SOURCE,
    RuntimeEntry.HTTP_EXECUTE: HTTP_EXECUTE_SOURCE,
    RuntimeEntry.WORKFLOW_RUNTIME: WORKFLOW_RUNTIME_SOURCE,
}

# 旧 ExecuteResponse.status → RuntimeStatus 的唯一映射（大小写不敏感）。
_EXEC_STATUS_MAP: dict[str, RuntimeStatus] = {
    "allowed": RuntimeStatus.SUCCEEDED,
    "confirmed": RuntimeStatus.SUCCEEDED,
    "success": RuntimeStatus.SUCCEEDED,
    "ok": RuntimeStatus.SUCCEEDED,
    "denied": RuntimeStatus.DENIED,
    "approval_required": RuntimeStatus.DENIED,
    "jit_required": RuntimeStatus.DENIED,
    "error": RuntimeStatus.FAILED,
    "failed": RuntimeStatus.FAILED,
    "timeout": RuntimeStatus.FAILED,
    "stopped": RuntimeStatus.CANCELLED,
    "cancelled": RuntimeStatus.CANCELLED,
}


def prepare_execution(
    request: Any,
    *,
    entry: RuntimeEntry | str,
    request_id: str = "",
    source: str = "",
    source_type: str = "",
    resource_config: Mapping[str, Any] | None = None,
    default_enforcement: str | None = None,
    run_id: str | None = None,
    workflow_id: str | None = None,
    tool_call_id: str | None = None,
    manager_config: Mapping[str, Any] | None = None,
) -> AgentRuntimeAdmission:
    """把 ``ExecuteRequest`` 归一化为执行入口的统一准入证据。

    准入阶段 policy 固定为 UNKNOWN：真正的裁决证据只能来自 ToolGateway
    返回的 ``ExecuteResponse``，由 :func:`execution_result_contract` 回填。
    """
    if not isinstance(entry, RuntimeEntry):
        entry = RuntimeEntry(entry)
    rid = request_id or new_request_id(entry.value.replace(".", "-"))
    src = source or _EXEC_SOURCE_BY_ENTRY.get(entry, entry.value)
    if not source_type:
        raw_source_type = getattr(request, "source_type", "")
        source_type = str(getattr(raw_source_type, "value", raw_source_type) or "unknown")
    tool = getattr(request, "tool", "")
    args = list(getattr(request, "args", None) or [])
    contract = RuntimeRequestContract(
        entry=entry,
        request_id=rid,
        source=src,
        source_type=str(source_type),
        argv=tuple(args),
        cwd=getattr(request, "cwd", None),
        environment=dict(getattr(request, "env", None) or {}),
        agent_id=getattr(request, "agent_id", None),
        run_id=run_id,
        workflow_id=workflow_id,
        tool_call_id=tool_call_id,
        payload={
            "tool": str(getattr(tool, "value", tool) or ""),
            "args": args,
            "timeout_seconds": getattr(request, "timeout_seconds", None),
        },
    )
    policy = PolicyDecision(outcome=PolicyOutcome.UNKNOWN, source=src)
    resource = _resource_decision_from_config(
        resource_config, default_enforcement, manager_config
    )
    return AgentRuntimeAdmission(request=contract, policy=policy, resource=resource)


def _execution_policy(response: Any, *, source: str) -> PolicyDecision:
    """从 ``ExecuteResponse`` 的 status/action/risk/reason 回填最终策略证据。"""
    status = _status_value(getattr(response, "status", None))
    action = _status_value(getattr(response, "action", None))
    risk = _status_value(getattr(response, "risk", None))
    reason = str(getattr(response, "reason", "") or "")
    error = str(getattr(response, "error", "") or "")
    if action == "deny" or status in ("denied", "approval_required", "jit_required"):
        outcome = PolicyOutcome.DENY
    elif action == "confirm" or status == "confirmed":
        outcome = PolicyOutcome.CONFIRM
    elif action == "auto" or status in ("allowed", "success", "ok"):
        outcome = PolicyOutcome.ALLOW
    else:
        outcome = PolicyOutcome.UNKNOWN
    return PolicyDecision(
        outcome=outcome,
        risk=risk,
        action=action,
        reason=reason or error,
        source=source,
    )


def execution_result_contract(
    admission: AgentRuntimeAdmission,
    response: Any,
    *,
    verified: bool | None = None,
    degraded: bool = False,
    detail: str = "",
    cpu_max: str = "",
    memory_max: str = "",
) -> RuntimeResultContract:
    """把 ``ExecuteResponse`` 收敛成统一结果契约（执行入口路径）。

    失败语义：succeeded / denied / cancelled ⇒ NONE/NONE；其余（含未知状态）
    ⇒ EXECUTION/EXECUTION，未知状态绝不伪装成成功。
    """
    request = admission.request
    status_value = _status_value(getattr(response, "status", None))
    status = _EXEC_STATUS_MAP.get(status_value, RuntimeStatus.UNKNOWN)
    policy = _execution_policy(response, source=admission.policy.source)
    if status in (
        RuntimeStatus.SUCCEEDED,
        RuntimeStatus.DENIED,
        RuntimeStatus.CANCELLED,
    ):
        failure_class = RuntimeFailureClass.NONE
        stage = RuntimeFailureStage.NONE
    else:
        failure_class = RuntimeFailureClass.EXECUTION
        stage = RuntimeFailureStage.EXECUTION
    payload: dict[str, Any] = {
        "tool": request.payload.get("tool", ""),
        "status": status_value,
        "risk": policy.risk,
        "action": policy.action,
        "reason": policy.reason,
    }
    execution_id = str(getattr(response, "execution_id", "") or "")
    if execution_id:
        payload["execution_id"] = execution_id
    return RuntimeResultContract(
        entry=request.entry,
        request_id=request.request_id,
        status=status,
        run_id=request.run_id,
        agent_id=request.agent_id,
        workflow_id=request.workflow_id,
        tool_call_id=request.tool_call_id,
        policy=policy,
        sandbox=sandbox_state_from_launch(response, detail=detail),
        resource=replace(
            admission.resource,
            verified=verified,
            degraded=degraded,
            detail=detail or admission.resource.detail,
            cpu_max=cpu_max,
            memory_max=memory_max,
        ),
        failure_class=failure_class,
        failure_stage=stage,
        exit_code=getattr(response, "exit_code", None),
        error=str(getattr(response, "error", "") or ""),
        payload=payload,
    )


def _denied_execution_response(message: str) -> Any:
    """hard 资源策略拿不到读回证据时，构造一个未执行即拒绝的 ExecuteResponse。"""
    from .models import ExecuteResponse

    return ExecuteResponse(
        status="denied",
        exit_code=-1,
        error=message,
        reason=message,
    )


async def execute_with_runtime(
    gateway: Any,
    request: Any,
    *,
    entry: RuntimeEntry | str,
    request_id: str = "",
    source: str = "",
    source_type: str = "",
    resource_config: Mapping[str, Any] | None = None,
    default_enforcement: str | None = None,
    run_id: str | None = None,
    workflow_id: str | None = None,
    tool_call_id: str | None = None,
) -> Any:
    """四个执行入口共用的唯一包装器。

    - 正常路径：``admission → gateway.execute(request) → result contract →
      response.model_copy(update={"runtime": contract})``；
    - hard 且 verified 不为 True：**不调用 gateway**，返回 denied 的
      ``ExecuteResponse``，并在 runtime 中保留 ``requires_refusal=True``。
    """
    admission = prepare_execution(
        request,
        entry=entry,
        request_id=request_id,
        source=source,
        source_type=source_type,
        resource_config=resource_config,
        default_enforcement=default_enforcement,
        run_id=run_id,
        workflow_id=workflow_id,
        tool_call_id=tool_call_id,
    )
    if admission.resource.requires_refusal:
        response = _denied_execution_response("resource limits cannot be verified")
    else:
        response = await gateway.execute(request)
    contract = execution_result_contract(admission, response)
    if hasattr(response, "model_copy"):
        return response.model_copy(update={"runtime": contract})
    return response
