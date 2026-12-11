"""R1-10b 第一片验收：runtime_adapter 纯适配层（不接线）。

只验证「两条路径同一口径」：request 归一化、policy / sandbox / resource 证据、
结果 schema。不跑执行链、不碰 agent_manager / delegation 的编排逻辑。
"""

from __future__ import annotations

import copy
import os
import sys
from dataclasses import asdict
from typing import Any

import pytest

_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from trimum_core import runtime_adapter as ra
from trimum_core.delegation import PLAN_READY
from trimum_core.resource_controller import (
    ResourceLimits,
    resource_limits_from_config,
)
from trimum_core.runtime_contract import (
    PolicyDecision,
    PolicyOutcome,
    RuntimeEntry,
    RuntimeFailureClass,
    RuntimeFailureStage,
    RuntimeResultContract,
    RuntimeStatus,
    SandboxState,
)

SHARED_RESOURCE_CONFIG = {
    "resource_enforcement": "soft",
    "resource_limits": {"max_cpu_percent": 150.0, "max_memory_mb": 1024.0},
}


class FakeRequest:
    def __init__(self, agent_type: str = "coder", agent_id: str | None = None,
                 config: dict[str, Any] | None = None):
        self.agent_type = agent_type
        self.agent_id = agent_id
        self.config = config if config is not None else {}


class FakeResponse:
    def __init__(self, status: Any = "completed", message: str = "",
                 agent_id: str = "a-1"):
        self.status = status
        self.message = message
        self.agent_id = agent_id


class FakePlan:
    def __init__(self, task_id: str = "task-1", status: str = PLAN_READY,
                 agent_id: str | None = "coder-1", agent_type: str = "coder",
                 task: str = "do the thing", capabilities: dict | None = None,
                 budget: Any = None, reason: str = ""):
        self.task_id = task_id
        self.agent_id = agent_id
        self.agent_type = agent_type
        self.task = task
        self.capabilities = capabilities if capabilities is not None else {}
        self.budget = budget
        self.status = status
        self.reason = reason


class FakeBudget:
    def __init__(self, steps: int = 10, tokens: int = 5000):
        self.steps = steps
        self.tokens = tokens


class FakeLaunch:
    def __init__(self, sandbox: str = "", seccomp: str = "", error: str = ""):
        self.sandbox = sandbox
        self.seccomp = seccomp
        self.error = error


class FakeDelegationResult:
    def __init__(self, status: str = "completed", task_id: str = "task-1",
                 agent_id: str = "coder-1", agent_type: str = "coder",
                 error: str = "", reason: str = "", events: tuple | None = None,
                 audit: dict | None = None):
        self.status = status
        self.task_id = task_id
        self.agent_id = agent_id
        self.agent_type = agent_type
        self.error = error
        self.reason = reason
        self.events = events
        self.audit = audit


# ---- 两条路径等价性 -------------------------------------------------------

def test_two_paths_same_request_id_and_resource_evidence():
    spawn = ra.prepare_spawn(FakeRequest(config=copy.deepcopy(SHARED_RESOURCE_CONFIG)),
                             request_id="req-1")
    delegation = ra.prepare_delegation(FakePlan(task_id="task-1"),
                                       resource_config=copy.deepcopy(SHARED_RESOURCE_CONFIG),
                                       request_id="req-1")
    assert spawn.request.request_id == delegation.request.request_id == "req-1"
    assert spawn.policy.outcome is PolicyOutcome.ALLOW
    assert delegation.policy.outcome is PolicyOutcome.ALLOW
    assert spawn.resource.enforcement == delegation.resource.enforcement == "soft"
    assert spawn.resource.requested == delegation.resource.requested
    assert spawn.request.entry is RuntimeEntry.AGENT_MANAGER_SPAWN
    assert delegation.request.entry is RuntimeEntry.DELEGATION_RUN_AGENT


def test_two_paths_same_launch_sandbox_state():
    launch = FakeLaunch(sandbox="landlock", seccomp="strict")
    spawn = ra.spawn_result_contract(
        ra.prepare_spawn(FakeRequest(config=copy.deepcopy(SHARED_RESOURCE_CONFIG)),
                         request_id="req-1"),
        FakeResponse(status="completed"), launch=launch)
    delegation = ra.delegation_result_contract(
        ra.prepare_delegation(FakePlan(),
                              resource_config=copy.deepcopy(SHARED_RESOURCE_CONFIG),
                              request_id="req-1"),
        FakeDelegationResult(status="completed"), launch=launch)
    assert ra.sandbox_state_from_launch(launch) == SandboxState(
        sandbox="landlock", seccomp="strict", enforcing=True, detail="")
    assert spawn.sandbox == delegation.sandbox
    assert spawn.sandbox.enforcing is True


# ---- request_id / source 归一化 -------------------------------------------

def test_prepare_spawn_generates_request_id_when_omitted():
    admission = ra.prepare_spawn(FakeRequest())
    assert admission.request.request_id
    assert admission.request.source == ra.SPAWN_SOURCE
    assert admission.request.source_type == "agent"
    assert admission.request.entry is RuntimeEntry.AGENT_MANAGER_SPAWN


def test_prepare_delegation_defaults_request_id_to_task_id():
    admission = ra.prepare_delegation(FakePlan(task_id="task-42"))
    assert admission.request.request_id == "task-42"
    assert admission.request.source == ra.DELEGATION_SOURCE
    assert admission.request.entry is RuntimeEntry.DELEGATION_RUN_AGENT


def test_prepare_spawn_explicit_request_id_and_source_honored():
    admission = ra.prepare_spawn(FakeRequest(), request_id="explicit-1",
                                 source="custom.src")
    assert admission.request.request_id == "explicit-1"
    assert admission.request.source == "custom.src"
    assert admission.policy.source == "custom.src"


def test_prepare_spawn_payload_deep_copies_config():
    config = {"resource_limits": {"max_cpu_percent": 42.0}, "nested": {"a": 1}}
    admission = ra.prepare_spawn(FakeRequest(config=config))
    payload_config = admission.request.payload["config"]
    assert admission.request.payload["agent_type"] == "coder"
    payload_config["nested"]["a"] = 999
    config["nested"]["a"] = 1
    assert payload_config["resource_limits"]["max_cpu_percent"] == 42.0
    assert admission.request.agent_id is None


def test_prepare_delegation_payload_shape():
    plan = FakePlan(task_id="t-9", capabilities={"tools": ["exec"]},
                    budget=FakeBudget(steps=7, tokens=123))
    admission = ra.prepare_delegation(plan)
    payload = admission.request.payload
    assert payload["task_id"] == "t-9"
    assert payload["agent_type"] == "coder"
    assert payload["task"] == "do the thing"
    assert payload["capabilities"] == {"tools": ["exec"]}
    assert payload["budget"] == {"steps": 7, "tokens": 123}
    assert admission.request.agent_id == "coder-1"
    plan_no_budget = FakePlan(task_id="t-10", budget=None)
    assert ra.prepare_delegation(plan_no_budget).request.payload["budget"] == {}


# ---- policy 准入 -----------------------------------------------------------

def test_prepare_delegation_ready_admits():
    admission = ra.prepare_delegation(FakePlan(status=PLAN_READY))
    assert admission.policy.outcome is PolicyOutcome.ALLOW
    assert admission.policy.reason == "delegation admitted"
    assert admission.policy.source == ra.DELEGATION_SOURCE


def test_prepare_delegation_rejected_denies():
    admission = ra.prepare_delegation(
        FakePlan(status="rejected", reason="tool_not_permitted:root"))
    assert admission.policy.outcome is PolicyOutcome.DENY
    assert admission.policy.reason == "tool_not_permitted:root"


def test_prepare_delegation_without_resource_config_uses_defaults():
    admission = ra.prepare_delegation(FakePlan())
    assert admission.resource.enforcement in ("hard", "soft")
    assert admission.resource.requested == asdict(
        resource_limits_from_config({}))
    assert admission.resource.requested == asdict(ResourceLimits())
    assert admission.resource.verified is None
    assert admission.resource.degraded is False


# ---- delegation 结果语义 ---------------------------------------------------

def _delegation_admission(status: str = PLAN_READY, **plan_kw):
    return ra.prepare_delegation(
        FakePlan(status=status, **plan_kw),
        resource_config=copy.deepcopy(SHARED_RESOURCE_CONFIG),
        request_id="req-1")


def test_delegation_result_rejected_denied_no_failure():
    admission = _delegation_admission(status="rejected", reason="capability_empty")
    result = ra.delegation_result_contract(
        admission, FakeDelegationResult(status="rejected", reason="capability_empty"))
    assert result.status is RuntimeStatus.DENIED
    assert result.policy.outcome is PolicyOutcome.DENY
    assert result.policy.reason == "capability_empty"
    assert result.failure_class is RuntimeFailureClass.NONE
    assert result.failure_stage is RuntimeFailureStage.NONE


def test_delegation_result_failed_execution():
    result = ra.delegation_result_contract(
        _delegation_admission(),
        FakeDelegationResult(status="failed", error="boom"))
    assert result.status is RuntimeStatus.FAILED
    assert result.failure_class is RuntimeFailureClass.EXECUTION
    assert result.failure_stage is RuntimeFailureStage.EXECUTION
    assert result.error == "boom"


def test_delegation_result_crashed_execution():
    result = ra.delegation_result_contract(
        _delegation_admission(), FakeDelegationResult(status="crashed"))
    assert result.status is RuntimeStatus.FAILED
    assert result.failure_class is RuntimeFailureClass.EXECUTION
    assert result.failure_stage is RuntimeFailureStage.EXECUTION


def test_delegation_result_budget_exhausted_resource_stage():
    result = ra.delegation_result_contract(
        _delegation_admission(),
        FakeDelegationResult(status="budget_exhausted", error="budget"))
    assert result.status is RuntimeStatus.FAILED
    assert result.failure_class is RuntimeFailureClass.RESOURCE
    assert result.failure_stage is RuntimeFailureStage.RESOURCE


def test_delegation_result_explicit_resource_stage():
    # 调用方显式透传 spawn 报告的失败阶段 ⇒ 升格 RESOURCE/RESOURCE
    result = ra.delegation_result_contract(
        _delegation_admission(),
        FakeDelegationResult(status="failed", error="hard gate refused"),
        failure_stage=RuntimeFailureStage.RESOURCE)
    assert result.status is RuntimeStatus.FAILED
    assert result.failure_class is RuntimeFailureClass.RESOURCE
    assert result.failure_stage is RuntimeFailureStage.RESOURCE


def test_delegation_result_requires_refusal_without_stage_stays_execution():
    # hard 下 requires_refusal 为真但调用方未透传 failure_stage ⇒ 不再升格，按 EXECUTION
    admission = ra.prepare_delegation(
        FakePlan(),
        resource_config={"resource_enforcement": "hard"},
        request_id="req-1")
    assert admission.resource.requires_refusal is True
    result = ra.delegation_result_contract(
        admission, FakeDelegationResult(status="failed", error="boom"))
    assert result.status is RuntimeStatus.FAILED
    assert result.failure_class is RuntimeFailureClass.EXECUTION
    assert result.failure_stage is RuntimeFailureStage.EXECUTION


def test_delegation_result_completed_succeeded():
    result = ra.delegation_result_contract(
        _delegation_admission(), FakeDelegationResult(status="completed"))
    assert result.status is RuntimeStatus.SUCCEEDED
    assert result.failure_class is RuntimeFailureClass.NONE
    assert result.failure_stage is RuntimeFailureStage.NONE
    assert result.policy.outcome is PolicyOutcome.ALLOW


def test_delegation_result_unknown_status():
    result = ra.delegation_result_contract(
        _delegation_admission(), FakeDelegationResult(status="weird-state"))
    assert result.status is RuntimeStatus.UNKNOWN
    assert result.failure_class is RuntimeFailureClass.EXECUTION
    assert result.failure_stage is RuntimeFailureStage.EXECUTION


def test_delegation_result_payload_shape():
    result = ra.delegation_result_contract(
        _delegation_admission(),
        FakeDelegationResult(status="completed", task_id="t-77",
                             events=("task.assigned", "task.completed"),
                             audit={"steps": 3}))
    assert result.payload["task_id"] == "t-77"
    assert result.payload["agent_type"] == "coder"
    assert result.payload["status"] == "completed"
    assert result.payload["reason"] == ""
    assert result.payload["events"] == ["task.assigned", "task.completed"]
    assert isinstance(result.payload["events"], list)
    assert result.payload["audit"] == {"steps": 3}
    assert isinstance(result.payload["audit"], dict)
    bare = ra.delegation_result_contract(
        _delegation_admission(), FakeDelegationResult(status="completed"))
    assert "events" not in bare.payload
    assert "audit" not in bare.payload


# ---- spawn 结果语义 --------------------------------------------------------

def _spawn_admission(**req_kw):
    return ra.prepare_spawn(
        FakeRequest(config=copy.deepcopy(SHARED_RESOURCE_CONFIG), **req_kw),
        request_id="req-1")


@pytest.mark.parametrize("status", ["initialized", "running", "waiting_tool"])
def test_spawn_result_running_statuses(status):
    result = ra.spawn_result_contract(_spawn_admission(), FakeResponse(status=status))
    assert result.status is RuntimeStatus.RUNNING
    assert result.failure_class is RuntimeFailureClass.NONE
    assert result.failure_stage is RuntimeFailureStage.NONE


def test_spawn_result_failed():
    result = ra.spawn_result_contract(
        _spawn_admission(), FakeResponse(status="failed", message="launch refused"))
    assert result.status is RuntimeStatus.FAILED
    assert result.failure_class is RuntimeFailureClass.EXECUTION
    assert result.failure_stage is RuntimeFailureStage.EXECUTION
    assert result.error == "launch refused"


def test_spawn_result_stopped_cancelled():
    result = ra.spawn_result_contract(_spawn_admission(), FakeResponse(status="stopped"))
    assert result.status is RuntimeStatus.CANCELLED
    assert result.failure_class is RuntimeFailureClass.NONE
    assert result.failure_stage is RuntimeFailureStage.NONE


def test_spawn_result_completed_succeeded():
    result = ra.spawn_result_contract(_spawn_admission(), FakeResponse(status="completed"))
    assert result.status is RuntimeStatus.SUCCEEDED
    assert result.failure_class is RuntimeFailureClass.NONE


def test_spawn_result_case_insensitive_status():
    result = ra.spawn_result_contract(_spawn_admission(), FakeResponse(status="FAILED"))
    assert result.status is RuntimeStatus.FAILED
    result2 = ra.spawn_result_contract(_spawn_admission(), FakeResponse(status="Stopped"))
    assert result2.status is RuntimeStatus.CANCELLED


def test_spawn_result_payload_and_identity():
    admission = _spawn_admission(agent_id="agent-9")
    admission = ra.prepare_spawn(
        FakeRequest(config=copy.deepcopy(SHARED_RESOURCE_CONFIG), agent_id="agent-9"),
        request_id="req-1", run_id="run-1", workflow_id="wf-1")
    result = ra.spawn_result_contract(
        admission, FakeResponse(status="completed", message="ok"))
    assert result.request_id == "req-1"
    assert result.agent_id == "agent-9"
    assert result.entry is RuntimeEntry.AGENT_MANAGER_SPAWN
    assert result.run_id == "run-1"
    assert result.workflow_id == "wf-1"
    assert result.payload["agent_type"] == "coder"
    assert result.payload["message"] == "ok"
    assert result.exit_code is None
    assert result.sandbox == SandboxState()


# ---- sandbox 证据 ----------------------------------------------------------

@pytest.mark.parametrize(
    ("sandbox", "seccomp", "error", "expected"),
    [
        ("landlock", "strict", "", SandboxState(sandbox="landlock", seccomp="strict",
                                                enforcing=True, detail="")),
        ("off", "", "", SandboxState(sandbox="off", seccomp="", enforcing=False,
                                     detail="")),
        ("unsupported", "strict", "", SandboxState(sandbox="unsupported",
                                                   seccomp="strict", enforcing=False,
                                                   detail="")),
        ("landlock_failed", "", "cap denied",
         SandboxState(sandbox="landlock_failed", seccomp="", enforcing=False,
                      detail="cap denied")),
        ("", "", "", SandboxState()),
    ],
)
def test_sandbox_state_from_launch_rules(sandbox, seccomp, error, expected):
    assert ra.sandbox_state_from_launch(FakeLaunch(sandbox, seccomp, error)) == expected


def test_sandbox_state_from_launch_none_and_detail_override():
    assert ra.sandbox_state_from_launch(None) == SandboxState()
    assert ra.sandbox_state_from_launch(None, detail="no launch") == SandboxState(
        detail="no launch")
    state = ra.sandbox_state_from_launch(FakeLaunch("landlock", "strict", "ignored"),
                                         detail="explicit")
    assert state.detail == "explicit"


# ---- resource hard/soft 证据 ----------------------------------------------

def test_hard_unverified_requires_refusal():
    admission = ra.prepare_spawn(
        FakeRequest(config={"resource_enforcement": "hard"}), request_id="req-1")
    assert admission.resource.enforcement == "hard"
    assert admission.resource.verified is None
    assert admission.resource.requires_refusal is True
    result = ra.spawn_result_contract(admission, FakeResponse(status="completed"),
                                      verified=None)
    assert result.resource.verified is None
    assert result.resource.requires_refusal is True
    assert result.resource.degraded is False


def test_soft_degraded_allowed():
    admission = ra.prepare_spawn(
        FakeRequest(config={"resource_enforcement": "soft"}), request_id="req-1")
    result = ra.spawn_result_contract(admission, FakeResponse(status="completed"),
                                      degraded=True, detail="cgroup unavailable")
    assert result.resource.enforcement == "soft"
    assert result.resource.degraded is True
    assert result.resource.requires_refusal is False
    assert result.resource.detail == "cgroup unavailable"


def test_hard_degraded_raises_valueerror():
    admission = ra.prepare_spawn(
        FakeRequest(config={"resource_enforcement": "hard"}), request_id="req-1")
    with pytest.raises(ValueError):
        ra.spawn_result_contract(admission, FakeResponse(status="completed"),
                                 degraded=True)
    with pytest.raises(ValueError):
        ra.delegation_result_contract(
            ra.prepare_delegation(FakePlan(),
                                  resource_config={"resource_enforcement": "hard"}),
            FakeDelegationResult(status="completed"), degraded=True)


def test_delegation_result_preserves_unverified_readback():
    admission = ra.prepare_delegation(
        FakePlan(), resource_config={"resource_enforcement": "hard"})
    result = ra.delegation_result_contract(
        admission, FakeDelegationResult(status="completed"), launch=None)
    assert result.resource.enforcement == "hard"
    assert result.resource.verified is None
    assert result.resource.requires_refusal is True
    assert result.sandbox == SandboxState()


# ---- 观测/审计语义 ----------------------------------------------------------

def test_observability_failure_does_not_block_success():
    contract = RuntimeResultContract(
        entry=RuntimeEntry.AGENT_MANAGER_SPAWN,
        request_id="req-1",
        status=RuntimeStatus.SUCCEEDED,
        failure_class=RuntimeFailureClass.OBSERVABILITY,
        failure_stage=RuntimeFailureStage.AUDIT,
    )
    assert contract.blocks_success is False
    result = ra.spawn_result_contract(_spawn_admission(), FakeResponse(status="completed"))
    assert result.failure_class is RuntimeFailureClass.NONE
    assert result.blocks_success is False


def test_inlined_delegation_constants_match_truth():
    """适配层内联的 delegation 常量必须与真值一致（去掉 import 后防漂移）。"""
    from trimum_core import delegation as _delegation

    assert ra.PLAN_READY == _delegation.PLAN_READY
    assert ra.STATUS_COMPLETED == _delegation.STATUS_COMPLETED
    assert ra.STATUS_FAILED == _delegation.STATUS_FAILED
    assert ra.STATUS_CRASHED == _delegation.STATUS_CRASHED
    assert ra.STATUS_REJECTED == _delegation.STATUS_REJECTED
    assert ra.STATUS_BUDGET_EXHAUSTED == _delegation.STATUS_BUDGET_EXHAUSTED


# ---------- R1-10c：执行入口统一契约 ----------

from trimum_core.models import (
    Action,
    ExecuteRequest,
    ExecuteResponse,
    RiskLevel,
    SourceType,
    ToolType,
)


def _exec_request(**overrides):
    data = dict(
        tool=ToolType.SHELL,
        args=["echo", "hi"],
        agent_id="a-1",
        cwd="/tmp",
        env={"K": "V"},
        timeout_seconds=12.0,
        source_type=SourceType.AI,
    )
    data.update(overrides)
    return ExecuteRequest(**data)


def test_prepare_execution_contract_fields():
    admission = ra.prepare_execution(
        _exec_request(), entry=RuntimeEntry.ASK, request_id="req-x"
    )
    assert admission.request.entry is RuntimeEntry.ASK
    assert admission.request.request_id == "req-x"
    assert admission.request.source == ra.ASK_SOURCE
    assert admission.request.source_type == "ai"
    assert admission.request.argv == ("echo", "hi")
    assert admission.request.cwd == "/tmp"
    assert admission.request.environment == {"K": "V"}
    assert admission.request.agent_id == "a-1"
    assert admission.request.payload["tool"] == "shell"
    assert admission.request.payload["args"] == ["echo", "hi"]
    assert admission.request.payload["timeout_seconds"] == 12.0
    assert admission.policy.outcome is PolicyOutcome.UNKNOWN
    assert admission.resource.enforcement == "soft"
    assert admission.resource.verified is None


def test_prepare_execution_default_source_per_entry():
    pairs = [
        (RuntimeEntry.ASK, ra.ASK_SOURCE),
        (RuntimeEntry.EXEC, ra.EXEC_SOURCE),
        (RuntimeEntry.HTTP_EXECUTE, ra.HTTP_EXECUTE_SOURCE),
        (RuntimeEntry.WORKFLOW_RUNTIME, ra.WORKFLOW_RUNTIME_SOURCE),
    ]
    for entry, expected_source in pairs:
        admission = ra.prepare_execution(_exec_request(), entry=entry)
        assert admission.request.source == expected_source
        assert admission.request.request_id


def test_prepare_execution_accepts_string_entry():
    admission = ra.prepare_execution(_exec_request(), entry="http.execute")
    assert admission.request.entry is RuntimeEntry.HTTP_EXECUTE


def test_execution_result_success_maps_succeeded():
    admission = ra.prepare_execution(
        _exec_request(), entry=RuntimeEntry.EXEC, request_id="r1"
    )
    response = ExecuteResponse(
        execution_id="e1",
        status="allowed",
        output="hi",
        risk=RiskLevel.LOW,
        action=Action.AUTO,
        sandbox="workspace-write",
        seccomp="strict",
    )
    runtime = ra.execution_result_contract(admission, response)
    assert runtime.entry is RuntimeEntry.EXEC
    assert runtime.request_id == "r1"
    assert runtime.status is RuntimeStatus.SUCCEEDED
    assert runtime.policy.outcome is PolicyOutcome.ALLOW
    assert runtime.policy.risk == "low"
    assert runtime.policy.action == "auto"
    assert runtime.sandbox.sandbox == "workspace-write"
    assert runtime.sandbox.seccomp == "strict"
    assert runtime.sandbox.enforcing is True
    assert runtime.failure_class is RuntimeFailureClass.NONE
    assert runtime.failure_stage is RuntimeFailureStage.NONE
    assert runtime.exit_code == 0
    assert runtime.payload["execution_id"] == "e1"


def test_execution_result_denied_maps_denied_no_failure():
    admission = ra.prepare_execution(_exec_request(), entry=RuntimeEntry.EXEC)
    response = ExecuteResponse(
        status="denied",
        risk=RiskLevel.HIGH,
        action=Action.DENY,
        reason="blocked by policy",
        exit_code=126,
    )
    runtime = ra.execution_result_contract(admission, response)
    assert runtime.status is RuntimeStatus.DENIED
    assert runtime.policy.outcome is PolicyOutcome.DENY
    assert runtime.policy.reason == "blocked by policy"
    assert runtime.failure_class is RuntimeFailureClass.NONE
    assert runtime.failure_stage is RuntimeFailureStage.NONE
    assert runtime.exit_code == 126


def test_execution_result_error_maps_failed_execution():
    admission = ra.prepare_execution(_exec_request(), entry=RuntimeEntry.EXEC)
    response = ExecuteResponse(status="error", error="boom", exit_code=1)
    runtime = ra.execution_result_contract(admission, response)
    assert runtime.status is RuntimeStatus.FAILED
    assert runtime.failure_class is RuntimeFailureClass.EXECUTION
    assert runtime.failure_stage is RuntimeFailureStage.EXECUTION
    assert runtime.error == "boom"


def test_execution_result_jit_required_denied():
    admission = ra.prepare_execution(_exec_request(), entry=RuntimeEntry.EXEC)
    response = ExecuteResponse(
        status="jit_required", action=Action.CONFIRM, reason="jit token required"
    )
    runtime = ra.execution_result_contract(admission, response)
    assert runtime.status is RuntimeStatus.DENIED
    assert runtime.policy.outcome is PolicyOutcome.DENY
    assert runtime.failure_class is RuntimeFailureClass.NONE
    assert runtime.failure_stage is RuntimeFailureStage.NONE


def test_execution_result_unknown_status_fails_closed():
    admission = ra.prepare_execution(_exec_request(), entry=RuntimeEntry.EXEC)
    runtime = ra.execution_result_contract(admission, ExecuteResponse(status="weird"))
    assert runtime.status is RuntimeStatus.UNKNOWN
    assert runtime.failure_class is RuntimeFailureClass.EXECUTION
    assert runtime.failure_stage is RuntimeFailureStage.EXECUTION


def test_execute_response_has_runtime_field_default_none():
    assert ExecuteResponse().runtime is None


@pytest.mark.asyncio
async def test_execute_with_runtime_attaches_contract():
    class FakeGateway:
        def __init__(self):
            self.calls = 0

        async def execute(self, request):
            self.calls += 1
            return ExecuteResponse(status="success", output="ok")

    gateway = FakeGateway()
    response = await ra.execute_with_runtime(
        gateway,
        _exec_request(),
        entry=RuntimeEntry.HTTP_EXECUTE,
        request_id="r-http",
    )
    assert gateway.calls == 1
    assert response.runtime is not None
    assert response.runtime.entry is RuntimeEntry.HTTP_EXECUTE
    assert response.runtime.request_id == "r-http"
    assert response.runtime.status is RuntimeStatus.SUCCEEDED


@pytest.mark.asyncio
async def test_execute_with_runtime_hard_unverified_refuses_before_gateway():
    class BoomGateway:
        async def execute(self, request):
            raise AssertionError("gateway must not run under unverified hard policy")

    response = await ra.execute_with_runtime(
        BoomGateway(),
        _exec_request(),
        entry=RuntimeEntry.EXEC,
        resource_config={"resource_enforcement": "hard"},
    )
    assert response.status == "denied"
    assert "resource limits cannot be verified" in response.error
    assert response.runtime.resource.requires_refusal is True
    assert response.runtime.status is RuntimeStatus.DENIED


@pytest.mark.asyncio
async def test_three_entry_same_request_same_decision():
    class FakeGateway:
        async def execute(self, request):
            return ExecuteResponse(
                status="allowed",
                risk=RiskLevel.MEDIUM,
                action=Action.AUTO,
                sandbox="readonly",
                seccomp="l1",
            )

    results = []
    for entry in (RuntimeEntry.ASK, RuntimeEntry.EXEC, RuntimeEntry.HTTP_EXECUTE):
        response = await ra.execute_with_runtime(
            FakeGateway(),
            _exec_request(),
            entry=entry,
            request_id="same-req",
            resource_config={"resource_enforcement": "soft"},
        )
        results.append(response.runtime)

    first = results[0]
    for runtime in results[1:]:
        assert runtime.request_id == first.request_id == "same-req"
        assert runtime.policy.outcome is first.policy.outcome
        assert runtime.policy.risk == first.policy.risk
        assert runtime.policy.action == first.policy.action
        assert runtime.policy.reason == first.policy.reason
        assert runtime.sandbox == first.sandbox
        assert runtime.resource.enforcement == first.resource.enforcement
        assert runtime.resource.requested == first.resource.requested
        assert runtime.status is first.status
    assert [runtime.entry for runtime in results] == [
        RuntimeEntry.ASK,
        RuntimeEntry.EXEC,
        RuntimeEntry.HTTP_EXECUTE,
    ]


def test_resource_decision_uses_unified_policy_parser():
    admission = ra.prepare_spawn(
        FakeRequest(config={"resource_limits": {"max_cpu_percent": 0}}),
        default_enforcement="soft",
        request_id="req-unified",
    )
    assert admission.resource.enforcement == "soft"
    assert admission.resource.requested["max_cpu_percent"] == 0


def test_result_contracts_surface_cgroup_readback_values():
    spawn_admission = ra.prepare_spawn(
        FakeRequest(config={"resource_enforcement": "soft"}),
        request_id="req-readback",
    )
    spawn = ra.spawn_result_contract(
        spawn_admission,
        FakeResponse(status="completed"),
        verified=True,
        cpu_max="25000 100000",
        memory_max="134217728",
    )
    assert spawn.resource.cpu_max == "25000 100000"
    assert spawn.resource.memory_max == "134217728"

    delegation = ra.delegation_result_contract(
        ra.prepare_delegation(
            FakePlan(), resource_config={"resource_enforcement": "soft"}
        ),
        FakeDelegationResult(status="completed"),
        verified=True,
        cpu_max="50000 100000",
        memory_max="268435456",
    )
    assert delegation.resource.cpu_max == "50000 100000"
    assert delegation.resource.memory_max == "268435456"

    admission = ra.prepare_execution(
        _exec_request(), entry=RuntimeEntry.EXEC, request_id="req-exec-rb"
    )
    execution = ra.execution_result_contract(
        admission,
        ExecuteResponse(status="allowed"),
        verified=True,
        cpu_max="100000 100000",
        memory_max="536870912",
    )
    assert execution.resource.cpu_max == "100000 100000"
    assert execution.resource.memory_max == "536870912"
