"""Desktop Bridge service: Mock Core (default) / Live Core (G1 slice 2),
unified handler, optional Gio shell.

Import rules (G1 slice 1, frozen):

* This module must stay importable without PyGObject and without
  ``trimum_core``: nothing at module top level imports ``gi``; the optional
  ``gi`` import lives inside :func:`run_dbus_service` only and an
  ``ImportError`` yields a clear ``SKIP`` message plus return code 2 instead
  of a traceback.
* All wire payloads are the compact JSON strings produced by
  :func:`desktop.bridge.contract.dump`; method/signal names, signatures,
  timeouts and error names come from :mod:`desktop.bridge.contract`.
* :data:`INTROSPECTION_XML` is the very string frozen in ``contract`` and is
  byte-for-byte identical to ``desktop/data/io.github.guzhujushi.Trimum.xml``.

The Mock Core is a contract-test fixture: it registers state in memory under
a single ``threading.RLock``, advances ``queued`` runs to ``running`` purely
by wall-clock comparison (``time.time()`` + ``RUN_START_DELAY_SECONDS``, no
threads), and never touches the live Runtime.
"""

from __future__ import annotations

import argparse
import json
import threading
import time
import uuid
from typing import Any, Optional

from . import contract
from .contract import (
    ApprovalSnapshot,
    BridgeError,
    Caller,
    Capabilities,
    RunSnapshot,
    StatusSnapshot,
)

# Re-exported for the Gio shell (and tests); same object as
# ``contract.INTROSPECTION_XML``, so byte identity with the activation file
# is inherited rather than re-checked here.
INTROSPECTION_XML = contract.INTROSPECTION_XML

__all__ = [
    "INTROSPECTION_XML",
    "MockCore",
    "BridgeService",
    "create_service",
    "run_dbus_service",
    "main",
]

# Signal payloads are produced without a D-Bus peer; the Mock Core ignores
# the caller argument, this sentinel only satisfies the frozen signature.
_INTERNAL_CALLER = Caller(uid=-1, pid=-1)


class MockCore:
    """In-memory Core stand-in used to exercise the frozen contract.

    * State is guarded by a single ``threading.RLock``.
    * ``sequence`` is a monotonic counter bumped on every state mutation.
    * Runs start ``queued`` and flip to ``running`` lazily, one second after
      creation (wall-clock comparison, no threads).
    * A single demo approval (``approval-demo`` / ``demo-challenge``) is
      pre-seeded for contract tests; its challenge is a test fixture, not a
      production security mechanism.
    """

    DEMO_APPROVAL_ID = "approval-demo"
    DEMO_CHALLENGE = "demo-challenge"
    DEMO_TTL_SECONDS = 3600.0

    def __init__(self, idle_timeout: Optional[float] = None):
        self._lock = threading.RLock()
        self._sequence = 0
        self._idle_timeout = contract.resolve_idle_timeout(idle_timeout)
        self._runs: dict[str, dict[str, Any]] = {}
        self._idempotency: dict[str, dict[str, Any]] = {}
        now = time.time()
        self._approvals: dict[str, dict[str, Any]] = {
            self.DEMO_APPROVAL_ID: {
                "approval_id": self.DEMO_APPROVAL_ID,
                "run_id": "run-demo",
                "agent_id": "demo-agent",
                "tool": "shell",
                "risk": "demo",
                "reason": "Demo approval fixture for contract tests only.",
                "created_at": now,
                "expires_at": now + self.DEMO_TTL_SECONDS,
                "status": "pending",
                "challenge": self.DEMO_CHALLENGE,
            }
        }

    # -- queries ------------------------------------------------------------

    def capabilities(self, caller: Caller) -> Capabilities:
        with self._lock:
            return Capabilities(
                version=contract.BRIDGE_VERSION,
                backend="mock",
                methods=list(contract.METHOD_SIGNATURES),
                signals=list(contract.SIGNAL_SIGNATURES),
                limits={
                    "max_prompt_bytes": contract.MAX_PROMPT_LEN,
                    "idle_timeout_seconds": self._idle_timeout,
                },
            )

    def status(self, caller: Caller) -> StatusSnapshot:
        with self._lock:
            now = time.time()
            transitions = 0
            for run in self._runs.values():
                if run["status"] == "queued" and now >= run["start_at"]:
                    run["status"] = "running"
                    run["updated_at"] = now
                    transitions += 1
            if transitions:
                self._sequence += 1
            return StatusSnapshot(
                version=contract.BRIDGE_VERSION,
                backend="mock",
                core_connected=True,
                running_count=sum(
                    1 for run in self._runs.values() if run["status"] == "running"
                ),
                pending_approvals=sum(
                    1
                    for approval in self._approvals.values()
                    if approval["status"] == "pending"
                ),
                degraded=False,
                detail="",
                sequence=self._sequence,
                updated_at=now,
            )

    def run_snapshot(self, caller: Caller, run_id: str) -> RunSnapshot:
        with self._lock:
            run = self._effective_run(run_id)
            return RunSnapshot(
                run_id=run_id,
                request_id=run["request_id"],
                status=run["status"],
                agent_type=run["agent_type"],
                created_at=run["created_at"],
                updated_at=run["updated_at"],
                exit_code=run["exit_code"],
                detail=run["detail"],
                sequence=self._sequence,
            )

    def open_approval(self, caller: Caller, approval_id: str) -> ApprovalSnapshot:
        """Return the approval summary. Opening does *not* imply acceptance."""
        with self._lock:
            approval = self._approvals.get(approval_id)
            if approval is None:
                raise BridgeError(contract.ERROR_NOT_FOUND, "approval not found")
            return self._approval_snapshot(approval)

    # -- mutations ----------------------------------------------------------

    def submit_task(self, caller: Caller, task: dict[str, Any]) -> dict[str, str]:
        with self._lock:
            now = time.time()
            for key in [
                key
                for key, entry in self._idempotency.items()
                if entry["expires_at"] <= now
            ]:
                del self._idempotency[key]
            key = task["client_request_id"]
            entry = self._idempotency.get(key)
            if entry is not None:
                if entry["payload"] == task:
                    return {
                        "request_id": entry["request_id"],
                        "run_id": entry["run_id"],
                    }
                raise BridgeError(
                    contract.ERROR_CONFLICT,
                    "client_request_id reused with a different payload",
                )
            request_id = "req-" + uuid.uuid4().hex
            run_id = "run-" + uuid.uuid4().hex
            self._runs[run_id] = {
                "request_id": request_id,
                "status": "queued",
                "agent_type": task["agent_type"],
                "created_at": now,
                "updated_at": now,
                "start_at": now + contract.RUN_START_DELAY_SECONDS,
                "exit_code": None,
                "detail": "",
            }
            self._idempotency[key] = {
                "payload": dict(task),
                "request_id": request_id,
                "run_id": run_id,
                "expires_at": now + contract.IDEMPOTENCY_TTL_SECONDS,
            }
            self._sequence += 1
            return {"request_id": request_id, "run_id": run_id}

    def cancel_run(self, caller: Caller, run_id: str) -> dict[str, bool]:
        with self._lock:
            run = self._effective_run(run_id)
            if run["status"] == "cancelled":
                raise BridgeError(contract.ERROR_CONFLICT, "run already cancelled")
            if run["status"] not in ("queued", "running"):
                raise BridgeError(contract.ERROR_CONFLICT, "run already finished")
            run["status"] = "cancelled"
            run["updated_at"] = time.time()
            run["detail"] = "cancelled"
            self._sequence += 1
            return {"cancelled": True}

    def resolve_approval(
        self, caller: Caller, approval_id: str, accepted: bool, challenge: str
    ) -> ApprovalSnapshot:
        """Consume a pending approval exactly once, challenge verified."""
        with self._lock:
            approval = self._approvals.get(approval_id)
            if approval is None:
                raise BridgeError(contract.ERROR_NOT_FOUND, "approval not found")
            if time.time() >= approval["expires_at"]:
                approval["status"] = "expired"
                self._sequence += 1
                raise BridgeError(contract.ERROR_CONFLICT, "approval expired")
            if approval["status"] != "pending":
                raise BridgeError(contract.ERROR_CONFLICT, "approval is not pending")
            if challenge != approval["challenge"]:
                raise BridgeError(contract.ERROR_FORBIDDEN, "challenge does not match")
            approval["status"] = "accepted" if accepted else "rejected"
            self._sequence += 1
            return self._approval_snapshot(approval)

    def invoke_desktop_action(self, caller: Caller, action: dict[str, Any]) -> dict[str, Any]:
        """Acknowledge a registered desktop action (the mock opens nothing)."""
        with self._lock:
            if action["action"] == "open_run":
                return {
                    "action": "open_run",
                    "run_id": action["run_id"],
                    "status": "acknowledged",
                }
            return {
                "action": "open_approval",
                "approval_id": action["approval_id"],
                "status": "acknowledged",
            }

    # -- internals (caller must hold self._lock) ----------------------------

    def _effective_run(self, run_id: str) -> dict[str, Any]:
        run = self._runs.get(run_id)
        if run is None:
            raise BridgeError(contract.ERROR_NOT_FOUND, "run not found")
        if run["status"] == "queued" and time.time() >= run["start_at"]:
            run["status"] = "running"
            run["updated_at"] = time.time()
            self._sequence += 1
        return run

    def _approval_snapshot(self, approval: dict[str, Any]) -> ApprovalSnapshot:
        # The internal ``challenge`` is deliberately excluded from the
        # snapshot: the wire schema never carries it.
        return ApprovalSnapshot(
            approval_id=approval["approval_id"],
            run_id=approval["run_id"],
            agent_id=approval["agent_id"],
            tool=approval["tool"],
            risk=approval["risk"],
            reason=approval["reason"],
            created_at=approval["created_at"],
            expires_at=approval["expires_at"],
            status=approval["status"],
        )


class BridgeService:
    """Unified method entry point: parse -> dispatch to core -> dump JSON.

    ``handle`` never authorizes the caller itself: the Gio shell resolves
    the peer identity (``GetConnectionUnixUser`` /
    ``GetConnectionUnixProcessID``), runs ``contract.authorize_caller`` and
    only then calls in.  Unknown methods raise
    ``BridgeError(ERROR_INVALID_ARGUMENT)``.
    """

    def __init__(
        self, core: Optional[MockCore] = None, *, idle_timeout: Optional[float] = None
    ):
        self._core = core if core is not None else MockCore(idle_timeout=idle_timeout)
        self._idle_timeout = contract.resolve_idle_timeout(idle_timeout)

    @property
    def core(self) -> MockCore:
        return self._core

    @property
    def idle_timeout(self) -> float:
        return self._idle_timeout

    def poll_once(self) -> list[tuple[str, str]]:
        """New-event source for signal emission.

        Only LiveCore has one (``events.history``); MockCore (and any core
        without the method) yields ``[]`` — Mock behavior is unchanged.
        Never raises: a failed poll must not fail a D-Bus method call.
        """
        fn = getattr(self._core, "poll_once", None)
        if not callable(fn):
            return []
        try:
            result = fn()
        except Exception:
            return []
        if not isinstance(result, list):
            return []
        pairs: list[tuple[str, str]] = []
        for item in result:
            if isinstance(item, tuple) and len(item) == 2:
                pairs.append((str(item[0]), str(item[1])))
        return pairs

    def handle(self, method: str, *args: Any, caller: Caller) -> str:
        if method == "GetCapabilities":
            self._require_args("GetCapabilities", args, 0)
            return contract.dump(self._core.capabilities(caller))
        if method == "GetStatus":
            self._require_args("GetStatus", args, 0)
            return contract.dump(self._core.status(caller))
        if method == "SubmitTask":
            self._require_args("SubmitTask", args, 1)
            task = contract.parse_submit_task(args[0])
            return contract.dump(self._core.submit_task(caller, task))
        if method == "CancelRun":
            self._require_args("CancelRun", args, 1)
            run_id = contract.parse_cancel_run(args[0])
            return contract.dump(self._core.cancel_run(caller, run_id))
        if method == "GetRunSnapshot":
            self._require_args("GetRunSnapshot", args, 1)
            run_id = contract.parse_run_id(args[0])
            return contract.dump(self._core.run_snapshot(caller, run_id))
        if method == "OpenApproval":
            self._require_args("OpenApproval", args, 1)
            approval_id = contract.parse_approval_id(args[0])
            return contract.dump(self._core.open_approval(caller, approval_id))
        if method == "ResolveApproval":
            self._require_args("ResolveApproval", args, 3)
            approval_id, accepted, challenge = contract.parse_resolve_approval(
                args[0], args[1], args[2]
            )
            return contract.dump(
                self._core.resolve_approval(caller, approval_id, accepted, challenge)
            )
        if method == "InvokeDesktopAction":
            self._require_args("InvokeDesktopAction", args, 1)
            action = contract.parse_desktop_action(args[0])
            return contract.dump(self._core.invoke_desktop_action(caller, action))
        raise BridgeError(contract.ERROR_INVALID_ARGUMENT, f"unknown method: {method}")

    @staticmethod
    def _require_args(method: str, args: tuple[Any, ...], count: int) -> None:
        if len(args) != count:
            raise BridgeError(
                contract.ERROR_INVALID_ARGUMENT,
                f"{method} expects {count} argument(s)",
            )

    # -- signal payloads (same source as the matching snapshot) -------------

    def status_changed_payload(self) -> str:
        return contract.dump(self._core.status(_INTERNAL_CALLER))

    def run_changed_payload(self, run_id: str) -> str:
        return contract.dump(self._core.run_snapshot(_INTERNAL_CALLER, run_id))

    def approval_pending_payload(self, approval_id: str) -> str:
        return contract.dump(self._core.open_approval(_INTERNAL_CALLER, approval_id))


def create_service(
    backend: Optional[str] = None,
    *,
    core: Optional[Any] = None,
    idle_timeout: Optional[float] = None,
) -> BridgeService:
    """Assemble a BridgeService.

    An explicit ``core`` wins. Otherwise ``contract.resolve_backend(backend)``
    decides: ``"mock"`` (the default for missing/broken config) builds a
    MockCore; ``"live"`` lazily imports and builds LiveCore — the default mock
    path never touches ``trimum_core``.
    """
    if core is None:
        selected = contract.resolve_backend(backend)
        if selected == "live":
            from .live import LiveCore

            core = LiveCore()
        else:
            core = MockCore(idle_timeout=idle_timeout)
    return BridgeService(core=core, idle_timeout=idle_timeout)


def run_dbus_service(
    bus_name: str = contract.BUS_NAME,
    object_path: str = contract.OBJECT_PATH,
    interface: str = contract.INTERFACE,
    idle_timeout: Optional[float] = None,
    backend: Optional[str] = None,
) -> int:
    """Own the bus name on the session bus and serve the Bridge.

    Returns 0 on a clean idle/name-lost exit, 1 on a bus, name or
    introspection error, 2 when PyGObject is unavailable (prints
    ``SKIP: PyGObject not available``).
    """
    try:
        from gi.repository import Gio, GLib
    except ImportError:
        print("SKIP: PyGObject not available")
        return 2

    service = create_service(backend, idle_timeout=idle_timeout)
    idle_seconds = service.idle_timeout
    state = {"last_activity": time.monotonic(), "inflight": 0}
    name_error = {"error": None}
    loop = GLib.MainLoop()

    def _emit(connection: Any, signal_name: str, payload: str) -> None:
        connection.emit_signal(
            None, object_path, interface, signal_name, GLib.Variant("(s)", (payload,))
        )

    def _peer_caller(connection: Any, sender: str) -> Caller:
        if not sender:
            raise BridgeError(contract.ERROR_FORBIDDEN, "anonymous sender rejected")
        bus_interface = "org.freedesktop.DBus"
        flags = Gio.DBusCallFlags.NONE
        uid = connection.call_sync(
            bus_interface,
            "/org/freedesktop/DBus",
            bus_interface,
            "GetConnectionUnixUser",
            GLib.Variant("(s)", (sender,)),
            None,
            flags,
            -1,
            None,
        ).unpack()[0]
        pid = connection.call_sync(
            bus_interface,
            "/org/freedesktop/DBus",
            bus_interface,
            "GetConnectionUnixProcessID",
            GLib.Variant("(s)", (sender,)),
            None,
            flags,
            -1,
            None,
        ).unpack()[0]
        return Caller(uid=int(uid), pid=int(pid))

    def _on_method_call(
        connection: Any,
        sender: str,
        path: str,
        iface: str,
        method_name: str,
        parameters: Any,
        invocation: Any,
    ) -> None:
        state["inflight"] += 1
        try:
            args = parameters.unpack()
            try:
                caller = _peer_caller(connection, sender)
                contract.authorize_caller(caller)
            except BridgeError as auth_error:
                raise auth_error
            except Exception:
                raise BridgeError(contract.ERROR_FORBIDDEN, "caller identity unavailable")
            result = service.handle(method_name, *args, caller=caller)
            if method_name == "SubmitTask":
                run_id = json.loads(result)["run_id"]
                _emit(connection, "RunChanged", service.run_changed_payload(run_id))
                _emit(connection, "StatusChanged", service.status_changed_payload())
            elif method_name == "CancelRun":
                run_id = contract.parse_cancel_run(args[0])
                _emit(connection, "RunChanged", service.run_changed_payload(run_id))
                _emit(connection, "StatusChanged", service.status_changed_payload())
            elif method_name == "ResolveApproval":
                approval_id = contract.parse_approval_id(args[0])
                _emit(
                    connection,
                    "ApprovalPending",
                    service.approval_pending_payload(approval_id),
                )
                _emit(connection, "StatusChanged", service.status_changed_payload())
            state["last_activity"] = time.monotonic()
            invocation.return_value(GLib.Variant("(s)", (result,)))
        except BridgeError as error:
            invocation.return_dbus_error(error.name, error.message)
        except Exception:
            invocation.return_dbus_error(contract.ERROR_INTERNAL, "internal bridge error")
        finally:
            state["inflight"] -= 1

    def _on_name_acquired(owner: Any, name: str) -> None:
        if owner is None:
            name_error["error"] = "failed to acquire the bus name"
            loop.quit()

    def _on_name_lost(owner: Any, name: str) -> None:
        loop.quit()

    def _idle_tick() -> bool:
        _poll_and_emit()
        if state["inflight"] == 0 and time.monotonic() - state["last_activity"] >= idle_seconds:
            loop.quit()
            return False
        return True

    def _poll_and_emit() -> None:
        """Push LiveCore's new events as D-Bus signals; swallow every failure
        (a stale poll must never take down the main loop or a method call)."""
        try:
            pairs = service.poll_once()
        except Exception:
            return
        for signal_name, ref_id in pairs:
            try:
                if signal_name == "RunChanged":
                    _emit(connection, "RunChanged", service.run_changed_payload(ref_id))
                elif signal_name == "ApprovalPending":
                    _emit(connection, "ApprovalPending", service.approval_pending_payload(ref_id))
                else:
                    continue
            except Exception:
                # Stale id (agent already gone / approval already decided):
                # skip this signal; the next snapshot is authoritative.
                continue

    try:
        connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except GLib.Error:
        print("FAIL: unable to connect to the session bus")
        return 1

    node = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION_XML)
    interface_info = next(
        (info for info in node.interfaces if info.name == interface), None
    )
    if interface_info is None:
        print("FAIL: introspection XML does not export the expected interface")
        return 1

    try:
        connection.register_object(
            object_path, interface_info, _on_method_call, None, None
        )
        Gio.bus_own_name_on_connection(
            connection,
            bus_name,
            Gio.BusNameOwnerFlags.NONE,
            _on_name_acquired,
            _on_name_lost,
        )
        GLib.timeout_add_seconds(1, _idle_tick)
        loop.run()
    except GLib.Error:
        print("FAIL: D-Bus activation error")
        return 1

    if name_error["error"]:
        print("FAIL: " + name_error["error"])
        return 1
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="desktop.bridge.service",
        description="Trimum Desktop Bridge (D-Bus service, mock/live Core)",
    )
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=None,
        help="idle seconds before exit (default 60; env/config can override)",
    )
    parser.add_argument(
        "--backend",
        choices=["mock", "live"],
        default=None,
        help="core backend (default: resolved from env/config, fallback mock)",
    )
    parser.add_argument(
        "--print-contract",
        action="store_true",
        help="print the frozen contract as JSON and exit (no bus connection)",
    )
    args = parser.parse_args(argv)
    if args.print_contract:
        payload = {
            "version": contract.BRIDGE_VERSION,
            "bus_name": contract.BUS_NAME,
            "object_path": contract.OBJECT_PATH,
            "interface": contract.INTERFACE,
            "methods": dict(contract.METHOD_SIGNATURES),
            "signals": dict(contract.SIGNAL_SIGNATURES),
            "timeouts": dict(contract.METHOD_TIMEOUTS),
            "errors": [
                contract.ERROR_INVALID_ARGUMENT,
                contract.ERROR_FORBIDDEN,
                contract.ERROR_NOT_FOUND,
                contract.ERROR_CONFLICT,
                contract.ERROR_UNAVAILABLE,
                contract.ERROR_INTERNAL,
            ],
            "idle_timeout": contract.resolve_idle_timeout(args.idle_timeout),
        }
        print(contract.dump(payload))
        return 0
    return run_dbus_service(idle_timeout=args.idle_timeout, backend=args.backend)


if __name__ == "__main__":
    raise SystemExit(main())
