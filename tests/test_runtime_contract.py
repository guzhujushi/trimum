"""R1-10a RuntimeKernel 契约测试（纯数据契约，自构造，不依赖真实执行）。"""

import ast
import dataclasses
from pathlib import Path

import pytest

from trimum_core import runtime_contract

RUNTIME_ENTRY_VALUES = [
    "ask",
    "exec",
    "http.execute",
    "agent_manager.spawn",
    "delegation.run_agent",
    "workflow.runtime",
]
POLICY_OUTCOME_VALUES = ["allow", "confirm", "deny", "not_applicable", "unknown"]
RUNTIME_STATUS_VALUES = [
    "unknown",
    "running",
    "succeeded",
    "failed",
    "denied",
    "cancelled",
]
FAILURE_CLASS_VALUES = [
    "none",
    "execution",
    "observability",
    "security_audit",
    "resource",
]
FAILURE_STAGE_VALUES = [
    "none",
    "request",
    "policy",
    "sandbox",
    "resource",
    "execution",
    "observation",
    "audit",
]

FORBIDDEN_EXECUTION_MODULES = (
    "runtime_process",
    "tool_gateway",
    "agent_manager",
    "delegation",
    "workflow_runtime",
)

DOC_PATH = (
    Path(__file__).resolve().parent.parent
    / "docs"
    / "architecture"
    / "runtime-kernel-contract.md"
)


def test_schema_constant():
    assert runtime_contract.RUNTIME_CONTRACT_SCHEMA == "trimum.runtime/v1"


def test_runtime_entry_values_and_coverage():
    assert [e.value for e in runtime_contract.RuntimeEntry] == RUNTIME_ENTRY_VALUES
    assert {e.value for e in runtime_contract.RuntimeEntry} == set(
        RUNTIME_ENTRY_VALUES
    )
    assert len(runtime_contract.RuntimeEntry) == 6


def test_policy_outcome_values():
    assert [m.value for m in runtime_contract.PolicyOutcome] == POLICY_OUTCOME_VALUES


def test_runtime_status_values():
    assert [m.value for m in runtime_contract.RuntimeStatus] == RUNTIME_STATUS_VALUES


def test_failure_class_values():
    assert [m.value for m in runtime_contract.RuntimeFailureClass] == (
        FAILURE_CLASS_VALUES
    )


def test_failure_stage_values():
    assert [m.value for m in runtime_contract.RuntimeFailureStage] == (
        FAILURE_STAGE_VALUES
    )


def test_policy_decision_default_is_unknown_not_allow():
    assert (
        runtime_contract.PolicyDecision().outcome
        is runtime_contract.PolicyOutcome.UNKNOWN
    )
    assert (
        runtime_contract.PolicyDecision().outcome
        is not runtime_contract.PolicyOutcome.ALLOW
    )


@pytest.mark.parametrize("entry", RUNTIME_ENTRY_VALUES)
def test_request_roundtrip_per_entry(entry):
    req = runtime_contract.RuntimeRequestContract(
        entry=entry,
        request_id="rid-1",
        source="tester",
        source_type="unit",
    )
    assert req.entry is runtime_contract.RuntimeEntry(entry)
    assert req.request_id == "rid-1"
    assert req.source == "tester"
    assert req.source_type == "unit"
    assert req.argv == ()


@pytest.mark.parametrize("entry", RUNTIME_ENTRY_VALUES)
def test_result_roundtrip_per_entry(entry):
    res = runtime_contract.RuntimeResultContract(entry=entry, request_id="rid-1")
    assert res.entry is runtime_contract.RuntimeEntry(entry)
    assert res.request_id == "rid-1"
    assert res.status is runtime_contract.RuntimeStatus.UNKNOWN


def test_request_argv_list_normalized_to_tuple():
    req = runtime_contract.RuntimeRequestContract(
        entry="exec", request_id="r", source="s", argv=["ls", "-la"]
    )
    assert req.argv == ("ls", "-la")
    assert isinstance(req.argv, tuple)


@pytest.mark.parametrize("bad_id", ["", "   ", "\t\n"])
def test_request_empty_request_id_rejected(bad_id):
    with pytest.raises(ValueError):
        runtime_contract.RuntimeRequestContract(
            entry="ask", request_id=bad_id, source="s"
        )


@pytest.mark.parametrize("bad_source", ["", "   ", "\t\n"])
def test_request_empty_source_rejected(bad_source):
    with pytest.raises(ValueError):
        runtime_contract.RuntimeRequestContract(
            entry="ask", request_id="r", source=bad_source
        )


@pytest.mark.parametrize("bad_id", ["", "   "])
def test_result_empty_request_id_rejected(bad_id):
    with pytest.raises(ValueError):
        runtime_contract.RuntimeResultContract(entry="exec", request_id=bad_id)


def test_failure_pair_both_none_passes():
    res = runtime_contract.RuntimeResultContract(
        entry="exec", request_id="r", failure_class="none", failure_stage="none"
    )
    assert res.failure_class is runtime_contract.RuntimeFailureClass.NONE
    assert res.failure_stage is runtime_contract.RuntimeFailureStage.NONE


def test_failure_pair_mismatch_rejected():
    with pytest.raises(ValueError):
        runtime_contract.RuntimeResultContract(
            entry="exec",
            request_id="r",
            failure_class="execution",
            failure_stage="none",
        )
    with pytest.raises(ValueError):
        runtime_contract.RuntimeResultContract(
            entry="exec",
            request_id="r",
            failure_class="none",
            failure_stage="audit",
        )


def test_failure_class_resource_value_and_normalization():
    cls = runtime_contract.RuntimeFailureClass
    assert cls.RESOURCE.value == "resource"
    res = runtime_contract.RuntimeResultContract(
        entry="exec",
        request_id="r",
        status="failed",
        failure_class="resource",
        failure_stage="resource",
    )
    assert res.failure_class is cls.RESOURCE
    assert res.failure_stage is runtime_contract.RuntimeFailureStage.RESOURCE
    assert res.blocks_success is True


def test_failure_pair_resource_with_none_stage_rejected():
    # RESOURCE 与既有值一样必须与非 NONE stage 成对
    with pytest.raises(ValueError):
        runtime_contract.RuntimeResultContract(
            entry="exec",
            request_id="r",
            failure_class="resource",
            failure_stage="none",
        )
    with pytest.raises(ValueError):
        runtime_contract.RuntimeResultContract(
            entry="exec",
            request_id="r",
            failure_class="none",
            failure_stage="resource",
        )


@pytest.mark.parametrize(
    ("failure_class", "expected"),
    [
        ("none", False),
        ("observability", False),
        ("execution", True),
        ("security_audit", True),
    ],
)
def test_blocks_success_matrix(failure_class, expected):
    if failure_class == "none":
        res = runtime_contract.RuntimeResultContract(entry="exec", request_id="r")
    else:
        res = runtime_contract.RuntimeResultContract(
            entry="exec",
            request_id="r",
            status="failed",
            failure_class=failure_class,
            failure_stage="execution",
        )
    assert res.blocks_success is expected


def test_succeeded_with_execution_rejected():
    with pytest.raises(ValueError):
        runtime_contract.RuntimeResultContract(
            entry="exec",
            request_id="r",
            status="succeeded",
            failure_class="execution",
            failure_stage="execution",
        )


def test_succeeded_with_security_audit_rejected():
    with pytest.raises(ValueError):
        runtime_contract.RuntimeResultContract(
            entry="exec",
            request_id="r",
            status="succeeded",
            failure_class="security_audit",
            failure_stage="audit",
        )


def test_succeeded_with_observability_allowed():
    res = runtime_contract.RuntimeResultContract(
        entry="exec",
        request_id="r",
        status="succeeded",
        failure_class="observability",
        failure_stage="observation",
    )
    assert res.status is runtime_contract.RuntimeStatus.SUCCEEDED
    assert res.blocks_success is False


def test_succeeded_with_resource_rejected():
    with pytest.raises(ValueError):
        runtime_contract.RuntimeResultContract(
            entry="exec",
            request_id="r",
            status="succeeded",
            failure_class="resource",
            failure_stage="resource",
        )


@pytest.mark.parametrize(
    ("verified", "expected"),
    [(None, True), (False, True), (True, False)],
)
def test_requires_refusal_matrix(verified, expected):
    rd = runtime_contract.ResourceDecision(enforcement="hard", verified=verified)
    assert rd.requires_refusal is expected


def test_hard_degraded_rejected():
    with pytest.raises(ValueError):
        runtime_contract.ResourceDecision(enforcement="hard", degraded=True)


def test_soft_degraded_allowed_and_no_refusal():
    rd = runtime_contract.ResourceDecision(enforcement="soft", degraded=True)
    assert rd.degraded is True
    assert rd.requires_refusal is False


@pytest.mark.parametrize("bad", ["bogus", "medium", "HARD ", "hard-soft", 5])
def test_enforcement_invalid_rejected(bad):
    with pytest.raises(ValueError):
        runtime_contract.ResourceDecision(enforcement=bad)


def test_enforcement_case_normalized():
    rd = runtime_contract.ResourceDecision(enforcement="HARD", verified=True)
    assert rd.enforcement == "hard"
    assert rd.requires_refusal is False


def test_frozen_dataclass_not_assignable():
    req = runtime_contract.RuntimeRequestContract(
        entry="ask", request_id="r", source="s"
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        req.request_id = "other"
    decision = runtime_contract.PolicyDecision()
    with pytest.raises(dataclasses.FrozenInstanceError):
        decision.outcome = runtime_contract.PolicyOutcome.ALLOW


def test_namespace_free_of_execution_modules():
    leaked = set(runtime_contract.__dict__) & set(FORBIDDEN_EXECUTION_MODULES)
    assert leaked == set()
    for value in runtime_contract.__dict__.values():
        module_name = getattr(value, "__module__", None)
        if module_name:
            base = module_name.rsplit(".", 1)[-1]
            assert base not in FORBIDDEN_EXECUTION_MODULES


def test_module_only_imports_allowed_stdlib():
    source = Path(runtime_contract.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])
    assert imported <= {"dataclasses", "enum", "typing"}


def test_doc_covers_six_entries_and_gateway_boundary():
    text = DOC_PATH.read_text(encoding="utf-8")
    for name in RUNTIME_ENTRY_VALUES:
        assert name in text
    assert "不绕过 Tool Gateway" in text
