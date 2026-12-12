"""GTK-free asynchronous client for the Trimum Desktop Bridge (G2 slice 2).

Design rules (frozen contract ``desktop/bridge/contract.py`` + plan §4.5):

* The client never imports GTK.  The transport is injectable: the default
  :class:`GioDBusTransport` performs fully asynchronous Gio D-Bus session
  calls (the ``gi`` import is lazy, inside the transport methods), and tests
  inject a fake transport.  Every public method is callback-based
  ``(result, error)`` — nothing here blocks the caller.
* Responses are validated strictly against the frozen wire schemas (exact
  key sets, field types, lengths).  A malformed response raises a typed
  :class:`BridgeInvalidResponseError` whose message is a fixed, sanitized
  string: it never embeds payload values, paths or backend details (§4.5
  rule 5).
* Approval challenges live in process memory only — never logged, never
  persisted, never returned to the caller, never written to a UI.  A
  challenge is consumed by exactly one ``ResolveApproval`` attempt and is
  discarded immediately (success or failure alike).  The client never
  retries a resolve: expiry and replay are rejected by the Bridge/Core, and
  the user must open the approval again.
* The wire never carries the challenge (contract fact, verified against
  ``desktop/bridge/live.py`` / ``service.py``); the optional ``challenge``
  key is accepted defensively if present.  With the live backend the client
  sends the stored challenge (empty string when the wire omitted it) and
  the Bridge backfills its in-process cache from the matching open.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from desktop.bridge import contract

# --- Client-side error labels ------------------------------------------------
# The six ``contract.ERROR_*`` names are the frozen D-Bus error names (used
# verbatim by :class:`BridgeRejectedError`).  ``client.*`` labels are
# Python-side only; they are never transmitted over D-Bus.
CLIENT_INVALID_ARGUMENT = "client.invalid_argument"
CLIENT_INVALID_RESPONSE = "client.invalid_response"
CLIENT_APPROVAL_NOT_OPENED = "client.approval_not_opened"
CLIENT_APPROVAL_EXPIRED = "client.approval_expired"

_MSG_INVALID_ARGUMENT = "the request is invalid"
_MSG_INVALID_RESPONSE = "the bridge returned a malformed response"
_MSG_UNREACHABLE = "the bridge is not reachable"
_MSG_APPROVAL_NOT_OPENED = "open the approval before resolving it"
_MSG_APPROVAL_EXPIRED = "the approval challenge has expired; open the approval again"

# Fixed, sanitized messages per frozen D-Bus error name.  The bridge's own
# message text is deliberately never echoed (it is sanitized server-side,
# but the client stays strict: fixed strings only).
_REJECTED_MESSAGES = {
    contract.ERROR_INVALID_ARGUMENT: "the bridge rejected the request (invalid argument)",
    contract.ERROR_FORBIDDEN: "the bridge rejected the request (not authorized)",
    contract.ERROR_NOT_FOUND: "the bridge rejected the request (not found)",
    contract.ERROR_CONFLICT: "the bridge rejected the request (conflict)",
    contract.ERROR_UNAVAILABLE: "the bridge is not reachable",
    contract.ERROR_INTERNAL: "the bridge reported an internal error",
}

# --- Frozen schema facts (mirrors of contract.py; values cross-checked) ------
_RUN_STATUSES = {"queued", "running", "completed", "failed", "cancelled"}
_APPROVAL_STATUSES = {"pending", "accepted", "rejected", "expired"}
_BACKENDS = {"mock", "live"}

_STATUS_KEYS = {
    "version", "backend", "core_connected", "running_count",
    "pending_approvals", "degraded", "detail", "sequence", "updated_at",
}
_RUN_KEYS = {
    "run_id", "request_id", "status", "agent_type", "created_at",
    "updated_at", "exit_code", "detail", "sequence",
}
_APPROVAL_KEYS = {
    "approval_id", "run_id", "agent_id", "tool", "risk", "reason",
    "created_at", "expires_at", "status",
}
_SUBMIT_RESULT_KEYS = {"request_id", "run_id"}
_CANCEL_RESULT_KEYS = {"cancelled"}

# In-argument D-Bus signatures for the six methods this client uses.
_IN_SIGNATURES = {
    "GetStatus": "",
    "SubmitTask": "s",
    "CancelRun": "s",
    "GetRunSnapshot": "s",
    "OpenApproval": "s",
    "ResolveApproval": "sbs",
}

_REMOTE_ERROR_RE = re.compile(r"GDBus\.Error:([A-Za-z0-9.]+):")
_UNAVAILABLE_MARKERS = (
    "ServiceUnknown",
    "NameHasNoOwner",
    "NoReply",
    "TimedOut",
    "FailedStartProcess",
    "was not provided by any",
    "no owner for name",
)


# --- Typed client errors ------------------------------------------------------
class BridgeClientError(Exception):
    """Base typed client error.

    ``name`` is either one of the six frozen D-Bus error names or a
    ``client.*`` label.  ``message`` is always a fixed, sanitized string —
    never a payload value, path, or backend detail.
    """

    def __init__(self, name: str, message: str):
        super().__init__(message)
        self.name = name
        self.message = message


class BridgeUnavailableError(BridgeClientError):
    """Transport-level failure: the Bridge (or the bus) is not reachable."""


class BridgeInvalidResponseError(BridgeClientError):
    """The Bridge replied, but the payload violates the frozen schema."""


class BridgeRejectedError(BridgeClientError):
    """The Bridge answered with one of the six frozen D-Bus error names."""


class ApprovalNotReadyError(BridgeClientError):
    """The client-side resolve gate: no valid in-memory challenge exists."""


# --- Strict response validators -----------------------------------------------
def _malformed(reason: str) -> BridgeInvalidResponseError:
    return BridgeInvalidResponseError(
        CLIENT_INVALID_RESPONSE, f"malformed Bridge response: {reason}"
    )


def _load_object(raw: Any) -> dict:
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if not isinstance(raw, str):
        raise _malformed("payload is not a JSON string")
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        raise _malformed("payload is not valid JSON")
    if not isinstance(obj, dict):
        raise _malformed("payload is not a JSON object")
    return obj


def _check_keys(obj: dict, required: set, allowed: Optional[set] = None) -> None:
    if allowed is None:
        allowed = required
    unknown = set(obj) - allowed
    if unknown:
        raise _malformed("unknown field")
    missing = required - set(obj)
    if missing:
        raise _malformed("missing field")


def _str(obj: dict, field: str) -> str:
    value = obj.get(field)
    if not isinstance(value, str):
        raise _malformed(f"field {field} has the wrong type")
    return value


def _bool(obj: dict, field: str) -> bool:
    value = obj.get(field)
    if not isinstance(value, bool):
        raise _malformed(f"field {field} has the wrong type")
    return value


def _int(obj: dict, field: str) -> int:
    value = obj.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _malformed(f"field {field} has the wrong type")
    return value


def _num(obj: dict, field: str) -> float:
    value = obj.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _malformed(f"field {field} has the wrong type")
    return float(value)


def _opt_int(obj: dict, field: str) -> Optional[int]:
    value = obj.get(field)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _malformed(f"field {field} has the wrong type")
    return value


def _str_bounded(obj: dict, field: str, max_len: int) -> str:
    value = obj.get(field)
    if not isinstance(value, str) or len(value) > max_len:
        raise _malformed(f"field {field} has the wrong type")
    return value


def _enum(obj: dict, field: str, allowed: set) -> str:
    value = _str(obj, field)
    if value not in allowed:
        raise _malformed(f"field {field} has the wrong value")
    return value


def validate_status_payload(raw: Any) -> dict:
    """Validate a ``GetStatus`` JSON string; return the canonical dict."""
    obj = _load_object(raw)
    _check_keys(obj, _STATUS_KEYS)
    return {
        "version": _str(obj, "version"),
        "backend": _enum(obj, "backend", _BACKENDS),
        "core_connected": _bool(obj, "core_connected"),
        "running_count": _int(obj, "running_count"),
        "pending_approvals": _int(obj, "pending_approvals"),
        "degraded": _bool(obj, "degraded"),
        "detail": _str_bounded(obj, "detail", contract.MAX_DETAIL_LEN),
        "sequence": _int(obj, "sequence"),
        "updated_at": _num(obj, "updated_at"),
    }


def validate_run_payload(raw: Any) -> dict:
    """Validate a ``GetRunSnapshot`` JSON string; return the canonical dict."""
    obj = _load_object(raw)
    _check_keys(obj, _RUN_KEYS)
    return {
        "run_id": _str(obj, "run_id"),
        "request_id": _str(obj, "request_id"),
        "status": _enum(obj, "status", _RUN_STATUSES),
        "agent_type": _str(obj, "agent_type"),
        "created_at": _num(obj, "created_at"),
        "updated_at": _num(obj, "updated_at"),
        "exit_code": _opt_int(obj, "exit_code"),
        "detail": _str_bounded(obj, "detail", contract.MAX_DETAIL_LEN),
        "sequence": _int(obj, "sequence"),
    }


def validate_approval_payload(raw: Any) -> tuple:
    """Validate an approval JSON string.

    Returns ``(snapshot, challenge)`` where ``challenge`` is the optional
    internal ``challenge`` string (``None`` when absent — the frozen wire
    schema never carries it).  The snapshot dict never contains it.
    """
    obj = _load_object(raw)
    _check_keys(obj, _APPROVAL_KEYS, _APPROVAL_KEYS | {"challenge"})
    challenge = obj.get("challenge")
    if challenge is not None and not isinstance(challenge, str):
        raise _malformed("field challenge has the wrong type")
    snapshot = {
        "approval_id": _str(obj, "approval_id"),
        "run_id": _str(obj, "run_id"),
        "agent_id": _str(obj, "agent_id"),
        "tool": _str(obj, "tool"),
        "risk": _str(obj, "risk"),
        "reason": _str_bounded(obj, "reason", contract.MAX_DETAIL_LEN),
        "created_at": _num(obj, "created_at"),
        "expires_at": _num(obj, "expires_at"),
        "status": _enum(obj, "status", _APPROVAL_STATUSES),
    }
    return snapshot, challenge


def validate_submit_result_payload(raw: Any) -> dict:
    """Validate a ``SubmitTask`` result JSON string."""
    obj = _load_object(raw)
    _check_keys(obj, _SUBMIT_RESULT_KEYS)
    return {
        "request_id": _str(obj, "request_id"),
        "run_id": _str(obj, "run_id"),
    }


def validate_cancel_result_payload(raw: Any) -> dict:
    """Validate a ``CancelRun`` result JSON string."""
    obj = _load_object(raw)
    _check_keys(obj, _CANCEL_RESULT_KEYS)
    return {"cancelled": _bool(obj, "cancelled")}


# --- Transport error classification --------------------------------------------
def _error_text(exc: Exception) -> str:
    parts = [str(exc)]
    message = getattr(exc, "message", None)
    if isinstance(message, str):
        parts.append(message)
    return " ".join(parts)


def classify_transport_error(exc: Exception) -> BridgeClientError:
    """Map a transport exception to a typed client error.

    Remote D-Bus errors surface as ``GDBus.Error:<name>: <message>`` in the
    error text.  A name among the six frozen contract names maps to
    :class:`BridgeRejectedError` (fixed message, server text dropped);
    bus-level failures (no owner, no reply, timeout, service unknown) map
    to :class:`BridgeUnavailableError`.

    Already-classified :class:`BridgeClientError` instances pass through
    unchanged (idempotent) so a second classification call in the client
    roundtrip cannot demote a :class:`BridgeRejectedError` to the
    unavailable fallback.
    """
    if isinstance(exc, BridgeClientError):
        return exc
    text = _error_text(exc)
    match = _REMOTE_ERROR_RE.search(text)
    if match:
        remote_name = match.group(1)
        if remote_name in _REJECTED_MESSAGES:
            return BridgeRejectedError(remote_name, _REJECTED_MESSAGES[remote_name])
        if any(marker in remote_name for marker in _UNAVAILABLE_MARKERS):
            return BridgeUnavailableError(contract.ERROR_UNAVAILABLE, _MSG_UNREACHABLE)
        return BridgeRejectedError(remote_name, "the bridge rejected the request")
    if any(marker in text for marker in _UNAVAILABLE_MARKERS):
        return BridgeUnavailableError(contract.ERROR_UNAVAILABLE, _MSG_UNREACHABLE)
    return BridgeUnavailableError(contract.ERROR_UNAVAILABLE, _MSG_UNREACHABLE)


def _client_invalid_argument() -> BridgeClientError:
    return BridgeClientError(CLIENT_INVALID_ARGUMENT, _MSG_INVALID_ARGUMENT)


# --- Challenge store (memory only) ----------------------------------------------
@dataclass(frozen=True)
class _OpenedApproval:
    """An in-memory, single-use challenge obtained from ``OpenApproval``.

    Never logged, never persisted, never exposed to the UI.
    """

    challenge: str
    expires_at: float


# --- Callback typing ------------------------------------------------------------
Callback = Callable[[Optional[Any], Optional[BridgeClientError]], None]
TransportCallback = Callable[[Optional[tuple], Optional[Exception]], None]


# --- The client -----------------------------------------------------------------
class BridgeClient:
    """Asynchronous, GTK-free client for the six Bridge methods the UI uses.

    ``transport`` must expose::

        call_async(method: str, args: tuple, callback: TransportCallback) -> None

    where the callback receives ``(result_tuple, None)`` on success and
    ``(None, exception)`` on failure.  ``clock`` is injectable for tests.
    """

    def __init__(self, transport: Any, *, clock: Callable[[], float] = time.time):
        self._transport = transport
        self._clock = clock
        # approval_id -> _OpenedApproval.  Process memory only.
        self._opened: dict = {}

    # -- status / runs ----------------------------------------------------------
    def get_status(self, callback: Callback) -> None:
        self._roundtrip("GetStatus", (), validate_status_payload, callback)

    def submit_task(
        self,
        client_request_id: Any,
        agent_type: Any,
        prompt: Any,
        callback: Callback,
        *,
        cwd: Optional[str] = None,
        workspace: Optional[str] = None,
    ) -> None:
        payload = {
            "client_request_id": client_request_id,
            "agent_type": agent_type,
            "prompt": prompt,
            "cwd": cwd,
            "metadata": {"workspace": workspace},
        }
        try:
            normalized = contract.parse_submit_task(contract.dump(payload))
        except (contract.BridgeError, TypeError, ValueError):
            callback(None, _client_invalid_argument())
            return
        self._roundtrip(
            "SubmitTask", (contract.dump(normalized),),
            validate_submit_result_payload, callback,
        )

    def cancel_run(self, run_id: Any, callback: Callback) -> None:
        self._with_run_id("CancelRun", run_id, validate_cancel_result_payload, callback)

    def get_run(self, run_id: Any, callback: Callback) -> None:
        self._with_run_id("GetRunSnapshot", run_id, validate_run_payload, callback)

    # -- approvals ----------------------------------------------------------------
    def open_approval(self, approval_id: Any, callback: Callback) -> None:
        """Open an approval (does *not* imply acceptance).

        On success the response is validated and, if it carries the internal
        ``challenge`` field, the challenge is kept in process memory together
        with the snapshot's ``expires_at``.  The returned snapshot never
        contains the challenge.
        """
        try:
            approval_id = contract.parse_approval_id(approval_id)
        except (contract.BridgeError, TypeError):
            callback(None, _client_invalid_argument())
            return

        def _on_transport(result, error):
            if error is not None:
                callback(None, classify_transport_error(error))
                return
            try:
                snapshot, challenge = validate_approval_payload(result[0])
            except BridgeInvalidResponseError as exc:
                callback(None, exc)
                return
            except Exception:
                callback(None, BridgeInvalidResponseError(
                    CLIENT_INVALID_RESPONSE, _MSG_INVALID_RESPONSE))
                return
            self._opened[approval_id] = _OpenedApproval(
                challenge=challenge if isinstance(challenge, str) else "",
                expires_at=float(snapshot["expires_at"]),
            )
            callback(snapshot, None)

        self._transport.call_async("OpenApproval", (approval_id,), _on_transport)

    def resolve_approval(self, approval_id: Any, accepted: Any, callback: Callback) -> None:
        """Resolve a previously opened approval exactly once.

        The client gate: an in-memory challenge from ``open_approval`` must
        exist and be unexpired, otherwise no ``ResolveApproval`` D-Bus call is
        made at all.  The challenge is consumed (discarded) by this single
        attempt regardless of the outcome — the client never retries; expiry
        and replay are rejected by the Bridge/Core.
        """
        if not isinstance(accepted, bool):
            callback(None, _client_invalid_argument())
            return
        try:
            approval_id = contract.parse_approval_id(approval_id)
        except (contract.BridgeError, TypeError):
            callback(None, _client_invalid_argument())
            return
        opened = self._opened.pop(approval_id, None)
        if opened is None:
            callback(None, ApprovalNotReadyError(
                CLIENT_APPROVAL_NOT_OPENED, _MSG_APPROVAL_NOT_OPENED))
            return
        if self._clock() >= opened.expires_at:
            callback(None, ApprovalNotReadyError(
                CLIENT_APPROVAL_EXPIRED, _MSG_APPROVAL_EXPIRED))
            return
        self._roundtrip(
            "ResolveApproval",
            (approval_id, accepted, opened.challenge),
            validate_approval_payload,
            callback,
        )

    # -- internals -------------------------------------------------------------------
    def _with_run_id(self, method: str, run_id: Any, validate: Any,
                     callback: Callback) -> None:
        try:
            run_id = contract.parse_run_id(run_id)
        except (contract.BridgeError, TypeError):
            callback(None, _client_invalid_argument())
            return
        self._roundtrip(method, (run_id,), validate, callback)

    def _roundtrip(self, method: str, args: tuple, validate: Any,
                   callback: Callback) -> None:
        def _on_transport(result, error):
            if error is not None:
                callback(None, classify_transport_error(error))
                return
            try:
                data = validate(result[0])
            except BridgeInvalidResponseError as exc:
                callback(None, exc)
                return
            except Exception:
                callback(None, BridgeInvalidResponseError(
                    CLIENT_INVALID_RESPONSE, _MSG_INVALID_RESPONSE))
                return
            if method == "ResolveApproval":
                # The resolve response is the (post-decision) approval
                # snapshot; discard any challenge it might carry.
                data = data[0]
            callback(data, None)

        self._transport.call_async(method, args, _on_transport)


# --- Default transport: Gio D-Bus session bus (fully asynchronous) ----------------
class GioDBusTransport:
    """Default transport: async calls on the Gio session bus.

    ``bus`` is injectable (tests / custom bus); ``None`` lazily fetches the
    session bus with ``Gio.bus_get_async``.  No synchronous D-Bus call is
    ever made from this class.
    """

    def __init__(
        self,
        bus_name: str = contract.BUS_NAME,
        object_path: str = contract.OBJECT_PATH,
        interface: str = contract.INTERFACE,
        *,
        bus: Any = None,
    ):
        self._bus_name = bus_name
        self._object_path = object_path
        self._interface = interface
        self._bus = bus

    def call_async(self, method: str, args: tuple,
                   callback: TransportCallback) -> None:
        try:
            from gi.repository import Gio, GLib
        except ImportError:
            callback(None, BridgeUnavailableError(
                contract.ERROR_UNAVAILABLE, "the D-Bus runtime is not available"))
            return
        timeout_ms = int(contract.METHOD_TIMEOUTS.get(method, 10.0) * 1000)

        def _deliver(exc: Exception) -> None:
            callback(None, classify_transport_error(exc))

        def _do_call(connection: Any) -> None:
            fmt = _IN_SIGNATURES.get(method)
            if fmt is None:
                callback(None, BridgeClientError(
                    contract.ERROR_INVALID_ARGUMENT, _MSG_INVALID_ARGUMENT))
                return

            def _on_call(_source: Any, res: Any) -> None:
                try:
                    reply = connection.call_finish(res)
                    unpacked = reply.unpack()
                except Exception as exc:
                    _deliver(exc)
                    return
                if not unpacked:
                    callback(None, BridgeInvalidResponseError(
                        CLIENT_INVALID_RESPONSE, _MSG_INVALID_RESPONSE))
                    return
                callback((unpacked[0],), None)

            if fmt in ("", "()"):
                params = GLib.Variant("()", ())
            else:
                params = GLib.Variant(fmt, tuple(args))
            connection.call_async(
                self._bus_name,
                self._object_path,
                self._interface,
                method,
                params,
                None,
                Gio.DBusCallFlags.NONE,
                timeout_ms,
                None,
                _on_call,
            )

        if self._bus is not None:
            _do_call(self._bus)
            return

        def _on_bus(_source: Any, res: Any) -> None:
            try:
                connection = Gio.bus_get_finish(res)
            except Exception as exc:
                _deliver(exc)
                return
            _do_call(connection)

        Gio.bus_get_async(Gio.BusType.SESSION, None, _on_bus)
