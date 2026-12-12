"""G2 slice 2: GTK control center tests.

Two parts, both display-free and D-Bus-free:

* ``desktop.app.client.BridgeClient`` exercised through an in-memory fake
  transport (all six methods, strict validation, resolve gate, error
  mapping).  The fake transport always invokes its callback exactly once,
  mirroring a real D-Bus round-trip.
* ``desktop.app.main`` checked statically (source-level invariants: app id,
  disabled approve/reject initial state, no synchronous D-Bus calls).  The
  module import test runs only where PyGObject with Gtk 4 + Adw 1 is
  actually available; elsewhere it is skipped with a reason (no fake green).
"""

from __future__ import annotations

import ast
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import desktop.app.client as client  # noqa: E402
from desktop.app import client as C  # noqa: E402

MAIN_PY = Path(_ROOT) / "desktop" / "app" / "main.py"
DESKTOP_FILE = (
    Path(_ROOT) / "desktop" / "data" / "io.github.guzhujushi.Trimum.desktop"
)


# --- helpers -----------------------------------------------------------------

def _remote(name: str, text: str) -> Exception:
    """Build an exception shaped like a GDBus remote error."""
    exc = Exception(f"g-dbus-error-quark: GDBus.Error:{name}: {text}")
    exc.message = f"GDBus.Error:{name}: {text}"
    return exc


class FakeTransport:
    """In-memory transport: records calls, replays canned JSON responses.

    Exactly one callback delivery per call_async, like a real D-Bus
    round-trip.  Never touches the bus.
    """

    def __init__(
        self,
        responses: Optional[Dict[str, str]] = None,
        fail_with: Optional[Exception] = None,
    ) -> None:
        self.responses: Dict[str, str] = dict(responses or {})
        self.fail_with = fail_with
        self.calls: List[Tuple[str, tuple]] = []

    def call_async(self, method: str, args: tuple,
                   callback: Callable) -> None:
        self.calls.append((method, tuple(args)))
        if self.fail_with is not None:
            callback(None, self.fail_with)
            return
        response = self.responses.get(method)
        if response is None:
            callback(
                None,
                _remote(
                    "io.github.guzhujushi.Trimum.Error.Internal",
                    "no canned response for " + method,
                ),
            )
            return
        callback((response,), None)


def run(fn: Callable, *args: Any, **kwargs: Any) -> Tuple[Any, Any]:
    box: Dict[str, Any] = {}

    def callback(result: Any, error: Any) -> None:
        box["r"], box["e"] = result, error

    fn(*args, callback=callback, **kwargs)
    return box["r"], box["e"]


STATUS_JSON = json.dumps({
    "version": "0.1.0",
    "backend": "mock",
    "core_connected": True,
    "running_count": 2,
    "pending_approvals": 1,
    "degraded": False,
    "detail": "",
    "sequence": 7,
    "updated_at": 1.5,
})
SUBMIT_JSON = json.dumps({"request_id": "req-9", "run_id": "run-9"})
CANCEL_JSON = json.dumps({"cancelled": True})
RUN_JSON = json.dumps({
    "run_id": "run-9",
    "request_id": "req-9",
    "status": "running",
    "agent_type": "shell",
    "created_at": 1.0,
    "updated_at": 2.0,
    "exit_code": None,
    "detail": "must-not-leak",
    "sequence": 3,
})
APPROVAL_OPEN_JSON = json.dumps({
    "approval_id": "a1",
    "run_id": "run-9",
    "agent_id": "ag",
    "tool": "shell",
    "risk": "high",
    "reason": "high-risk command",
    "created_at": 1.0,
    "expires_at": 100.0,
    "status": "pending",
    "challenge": "ch-secret-1",
})
APPROVAL_RESOLVED_JSON = json.dumps({
    "approval_id": "a1",
    "run_id": "run-9",
    "agent_id": "ag",
    "tool": "shell",
    "risk": "high",
    "reason": "high-risk command",
    "created_at": 1.0,
    "expires_at": 100.0,
    "status": "accepted",
})
ALL_RESPONSES = {
    "GetStatus": STATUS_JSON,
    "SubmitTask": SUBMIT_JSON,
    "CancelRun": CANCEL_JSON,
    "GetRunSnapshot": RUN_JSON,
    "OpenApproval": APPROVAL_OPEN_JSON,
    "ResolveApproval": APPROVAL_RESOLVED_JSON,
}


# --- 1. normal paths + argument pass-through ---------------------------------

def test_get_status_normal_path():
    transport = FakeTransport(ALL_RESPONSES)
    cl = C.BridgeClient(transport)
    result, error = run(cl.get_status)
    assert error is None
    assert result["core_connected"] is True
    assert result["running_count"] == 2
    assert result["pending_approvals"] == 1
    assert transport.calls == [("GetStatus", ())]


def test_submit_task_normal_path_and_arg_passthrough():
    transport = FakeTransport(ALL_RESPONSES)
    cl = C.BridgeClient(transport)
    result, error = run(
        cl.submit_task, "ui-1", "shell", "echo hi",
        cwd="/tmp/work", workspace="/tmp/ws/trimum")
    assert error is None
    assert result == {"request_id": "req-9", "run_id": "run-9"}
    assert transport.calls == [("SubmitTask", (json.dumps({
        "client_request_id": "ui-1",
        "agent_type": "shell",
        "prompt": "echo hi",
        "cwd": "/tmp/work",
        "metadata": {"workspace": "/tmp/ws/trimum"},
    }, separators=(",", ":")),))]


def test_submit_task_optional_fields_default_to_none():
    transport = FakeTransport(ALL_RESPONSES)
    cl = C.BridgeClient(transport)
    result, error = run(cl.submit_task, "ui-2", "shell", "p")
    assert error is None
    sent = json.loads(transport.calls[-1][1][0])
    assert sent["cwd"] is None
    assert sent["metadata"] == {"workspace": None}


def test_cancel_run_and_get_run_normal_paths():
    transport = FakeTransport(ALL_RESPONSES)
    cl = C.BridgeClient(transport)
    result, error = run(cl.cancel_run, "run-9")
    assert error is None and result == {"cancelled": True}
    result, error = run(cl.get_run, "run-9")
    assert error is None
    assert result["status"] == "running"
    assert result["exit_code"] is None
    assert ("CancelRun", ("run-9",)) in transport.calls
    assert ("GetRunSnapshot", ("run-9",)) in transport.calls


def test_open_approval_hides_challenge_from_snapshot():
    transport = FakeTransport(ALL_RESPONSES)
    cl = C.BridgeClient(transport)
    result, error = run(cl.open_approval, "a1")
    assert error is None
    assert "challenge" not in result
    assert result["status"] == "pending"
    assert result["tool"] == "shell"
    assert ("OpenApproval", ("a1",)) in transport.calls


def test_resolve_approval_three_arg_passthrough():
    transport = FakeTransport(ALL_RESPONSES)
    cl = C.BridgeClient(transport, clock=lambda: 50.0)
    _, error = run(cl.open_approval, "a1")
    assert error is None
    result, error = run(cl.resolve_approval, "a1", True)
    assert error is None
    assert result["status"] == "accepted"
    assert "challenge" not in result
    assert transport.calls[-1] == ("ResolveApproval", ("a1", True, "ch-secret-1"))


# --- 2. strict validation: invalid responses ----------------------------------

@pytest.mark.parametrize("raw", [
    "not json",
    "[1, 2, 3]",
    '{"version":"0.1.0"}',  # missing fields
    json.dumps({
        "version": "0.1.0", "backend": "mock", "core_connected": True,
        "running_count": "2", "pending_approvals": 1, "degraded": False,
        "detail": "", "sequence": 3, "updated_at": 1.5,
    }),  # wrong type: running_count as str
    json.dumps({
        "version": "0.1.0", "backend": "mock", "core_connected": True,
        "running_count": 1, "pending_approvals": 1, "degraded": False,
        "detail": "", "sequence": 3, "updated_at": 1.5, "evil": "x",
    }),  # unknown key
])
def test_get_status_invalid_response_typed_error(raw):
    transport = FakeTransport({"GetStatus": raw})
    cl = C.BridgeClient(transport)
    result, error = run(cl.get_status)
    assert result is None
    assert isinstance(error, C.BridgeInvalidResponseError)


def test_invalid_response_error_hides_sensitive_values():
    secret_json = json.dumps({
        "version": "0.1.0", "backend": "mock", "core_connected": True,
        "running_count": 1, "pending_approvals": 1, "degraded": False,
        "detail": "SECRET-TOKEN-abc /home/someone /var/lib/x " + "x" * 462,
        "sequence": 3, "updated_at": 1.5,
    })
    transport = FakeTransport({"GetStatus": secret_json})
    _, error = run(C.BridgeClient(transport).get_status)
    assert isinstance(error, C.BridgeInvalidResponseError)
    assert "SECRET-TOKEN-abc" not in error.message
    assert "/home/someone" not in error.message


def test_approval_response_missing_challenge_is_still_validated():
    open_json = json.dumps({
        "approval_id": "a1", "run_id": "run-9", "agent_id": "ag",
        "tool": "shell", "risk": "high", "reason": "r", "created_at": 1.0,
        "expires_at": 100.0, "status": "pending",
    })
    transport = FakeTransport({"OpenApproval": open_json})
    result, error = run(C.BridgeClient(transport).open_approval, "a1")
    assert error is None
    assert "challenge" not in result


def test_approval_response_wrong_type_rejected():
    open_json = json.dumps({
        "approval_id": "a1", "run_id": "run-9", "agent_id": "ag",
        "tool": "shell", "risk": "high", "reason": "r", "created_at": 1.0,
        "expires_at": "not-a-number", "status": "pending",
    })
    transport = FakeTransport({"OpenApproval": open_json})
    _, error = run(C.BridgeClient(transport).open_approval, "a1")
    assert isinstance(error, C.BridgeInvalidResponseError)


# --- 3. resolve gate ------------------------------------------------------------

def test_resolve_without_open_is_not_ready_and_sends_nothing():
    transport = FakeTransport(ALL_RESPONSES)
    cl = C.BridgeClient(transport)
    _, error = run(cl.resolve_approval, "a1", True)
    assert isinstance(error, C.ApprovalNotReadyError)
    assert transport.calls == []


def test_resolve_expired_challenge_sends_nothing():
    open_expired = json.dumps({
        "approval_id": "a1", "run_id": "run-9", "agent_id": "ag",
        "tool": "shell", "risk": "high", "reason": "r", "created_at": 1.0,
        "expires_at": 10.0, "status": "pending", "challenge": "ch-2",
    })
    transport = FakeTransport(
        {"OpenApproval": open_expired, "ResolveApproval": APPROVAL_RESOLVED_JSON})
    cl = C.BridgeClient(transport, clock=lambda: 20.0)
    _, error = run(cl.open_approval, "a1")
    assert error is None
    _, error = run(cl.resolve_approval, "a1", False)
    assert isinstance(error, C.ApprovalNotReadyError)
    assert not any(m == "ResolveApproval" for m, _ in transport.calls)


def test_resolve_not_retried_after_success():
    transport = FakeTransport(ALL_RESPONSES)
    cl = C.BridgeClient(transport, clock=lambda: 50.0)
    _, error = run(cl.open_approval, "a1")
    assert error is None
    _, error = run(cl.resolve_approval, "a1", True)
    assert error is None
    _, error = run(cl.resolve_approval, "a1", True)
    assert isinstance(error, C.ApprovalNotReadyError)
    assert sum(1 for m, _ in transport.calls if m == "ResolveApproval") == 1


def test_resolve_non_bool_accepted_rejected_client_side():
    transport = FakeTransport(ALL_RESPONSES)
    cl = C.BridgeClient(transport)
    _, error = run(cl.resolve_approval, "a1", "yes")
    assert isinstance(error, C.BridgeClientError)
    assert transport.calls == []


def test_resolve_sends_empty_challenge_when_open_carries_no_challenge():
    # Frozen wire contract (docs/architecture/desktop-bridge.md,
    # L147-152, §11.1): the open response never carries the challenge on
    # the wire; the client sends ResolveApproval with an empty challenge and
    # the Bridge back-fills its in-process challenge from the matching open
    # before Core verifies and consumes it.  This documents the frozen
    # contract, it is NOT a weakened gate: the client still sends nothing
    # before open, on expiry, and never a second time (see the other
    # resolve-gate tests in this section).
    open_variants = (
        json.dumps({  # challenge field absent from the open response
            "approval_id": "a1", "run_id": "run-9", "agent_id": "ag",
            "tool": "shell", "risk": "high", "reason": "r", "created_at": 1.0,
            "expires_at": 100.0, "status": "pending",
        }),
        json.dumps({  # challenge field present but empty
            "approval_id": "a1", "run_id": "run-9", "agent_id": "ag",
            "tool": "shell", "risk": "high", "reason": "r", "created_at": 1.0,
            "expires_at": 100.0, "status": "pending", "challenge": "",
        }),
    )
    for open_json in open_variants:
        transport = FakeTransport(
            {"OpenApproval": open_json, "ResolveApproval": APPROVAL_RESOLVED_JSON})
        cl = C.BridgeClient(transport, clock=lambda: 50.0)
        snapshot, error = run(cl.open_approval, "a1")
        assert error is None
        assert "challenge" not in snapshot
        _, error = run(cl.resolve_approval, "a1", True)
        assert error is None
        resolve_calls = [
            (method, args)
            for method, args in transport.calls
            if method == "ResolveApproval"
        ]
        assert resolve_calls == [("ResolveApproval", ("a1", True, ""))]
        _, error = run(cl.resolve_approval, "a1", True)
        assert isinstance(error, C.ApprovalNotReadyError)
        assert sum(1 for m, _ in transport.calls if m == "ResolveApproval") == 1


# --- 4. remote error mapping ------------------------------------------------------

def test_remote_not_found_maps_to_rejected_with_fixed_message():
    transport = FakeTransport(
        fail_with=_remote(
            "io.github.guzhujushi.Trimum.Error.NotFound",
            "run not found: /secrets/path/xyz",
        ))
    _, error = run(C.BridgeClient(transport).get_run, "run-x")
    assert isinstance(error, C.BridgeRejectedError)
    assert error.name.endswith("NotFound")
    assert "secrets" not in error.message
    assert "xyz" not in error.message


def test_remote_service_unknown_maps_to_unavailable():
    transport = FakeTransport(
        fail_with=_remote(
            "org.freedesktop.DBus.Error.ServiceUnknown",
            "The name io.github.guzhujushi.Trimum was not provided",
        ))
    _, error = run(C.BridgeClient(transport).get_status)
    assert isinstance(error, C.BridgeUnavailableError)
    assert error.name == "io.github.guzhujushi.Trimum.Error.Unavailable"


def test_remote_forbidden_maps_to_rejected_fixed_message():
    transport = FakeTransport(
        fail_with=_remote(
            "io.github.guzhujushi.Trimum.Error.Forbidden", "uid mismatch"))
    _, error = run(C.BridgeClient(transport).submit_task, "a", "shell", "p")
    assert isinstance(error, C.BridgeRejectedError)
    assert "uid mismatch" not in error.message


# --- 4b. classify_transport_error idempotency (7b) ---------------------------------

def test_classify_is_idempotent_for_classified_rejected():
    forbidden = C.BridgeRejectedError(
        C.contract.ERROR_FORBIDDEN,
        "the bridge rejected the request (not authorized)")
    not_found = C.BridgeRejectedError(
        C.contract.ERROR_NOT_FOUND,
        "the bridge rejected the request (not found)")
    for err in (forbidden, not_found):
        assert C.classify_transport_error(err) is err
        assert isinstance(err, C.BridgeRejectedError)
    assert forbidden.name == C.contract.ERROR_FORBIDDEN
    assert not_found.name == C.contract.ERROR_NOT_FOUND


def test_classify_is_idempotent_for_classified_unavailable():
    err = C.BridgeUnavailableError(
        C.contract.ERROR_UNAVAILABLE, "the bridge is not reachable")
    assert C.classify_transport_error(err) is err
    assert isinstance(err, C.BridgeUnavailableError)
    assert err.name == C.contract.ERROR_UNAVAILABLE


def test_raw_gdbus_forbidden_text_still_maps_to_rejected():
    err = C.classify_transport_error(
        Exception("GDBus.Error:io.github.guzhujushi.Trimum.Error.Forbidden: x"))
    assert isinstance(err, C.BridgeRejectedError)
    assert err.name == C.contract.ERROR_FORBIDDEN


# --- 5. GioDBusTransport construction (no gi required) -----------------------------

def test_gio_dbus_transport_defaults_and_injectable_bus():
    transport = client.GioDBusTransport()
    assert transport._bus_name == "io.github.guzhujushi.Trimum"
    assert transport._object_path == "/io/github/guzhujushi/Trimum"
    assert transport._interface == "io.github.guzhujushi.Trimum.Bridge1"
    assert transport._bus is None
    custom = object()
    transport2 = client.GioDBusTransport(bus=custom)
    assert transport2._bus is custom


# --- 6. main.py static checks (no display, no gi needed) ----------------------------

def _main_source() -> str:
    return MAIN_PY.read_text(encoding="utf-8")


def test_static_main_py_parses_as_valid_python():
    ast.parse(_main_source(), filename="main.py")


def test_static_main_py_application_id_and_entry_point():
    src = _main_source()
    assert 'APP_ID = "io.github.guzhujushi.Trimum"' in src
    assert "application_id=APP_ID" in src
    assert "def main(" in src
    assert "raise SystemExit(main())" in src
    # gi version pins must come before the gi.repository import
    pin_pos = src.index('gi.require_version("Gtk", "4.0")')
    adw_pos = src.index('gi.require_version("Adw", "1")')
    import_pos = src.index("from gi.repository import")
    assert pin_pos < import_pos and adw_pos < import_pos


def test_static_main_py_uses_plain_gtk_dialog_and_gate_buttons():
    src = _main_source()
    assert "Gtk.Dialog" in src
    assert "Adw.AlertDialog" not in src
    assert "Adw.MessageDialog" not in src
    assert "set_transient_for" in src
    assert "set_modal(True)" in src
    # approve/reject start disabled (initial gate state)
    assert "set_sensitive(False)" in src


def test_static_main_py_has_no_synchronous_dbus_or_blocking_calls():
    src = _main_source()
    assert "call_sync" not in src
    assert "bus_get_sync" not in src
    assert "GLib.MainLoop" not in src
    assert "run_until_complete" not in src
    # every Bridge interaction must go through the async client
    for method in (
        "client.get_status(",
        "client.submit_task(",
        "client.cancel_run(",
        "client.get_run(",
        "client.open_approval(",
        "client.resolve_approval(",
    ):
        assert method in src


def test_static_main_py_never_renders_detail_or_challenge():
    src = _main_source()
    # the run snapshot's detail field must not be shown anywhere
    assert 'result["detail"]' not in src
    # the in-memory challenge must never be read or rendered by the UI
    assert '["challenge"]' not in src
    assert '.get("challenge")' not in src


# --- 7. .desktop file ------------------------------------------------------------------

def test_desktop_file_fields_and_no_personal_paths():
    text = DESKTOP_FILE.read_text(encoding="utf-8")
    assert "Name=Trimum" in text
    assert "Exec=python3 -m desktop.app.main" in text
    assert "Categories=Utility;" in text
    assert "Terminal=false" in text
    assert "Type=Application" in text
    assert "/home/" not in text
    assert "~" not in text


# --- 8. import main only where gi is genuinely available -------------------------------

def _gi_available() -> bool:
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gtk  # noqa: F401
        return True
    except Exception:
        return False


@pytest.mark.skipif(
    not _gi_available(),
    reason=(
        "PyGObject with Gtk 4 and Adw 1 is not installed in this "
        "environment; the interactive GTK path needs a desktop session "
        "(manual check item), static checks above still apply."
    ),
)
def test_import_main_when_gi_available():
    import importlib
    module = importlib.import_module("desktop.app.main")
    assert module.APP_ID == "io.github.guzhujushi.Trimum"
    assert callable(module.main)
