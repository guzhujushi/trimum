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


# 12. G1 slice 2: resolve_backend + LiveCore（fake rpc，不连真实 socket）------

import desktop.bridge.live as live  # noqa: E402


class FakeRpc:
    """记录 (method, params) 并按脚本返回；可注入一次性异常模拟断线。"""

    def __init__(self):
        self.calls = []
        self.connect_attempts = 0
        self.results = {}
        self.raise_next = None

    def set_result(self, method, result):
        self.results[method] = result

    def call(self, method, params=None):
        self.connect_attempts += 1
        self.calls.append((method, dict(params or {})))
        if self.raise_next is not None:
            exc, self.raise_next = self.raise_next, None
            raise exc
        if method in self.results:
            return self.results[method]
        if method == "health":
            return {"status": "ok"}
        if method in ("agents.list", "approvals.list", "events.history"):
            return []
        if method == "agents.get":
            return None
        raise AssertionError(f"unexpected rpc: {method}")


def _live_core(fake=None):
    fake = fake or FakeRpc()
    return live.LiveCore(rpc_factory=lambda: fake), fake


def _spawn_result(agent_id="agent-42"):
    return {"agent_id": agent_id, "status": "initialized", "pid": 4242, "message": ""}


def test_resolve_backend_priority(monkeypatch):
    monkeypatch.delenv(contract.BACKEND_ENV, raising=False)
    monkeypatch.setattr(contract, "_read_config_value", lambda key: None)
    assert contract.resolve_backend("live") == "live"
    assert contract.resolve_backend("LIVE") == "live"  # 大小写不敏感
    assert contract.resolve_backend() == "mock"  # 全缺省 ⇒ mock
    assert contract.resolve_backend("bogus") == "mock"  # 坏值 ⇒ mock

    monkeypatch.setenv(contract.BACKEND_ENV, "live")
    assert contract.resolve_backend(None) == "live"  # env 生效（explicit 为 None）
    assert contract.resolve_backend() == "live"  # env
    assert contract.resolve_backend("live") == "live"  # 显式仍压 env
    assert contract.resolve_backend(" MOCK ") == "mock"  # strip + 大小写
    # 显式非法值立即回 mock，不再回退 env/config（verify §4 / task-fix ①）
    assert contract.resolve_backend("bogus") == "mock"
    assert contract.resolve_backend("") == "mock"
    assert contract.resolve_backend(123) == "mock"
    monkeypatch.delenv(contract.BACKEND_ENV, raising=False)

    monkeypatch.setattr(contract, "_read_config_value", lambda key: "live")
    assert contract.resolve_backend() == "live"  # config
    monkeypatch.setattr(contract, "_read_config_value", lambda key: "broken")
    assert contract.resolve_backend() == "mock"  # 坏配置 ⇒ mock（静默）
    monkeypatch.setattr(contract, "_read_config_value", lambda key: None)


def test_create_service_backend_selection(monkeypatch):
    # 默认（无任何配置）⇒ MockCore
    monkeypatch.delenv(contract.BACKEND_ENV, raising=False)
    monkeypatch.setattr(contract, "_read_config_value", lambda key: None)
    assert isinstance(service.create_service().core, service.MockCore)

    monkeypatch.setenv(contract.BACKEND_ENV, "live")
    svc = service.create_service()
    assert isinstance(svc.core, live.LiveCore)
    monkeypatch.delenv(contract.BACKEND_ENV, raising=False)

    # 显式 core 永远优先
    explicit = service.MockCore()
    svc = service.create_service(backend="live", core=explicit)
    assert svc.core is explicit


def test_live_submit_task_calls_spawn_with_exact_env():
    core, fake = _live_core()
    fake.set_result("agents.spawn", _spawn_result("agent-42"))
    task = {
        "client_request_id": "req-1",
        "agent_type": "codex",
        "prompt": "fix the bug in /home/u/proj",
        "cwd": "/home/u/proj",
        "metadata": {"workspace": "/home/u/proj"},
    }
    result = core.submit_task(_caller(), task)
    assert result == {"request_id": "req-1", "run_id": "agent-42"}
    assert fake.calls[0][0] == "agents.spawn"
    assert fake.calls[0][1] == {
        "agent_type": "codex",
        "config": {
            "env": {
                "TRIMUM_TASK": "fix the bug in /home/u/proj",
                "TRIMUM_WORKSPACE": "/home/u/proj",
                "TRIMUM_CLIENT_REQUEST_ID": "req-1",
            }
        },
    }


def test_live_submit_task_failure_maps_to_error():
    core, fake = _live_core()
    task = {
        "client_request_id": "req-x",
        "agent_type": "codex",
        "prompt": "p",
        "cwd": None,
        "metadata": None,
    }
    # RPC 异常 ⇒ Unavailable
    fake.raise_next = OSError("connect: /run/user/123/trimum.sock: no such file")
    with pytest.raises(contract.BridgeError) as exc:
        core.submit_task(_caller(), task)
    assert exc.value.name == contract.ERROR_UNAVAILABLE
    # 异常消息脱敏：不含路径
    assert "/run/user" not in exc.value.message
    # 无 agent_id ⇒ Internal
    fake.set_result("agents.spawn", {"status": "initialized"})
    with pytest.raises(contract.BridgeError) as exc2:
        core.submit_task(_caller(), dict(task, client_request_id="req-y"))
    assert exc2.value.name == contract.ERROR_INTERNAL


def test_live_run_snapshot_status_mapping():
    core, fake = _live_core()
    fake.set_result("agents.spawn", _spawn_result("a1"))
    core.submit_task(
        _caller(),
        {"client_request_id": "r1", "agent_type": "codex",
         "prompt": "p", "cwd": None, "metadata": None},
    )
    for raw, expected in [
        ("initialized", "running"),
        ("waiting_tool", "running"),
        ("running", "running"),
        ("completed", "completed"),
        ("failed", "failed"),
        ("stopped", "cancelled"),
    ]:
        fake.set_result(
            "agents.get",
            {"agent_id": "a1", "agent_type": "codex", "status": raw, "uptime": 5.0},
        )
        assert core.run_snapshot(_caller(), "a1").status == expected

    fake.set_result(
        "agents.get",
        {"agent_id": "a1", "agent_type": "codex", "status": "completed", "uptime": 9.0},
    )
    assert core.run_snapshot(_caller(), "a1").exit_code == 0
    fake.set_result(
        "agents.get",
        {"agent_id": "a1", "agent_type": "codex", "status": "failed", "uptime": 9.0},
    )
    assert core.run_snapshot(_caller(), "a1").exit_code is None  # 无真实退出码

    fake.set_result("agents.get", None)
    with pytest.raises(contract.BridgeError) as exc:
        core.run_snapshot(_caller(), "a1")
    assert exc.value.name == contract.ERROR_NOT_FOUND


def test_live_cancel_run_paths():
    core, fake = _live_core()
    fake.set_result("agents.get", {"agent_id": "a", "status": "running"})
    fake.set_result("agents.stop", {"success": True})
    assert core.cancel_run(_caller(), "a") == {"cancelled": True}

    fake.set_result("agents.get", {"agent_id": "a", "status": "stopped"})
    with pytest.raises(contract.BridgeError) as exc:
        core.cancel_run(_caller(), "a")
    assert exc.value.name == contract.ERROR_CONFLICT

    fake.set_result("agents.get", {"agent_id": "a", "status": "completed"})
    with pytest.raises(contract.BridgeError) as exc:
        core.cancel_run(_caller(), "a")
    assert exc.value.name == contract.ERROR_CONFLICT

    fake.set_result("agents.get", None)
    with pytest.raises(contract.BridgeError) as exc:
        core.cancel_run(_caller(), "a")
    assert exc.value.name == contract.ERROR_NOT_FOUND

    fake.set_result("agents.get", {"agent_id": "a", "status": "running"})
    fake.set_result("agents.stop", {"success": False})
    with pytest.raises(contract.BridgeError) as exc:
        core.cancel_run(_caller(), "a")
    assert exc.value.name == contract.ERROR_CONFLICT


def test_live_status_healthy_and_degraded():
    core, fake = _live_core()
    fake.set_result(
        "agents.list",
        [{"agent_id": "a1", "status": "running"},
         {"agent_id": "a2", "status": "completed"}],
    )
    fake.set_result("approvals.list", [{"id": "p1"}, {"id": "p2"}])
    snap = core.status(_caller())
    assert snap.backend == "live"
    assert snap.core_connected is True
    assert snap.degraded is False
    assert snap.running_count == 1
    assert snap.pending_approvals == 2

    def broken(method, params=None):
        raise ConnectionError("socket dead /run/user/99/trimum.sock")

    fake.call = broken
    snap = core.status(_caller())
    assert snap.core_connected is False
    assert snap.degraded is True
    assert snap.running_count == 0
    assert snap.pending_approvals == 0
    assert snap.detail == "core unreachable"
    assert "/run/user" not in snap.detail


def test_live_poll_once_signals_and_failure():
    core, fake = _live_core()
    fake.set_result(
        "events.history",
        [
            {"event_type": "agent.status_changed",
             "payload": {"agent_id": "a1", "status": "running"}},
            {"event_type": "approval.required", "payload": {"approval_id": "p1"}},
            {"event_type": "system.heartbeat", "payload": {}},
        ],
    )
    first = core.poll_once()
    assert ("RunChanged", "a1") in first
    assert ("ApprovalPending", "p1") in first
    assert all(name in ("RunChanged", "ApprovalPending") for name, _ in first)
    assert core.poll_once() == []  # 无变化

    def broken(method, params=None):
        raise ConnectionError("down")

    fake.call = broken
    assert core.poll_once() == []  # 失败不抛


def test_live_projections_have_no_forbidden_keys():
    core, fake = _live_core()
    fake.set_result("agents.spawn", _spawn_result("a1"))
    core.submit_task(
        _caller(),
        {"client_request_id": "r1", "agent_type": "codex",
         "prompt": "SECRET-PROMPT", "cwd": "/home/u/secret", "metadata": None},
    )
    fake.set_result(
        "agents.get",
        {"agent_id": "a1", "agent_type": "codex", "status": "running"},
    )
    for payload in (
        core.capabilities(_caller()),
        core.status(_caller()),
        core.run_snapshot(_caller(), "a1"),
    ):
        text = contract.dump(payload)
        _assert_no_forbidden_keys(json.loads(text))
        assert "SECRET-PROMPT" not in text
        assert "/home/u/secret" not in text


def test_live_approval_open_resolve_via_core_rpc():
    core, fake = _live_core()
    fake.set_result(
        "approvals.open",
        {
            "ok": True,
            "challenge": "ch-1",
            "approval": {
                "id": "p1", "agent_id": "a1", "tool": "shell",
                "command": "rm -rf /tmp/x", "cwd": "/home/u",
                "risk_level": "high", "reason": "rm is destructive",
                "created_at": 1.0, "expires_at": 2.0, "status": "pending",
            },
        },
    )
    snap = core.open_approval(_caller(), "p1")
    text = contract.dump(snap)
    _assert_no_forbidden_keys(json.loads(text))
    assert "rm -rf" not in text
    assert "/home/u" not in text
    assert "ch-1" not in text  # challenge 是内部字段，不上 D-Bus wire
    assert snap.status == "pending"

    fake.set_result(
        "approvals.resolve",
        {
            "ok": True,
            "approval": {
                "id": "p1", "agent_id": "a1", "tool": "shell",
                "command": "rm -rf /tmp/x", "cwd": "/home/u",
                "risk_level": "high", "reason": "rm is destructive",
                "created_at": 1.0, "expires_at": 2.0, "status": "approved",
            },
        },
    )
    # 空 challenge ⇒ Bridge 用最近 open 拿到的挑战回填
    resolved = core.resolve_approval(_caller(), "p1", True, "")
    assert resolved.status == "accepted"
    method, params = fake.calls[-1]
    assert method == "approvals.resolve"
    assert params == {"approval_id": "p1", "accepted": True, "challenge": "ch-1"}


def test_live_error_mapping_forbidden_conflict_not_found():
    core, fake = _live_core()
    for error, expected in [
        ("forbidden", contract.ERROR_FORBIDDEN),
        ("conflict", contract.ERROR_CONFLICT),
        ("not_found", contract.ERROR_NOT_FOUND),
    ]:
        fake.set_result("approvals.resolve", {"ok": False, "error": error})
        with pytest.raises(contract.BridgeError) as exc:
            core.resolve_approval(_caller(), f"p-{error}", True, "ch")
        assert exc.value.name == expected
    fake.set_result("approvals.resolve", {"ok": False, "error": "weird"})
    with pytest.raises(contract.BridgeError) as exc:
        core.resolve_approval(_caller(), "p-weird", True, "ch")
    assert exc.value.name == contract.ERROR_INTERNAL

    fake.set_result("approvals.open", {"ok": False, "error": "not_found"})
    with pytest.raises(contract.BridgeError) as exc:
        core.open_approval(_caller(), "missing")
    assert exc.value.name == contract.ERROR_NOT_FOUND

    # ④c：Core 未授权（SO_PEERCRED/cgroup 校验失败）⇒ open 也映射 Forbidden
    fake.set_result("approvals.open", {"ok": False, "error": "forbidden"})
    with pytest.raises(contract.BridgeError) as exc:
        core.open_approval(_caller(), "denied")
    assert exc.value.name == contract.ERROR_FORBIDDEN


def test_service_handle_with_live_core():
    core, fake = _live_core()
    fake.set_result("agents.spawn", _spawn_result("agent-42"))
    svc = service.BridgeService(core=core)
    result = json.loads(svc.handle("SubmitTask", _task_json("req-9"), caller=_caller()))
    assert result == {"request_id": "req-9", "run_id": "agent-42"}
    caps = json.loads(svc.handle("GetCapabilities", caller=_caller()))
    assert caps["backend"] == "live"

    fake.set_result(
        "agents.get",
        {"agent_id": "agent-42", "agent_type": "shell", "status": "running",
         "uptime": 1.0},
    )
    snap = json.loads(svc.handle("GetRunSnapshot", "agent-42", caller=_caller()))
    assert snap["status"] == "running"
    assert snap["request_id"] == "req-9"
    _assert_no_forbidden_keys(snap)


def test_service_poll_once_mock_and_live():
    assert service.BridgeService().poll_once() == []  # Mock 无变化
    core, fake = _live_core()
    fake.set_result(
        "events.history",
        [{"event_type": "x", "payload": {"agent_id": "a1"}}],
    )
    svc = service.BridgeService(core=core)
    assert svc.poll_once() == [("RunChanged", "a1")]
    assert svc.poll_once() == []
