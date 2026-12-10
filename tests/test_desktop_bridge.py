"""G1 slice 1: Desktop Bridge frozen contract + Mock skeleton tests.

Pure stdlib + pytest: no ``gi`` import (no ``pytest.importorskip`` either,
so the suite-wide ``skipped`` count is untouched) and no real D-Bus bus
(the real-bus smoke is ``desktop/bridge/smoke_dbus.py``, run separately).
The repo root is inserted into ``sys.path`` the same way the other suites
insert ``src/`` (see ``tests/conftest.py``).
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import desktop.bridge.contract as contract
import desktop.bridge.service as service

DATA_DIR = Path(_ROOT) / "desktop" / "data"
FORBIDDEN_KEYS = {"command", "cwd", "prompt", "token", "secret"}


def _caller():
    return contract.Caller(uid=os.geteuid(), pid=os.getpid())


def _task_json(client_request_id="t-1", prompt="run a check"):
    return json.dumps(
        {
            "client_request_id": client_request_id,
            "agent_type": "shell",
            "prompt": prompt,
        },
        ensure_ascii=False,
    )


def _assert_no_forbidden_keys(obj):
    if isinstance(obj, dict):
        for key, value in obj.items():
            assert key not in FORBIDDEN_KEYS, f"forbidden key leaked: {key}"
            _assert_no_forbidden_keys(value)
    elif isinstance(obj, list):
        for value in obj:
            _assert_no_forbidden_keys(value)


# 1. constants / introspection XML / .service file are frozen ---------------


def test_constants_and_data_files_are_frozen():
    assert contract.BUS_NAME == "io.github.guzhujushi.Trimum"
    assert contract.OBJECT_PATH == "/io/github/guzhujushi/Trimum"
    assert contract.INTERFACE == "io.github.guzhujushi.Trimum.Bridge1"

    assert len(contract.METHOD_SIGNATURES) == 8
    assert set(contract.METHOD_SIGNATURES) == {
        "GetCapabilities",
        "GetStatus",
        "SubmitTask",
        "CancelRun",
        "GetRunSnapshot",
        "OpenApproval",
        "ResolveApproval",
        "InvokeDesktopAction",
    }
    assert len(contract.SIGNAL_SIGNATURES) == 3
    assert set(contract.SIGNAL_SIGNATURES) == {
        "StatusChanged",
        "RunChanged",
        "ApprovalPending",
    }

    assert len(contract.METHOD_TIMEOUTS) == 8
    assert contract.METHOD_TIMEOUTS["SubmitTask"] == 30
    assert all(
        timeout == 10
        for name, timeout in contract.METHOD_TIMEOUTS.items()
        if name != "SubmitTask"
    )

    assert contract.ERROR_INVALID_ARGUMENT == contract.BUS_NAME + ".Error.InvalidArgument"
    assert contract.ERROR_FORBIDDEN == contract.BUS_NAME + ".Error.Forbidden"
    assert contract.ERROR_NOT_FOUND == contract.BUS_NAME + ".Error.NotFound"
    assert contract.ERROR_CONFLICT == contract.BUS_NAME + ".Error.Conflict"
    assert contract.ERROR_UNAVAILABLE == contract.BUS_NAME + ".Error.Unavailable"
    assert contract.ERROR_INTERNAL == contract.BUS_NAME + ".Error.Internal"

    xml_text = (DATA_DIR / "io.github.guzhujushi.Trimum.xml").read_text(encoding="utf-8")
    assert contract.INTROSPECTION_XML == xml_text
    assert service.INTROSPECTION_XML == xml_text
    for method in contract.METHOD_SIGNATURES:
        assert f'<method name="{method}">' in xml_text
    for signal in contract.SIGNAL_SIGNATURES:
        assert f'<signal name="{signal}">' in xml_text
    assert f'<interface name="{contract.INTERFACE}">' in xml_text
    assert f'<node name="{contract.OBJECT_PATH}">' in xml_text

    service_text = (
        DATA_DIR / "io.github.guzhujushi.Trimum.service"
    ).read_text(encoding="utf-8")
    assert f"Name={contract.BUS_NAME}" in service_text
    assert "desktop.bridge.service" in service_text


# 2. parse_submit_task: strict, fail-closed ---------------------------------


def test_parse_submit_task_valid():
    task = contract.parse_submit_task(
        json.dumps(
            {
                "client_request_id": "abc-123_DEF.456:789",
                "agent_type": "shell",
                "prompt": "run a check",
                "cwd": "/tmp/work",
                "metadata": {"workspace": "/home/user/ws"},
            }
        )
    )
    assert task["client_request_id"] == "abc-123_DEF.456:789"
    assert task["cwd"] == "/tmp/work"
    assert task["metadata"] == {"workspace": "/home/user/ws"}

    minimal = contract.parse_submit_task(
        json.dumps({"client_request_id": "a", "agent_type": "s", "prompt": "p"})
    )
    assert minimal["cwd"] is None
    assert minimal["metadata"] is None


@pytest.mark.parametrize(
    "payload",
    [
        json.dumps({"client_request_id": "a", "agent_type": "shell"}),
        json.dumps(
            {
                "client_request_id": "a",
                "agent_type": "shell",
                "prompt": "p",
                "extra": 1,
            }
        ),
        json.dumps({"client_request_id": "a", "agent_type": "shell", "prompt": ""}),
        json.dumps(
            {
                "client_request_id": "a",
                "agent_type": "shell",
                "prompt": "x" * (contract.MAX_PROMPT_LEN + 1),
            }
        ),
        json.dumps({"client_request_id": "bad id", "agent_type": "shell", "prompt": "p"}),
        json.dumps(
            {
                "client_request_id": "x" * (contract.MAX_CLIENT_REQUEST_ID_LEN + 1),
                "agent_type": "shell",
                "prompt": "p",
            }
        ),
        json.dumps(
            {
                "client_request_id": "a",
                "agent_type": "shell",
                "prompt": "p",
                "cwd": "/tmp/../etc",
            }
        ),
        json.dumps(
            {
                "client_request_id": "a",
                "agent_type": "shell",
                "prompt": "p",
                "metadata": {"workspace": None, "extra": 1},
            }
        ),
        json.dumps(
            {
                "client_request_id": "a",
                "agent_type": "shell",
                "prompt": "p",
                "metadata": {"workspace": "relative/ws"},
            }
        ),
        json.dumps(["not", "an", "object"]),
    ],
)
def test_parse_submit_task_rejects_bad_payloads(payload):
    with pytest.raises(contract.BridgeError) as excinfo:
        contract.parse_submit_task(payload)
    assert excinfo.value.name == contract.ERROR_INVALID_ARGUMENT


# 3. idempotency -------------------------------------------------------------


def test_submit_task_idempotency():
    core = service.MockCore()
    caller = _caller()

    first = core.submit_task(caller, contract.parse_submit_task(_task_json("idem-1")))
    second = core.submit_task(caller, contract.parse_submit_task(_task_json("idem-1")))
    assert first == second
    assert first["request_id"].startswith("req-")
    assert first["run_id"].startswith("run-")

    different = contract.parse_submit_task(_task_json("idem-1", prompt="other work"))
    with pytest.raises(contract.BridgeError) as excinfo:
        core.submit_task(caller, different)
    assert excinfo.value.name == contract.ERROR_CONFLICT


# 4. run lifecycle ------------------------------------------------------------


def test_run_lifecycle_queued_running_cancelled():
    core = service.MockCore()
    caller = _caller()

    result = core.submit_task(caller, contract.parse_submit_task(_task_json("life-1")))
    run_id = result["run_id"]

    queued = core.run_snapshot(caller, run_id)
    assert queued.status == "queued"

    time.sleep(contract.RUN_START_DELAY_SECONDS + 0.1)
    running = core.run_snapshot(caller, run_id)
    assert running.status == "running"
    assert running.sequence > queued.sequence

    assert core.cancel_run(caller, run_id) == {"cancelled": True}
    assert core.run_snapshot(caller, run_id).status == "cancelled"

    with pytest.raises(contract.BridgeError) as excinfo:
        core.cancel_run(caller, run_id)
    assert excinfo.value.name == contract.ERROR_CONFLICT

    with pytest.raises(contract.BridgeError) as excinfo2:
        core.cancel_run(caller, "run-does-not-exist")
    assert excinfo2.value.name == contract.ERROR_NOT_FOUND


# 5. approvals ------------------------------------------------------------------


def test_approval_resolve_rules():
    core = service.MockCore()
    caller = _caller()

    with pytest.raises(contract.BridgeError) as excinfo:
        core.open_approval(caller, "approval-nope")
    assert excinfo.value.name == contract.ERROR_NOT_FOUND

    # wrong challenge -> Forbidden (and not consumed)
    with pytest.raises(contract.BridgeError) as excinfo:
        core.resolve_approval(caller, "approval-demo", True, "wrong-challenge")
    assert excinfo.value.name == contract.ERROR_FORBIDDEN

    resolved = core.resolve_approval(caller, "approval-demo", True, "demo-challenge")
    assert resolved.status == "accepted"
    assert resolved.approval_id == "approval-demo"

    # one-shot: a second resolve conflicts
    with pytest.raises(contract.BridgeError) as excinfo:
        core.resolve_approval(caller, "approval-demo", False, "demo-challenge")
    assert excinfo.value.name == contract.ERROR_CONFLICT

    with pytest.raises(contract.BridgeError) as excinfo:
        core.resolve_approval(caller, "approval-missing", True, "demo-challenge")
    assert excinfo.value.name == contract.ERROR_NOT_FOUND

    # challenge type errors are rejected by the parser
    with pytest.raises(contract.BridgeError) as excinfo:
        contract.parse_resolve_approval("approval-demo", True, 123)
    assert excinfo.value.name == contract.ERROR_INVALID_ARGUMENT


# 6. InvokeDesktopAction ------------------------------------------------------------


def test_invoke_desktop_action():
    core = service.MockCore()
    caller = _caller()

    via_run = core.invoke_desktop_action(
        caller, contract.parse_desktop_action(json.dumps({"action": "open_run", "run_id": "run-abc"}))
    )
    assert via_run["action"] == "open_run"
    via_approval = core.invoke_desktop_action(
        caller,
        contract.parse_desktop_action(json.dumps({"action": "open_approval", "approval_id": "approval-demo"})),
    )
    assert via_approval["action"] == "open_approval"

    with pytest.raises(contract.BridgeError) as excinfo:
        contract.parse_desktop_action(json.dumps({"action": "open_shell", "run_id": "run-abc"}))
    assert excinfo.value.name == contract.ERROR_INVALID_ARGUMENT

    with pytest.raises(contract.BridgeError) as excinfo2:
        contract.parse_desktop_action(
            json.dumps({"action": "open_run", "run_id": "run-abc", "extra": 1})
        )
    assert excinfo2.value.name == contract.ERROR_INVALID_ARGUMENT

    svc = service.BridgeService()
    result = json.loads(
        svc.handle(
            "InvokeDesktopAction",
            json.dumps({"action": "open_run", "run_id": "run-abc"}),
            caller=caller,
        )
    )
    assert result["action"] == "open_run"
    with pytest.raises(contract.BridgeError) as excinfo3:
        svc.handle(
            "InvokeDesktopAction",
            json.dumps({"action": "rm_rf", "run_id": "run-abc"}),
            caller=caller,
        )
    assert excinfo3.value.name == contract.ERROR_INVALID_ARGUMENT


# 7. BridgeService.handle: unknown method + payload hygiene -----------------------


def test_handle_unknown_method_and_json_hygiene():
    svc = service.BridgeService()
    caller = _caller()

    with pytest.raises(contract.BridgeError) as excinfo:
        svc.handle("Nope", caller=caller)
    assert excinfo.value.name == contract.ERROR_INVALID_ARGUMENT

    submit_raw = svc.handle("SubmitTask", _task_json("hy-1"), caller=caller)
    run_id = json.loads(submit_raw)["run_id"]
    results = [
        svc.handle("GetCapabilities", caller=caller),
        svc.handle("GetStatus", caller=caller),
        submit_raw,
        svc.handle("GetRunSnapshot", run_id, caller=caller),
        svc.handle("OpenApproval", "approval-demo", caller=caller),
        svc.handle("ResolveApproval", "approval-demo", False, "demo-challenge", caller=caller),
        svc.handle("InvokeDesktopAction", json.dumps({"action": "open_run", "run_id": "run-x"}), caller=caller),
    ]
    for raw in results:
        obj = json.loads(raw)  # raises if not valid JSON
        _assert_no_forbidden_keys(obj)


# 8. authorize_caller: uid + cgroup marker gate ------------------------------------


def test_authorize_caller_uid_and_cgroup(tmp_path):
    euid = os.geteuid()
    pid = 4242
    cgroup_file = tmp_path / str(pid) / "cgroup"
    cgroup_file.parent.mkdir(parents=True)
    cgroup_file.write_text("0::/user.slice\n", encoding="utf-8")

    # normal caller: matching uid, clean cgroup -> no exception
    contract.authorize_caller(
        contract.Caller(uid=euid, pid=pid),
        euid=euid,
        proc_root=tmp_path,
        blocked_markers=("trimum-agent",),
    )

    # uid mismatch -> Forbidden
    with pytest.raises(contract.BridgeError) as excinfo:
        contract.authorize_caller(
            contract.Caller(uid=euid + 1, pid=pid),
            euid=euid,
            proc_root=tmp_path,
            blocked_markers=("trimum-agent",),
        )
    assert excinfo.value.name == contract.ERROR_FORBIDDEN

    # cgroup hits a blocked marker -> Forbidden
    cgroup_file.write_text("0::/user.slice/trimum-agent/workflow-1\n", encoding="utf-8")
    with pytest.raises(contract.BridgeError) as excinfo2:
        contract.authorize_caller(
            contract.Caller(uid=euid, pid=pid),
            euid=euid,
            proc_root=tmp_path,
            blocked_markers=("trimum-agent",),
        )
    assert excinfo2.value.name == contract.ERROR_FORBIDDEN

    # unreadable cgroup -> fail-safe deny
    with pytest.raises(contract.BridgeError) as excinfo3:
        contract.authorize_caller(
            contract.Caller(uid=euid, pid=9999),
            euid=euid,
            proc_root=tmp_path,
            blocked_markers=("trimum-agent",),
        )
    assert excinfo3.value.name == contract.ERROR_FORBIDDEN


# 9. resolve_idle_timeout: explicit > env > config > default ----------------------


def test_resolve_idle_timeout_order(monkeypatch):
    monkeypatch.delenv(contract.IDLE_TIMEOUT_ENV, raising=False)
    monkeypatch.setattr(contract, "_read_config_value", lambda key: None)

    assert contract.resolve_idle_timeout(42.0) == 42.0  # explicit wins
    assert contract.resolve_idle_timeout() == 60.0  # nothing set -> default

    monkeypatch.setenv(contract.IDLE_TIMEOUT_ENV, "7.5")
    assert contract.resolve_idle_timeout() == 7.5  # env
    assert contract.resolve_idle_timeout(3.0) == 3.0  # explicit still wins

    monkeypatch.delenv(contract.IDLE_TIMEOUT_ENV, raising=False)
    monkeypatch.setattr(contract, "_read_config_value", lambda key: "12")
    assert contract.resolve_idle_timeout() == 12.0  # config

    monkeypatch.setattr(contract, "_read_config_value", lambda key: "broken")
    assert contract.resolve_idle_timeout() == 60.0  # bad config value -> default

    monkeypatch.setattr(contract, "_read_config_value", lambda key: -5)
    assert contract.resolve_idle_timeout() == 60.0  # non-positive -> default


# 10. sequence monotonicity + signal payloads from the same source ----------------


def test_sequence_monotonic_and_signal_sources():
    svc = service.BridgeService()
    caller = _caller()

    seq_before = json.loads(svc.handle("GetStatus", caller=caller))["sequence"]
    submit = json.loads(svc.handle("SubmitTask", _task_json("seq-1"), caller=caller))
    seq_after = json.loads(svc.handle("GetStatus", caller=caller))["sequence"]
    assert seq_after > seq_before

    run_id = submit["run_id"]
    run_payload = svc.run_changed_payload(run_id)
    run_snapshot = svc.core.run_snapshot(caller, run_id)
    assert json.loads(run_payload) == json.loads(contract.dump(run_snapshot))

    approval_payload = svc.approval_pending_payload("approval-demo")
    approval_snapshot = svc.core.open_approval(caller, "approval-demo")
    assert json.loads(approval_payload) == json.loads(contract.dump(approval_snapshot))

    status_payload = json.loads(svc.status_changed_payload())
    status_now = svc.core.status(caller)
    assert status_payload["sequence"] == status_now.sequence
    assert status_payload["backend"] == status_now.backend
    assert status_payload["running_count"] == status_now.running_count

    with pytest.raises(contract.BridgeError) as excinfo:
        svc.run_changed_payload("run-missing")
    assert excinfo.value.name == contract.ERROR_NOT_FOUND

# 11. METHOD_SIGNATURES / SIGNAL_SIGNATURES must match the frozen introspection XML


def test_method_signatures_match_introspection_xml():
    import xml.etree.ElementTree as ET

    root = ET.parse(DATA_DIR / "io.github.guzhujushi.Trimum.xml").getroot()
    interface = root.find(f"interface[@name='{contract.INTERFACE}']")
    assert interface is not None

    def signature_of(element):
        in_types = [
            arg.get("type")
            for arg in element.findall("arg")
            if arg.get("direction") != "out"
        ]
        out_types = [
            arg.get("type")
            for arg in element.findall("arg")
            if arg.get("direction") == "out"
        ]
        return "".join(in_types + out_types)

    xml_methods = {
        method.get("name"): signature_of(method)
        for method in interface.findall("method")
    }
    xml_signals = {
        signal.get("name"): signature_of(signal)
        for signal in interface.findall("signal")
    }

    assert contract.METHOD_SIGNATURES["ResolveApproval"] == "sbss"
    assert xml_methods == contract.METHOD_SIGNATURES
    assert xml_signals == contract.SIGNAL_SIGNATURES
