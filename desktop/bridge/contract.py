"""Frozen D-Bus contract for the Trimum Desktop Bridge (G1 slice 1).

This module is the single source of truth for:

* the D-Bus bus name, object path and interface;
* the method / signal signatures and their caller-side timeouts;
* the six D-Bus error names;
* the JSON payload schemas (SubmitTask / RunSnapshot / Status / Approval /
  Capabilities) and their strict validators;
* the idempotency and caller-authentication rules;
* the idle-timeout resolution order (explicit > env > config > default).

Design notes
------------
* Every payload crosses D-Bus as a single ``s`` JSON string so the wire
  signatures never drift when fields are added.  ``contract`` validates the
  structure and field lengths strictly and refuses arbitrary dict passthrough.
* ``contract.py`` must stay importable without PyGObject: nothing at module
  top level imports ``gi`` or ``trimum_core``.  The optional ``gi`` import
  lives in ``service.run_dbus_service`` and the ``trimum_core`` config import
  is deferred (and wrapped) inside ``resolve_idle_timeout``.
* JSON is serialized with ``ensure_ascii=False`` and compact separators; field
  order is not part of the contract.
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

# --- D-Bus identity ---------------------------------------------------------
BUS_NAME = "io.github.guzhujushi.Trimum"
OBJECT_PATH = "/io/github/guzhujushi/Trimum"
INTERFACE = "io.github.guzhujushi.Trimum.Bridge1"

# --- D-Bus error names (exactly these six; do not invent more) --------------
ERROR_INVALID_ARGUMENT = BUS_NAME + ".Error.InvalidArgument"
ERROR_FORBIDDEN = BUS_NAME + ".Error.Forbidden"
ERROR_NOT_FOUND = BUS_NAME + ".Error.NotFound"
ERROR_CONFLICT = BUS_NAME + ".Error.Conflict"
ERROR_UNAVAILABLE = BUS_NAME + ".Error.Unavailable"
ERROR_INTERNAL = BUS_NAME + ".Error.Internal"

# --- Signatures -------------------------------------------------------------
# A D-Bus method signature is the concatenation of the in-arg types followed
# by the out-arg types.  All payloads are a single JSON ``s``.
METHOD_SIGNATURES: dict[str, str] = {
    "GetCapabilities": "s",
    "GetStatus": "s",
    "SubmitTask": "ss",
    "CancelRun": "ss",
    "GetRunSnapshot": "ss",
    "OpenApproval": "ss",
    "ResolveApproval": "sbss",
    "InvokeDesktopAction": "ss",
}

SIGNAL_SIGNATURES: dict[str, str] = {
    "StatusChanged": "s",
    "RunChanged": "s",
    "ApprovalPending": "s",
}

# Caller-side D-Bus timeouts (seconds).  SubmitTask may block on the Core;
# everything else is a fast read/ack.
METHOD_TIMEOUTS: dict[str, float] = {
    "SubmitTask": 30.0,
    "GetCapabilities": 10.0,
    "GetStatus": 10.0,
    "CancelRun": 10.0,
    "GetRunSnapshot": 10.0,
    "OpenApproval": 10.0,
    "ResolveApproval": 10.0,
    "InvokeDesktopAction": 10.0,
}

# --- Limits / timing constants ----------------------------------------------
MAX_PROMPT_LEN = 20000
MAX_CLIENT_REQUEST_ID_LEN = 128
IDEMPOTENCY_TTL_SECONDS = 600.0  # 10 minutes, in-process
DEFAULT_IDLE_TIMEOUT = 60.0
IDLE_TIMEOUT_ENV = "TRIMUM_BRIDGE_IDLE_TIMEOUT"
IDLE_TIMEOUT_CONFIG_KEY = "desktop.bridge.idle_timeout_seconds"
DELEGATED_CGROUP_ENV = "TRIMUM_DELEGATED_CGROUP_ROOT"
DELEGATED_CGROUP_CONFIG_KEY = "desktop.bridge.delegated_cgroup_root"
RUN_START_DELAY_SECONDS = 1.0  # Mock: queued -> running after 1s (time-based)
BRIDGE_VERSION = "0.1.0"

# Backend selection (G1 slice 2): explicit > env > config > "mock".
BACKEND_ENV = "TRIMUM_BRIDGE_BACKEND"
BACKEND_CONFIG_KEY = "desktop.bridge.backend"

# Internal field bounds (not part of the public constant surface).
MAX_ID_LEN = 128
MAX_AGENT_TYPE_LEN = 64
MAX_CWD_LEN = 4096
MAX_WORKSPACE_LEN = 256
MAX_CHALLENGE_LEN = 256
MAX_DETAIL_LEN = 500

_CLIENT_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")


# --- Introspection ----------------------------------------------------------
# Must stay byte-for-byte identical to
# ``desktop/data/io.github.guzhujushi.Trimum.xml`` (the D-Bus activation file
# pair).  The test compares the two directly.
INTROSPECTION_XML = """\
<?xml version="1.0" encoding="UTF-8"?>
<node name="/io/github/guzhujushi/Trimum">
  <interface name="io.github.guzhujushi.Trimum.Bridge1">
    <method name="GetCapabilities">
      <arg name="caps_json" type="s" direction="out"/>
    </method>
    <method name="GetStatus">
      <arg name="status_json" type="s" direction="out"/>
    </method>
    <method name="SubmitTask">
      <arg name="task_json" type="s" direction="in"/>
      <arg name="result_json" type="s" direction="out"/>
    </method>
    <method name="CancelRun">
      <arg name="run_id" type="s" direction="in"/>
      <arg name="result_json" type="s" direction="out"/>
    </method>
    <method name="GetRunSnapshot">
      <arg name="run_id" type="s" direction="in"/>
      <arg name="run_json" type="s" direction="out"/>
    </method>
    <method name="OpenApproval">
      <arg name="approval_id" type="s" direction="in"/>
      <arg name="approval_json" type="s" direction="out"/>
    </method>
    <method name="ResolveApproval">
      <arg name="approval_id" type="s" direction="in"/>
      <arg name="accepted" type="b" direction="in"/>
      <arg name="challenge" type="s" direction="in"/>
      <arg name="approval_json" type="s" direction="out"/>
    </method>
    <method name="InvokeDesktopAction">
      <arg name="action_json" type="s" direction="in"/>
      <arg name="result_json" type="s" direction="out"/>
    </method>
    <signal name="StatusChanged">
      <arg name="status_json" type="s"/>
    </signal>
    <signal name="RunChanged">
      <arg name="run_json" type="s"/>
    </signal>
    <signal name="ApprovalPending">
      <arg name="approval_json" type="s"/>
    </signal>
  </interface>
</node>
"""


# --- Errors -----------------------------------------------------------------
class BridgeError(Exception):
    """Bridge-level error carrying a D-Bus error ``name`` and a safe message.

    ``message`` must never embed filesystem paths, hostnames, stack traces or
    other backend details (see the fail-safe rule in the plan).
    """

    def __init__(self, name: str, message: str):
        super().__init__(message)
        self.name = name
        self.message = message


# --- Caller identity --------------------------------------------------------
@dataclass(frozen=True)
class Caller:
    """A D-Bus caller identified by peer UID and PID (transport-supplied).

    A matching UID is *not* proof of a "real human": the Core remains the
    final authorizer.  See ``authorize_caller``.
    """

    uid: int
    pid: int


# --- Payload schemas --------------------------------------------------------
@dataclass(frozen=True)
class RunSnapshot:
    run_id: str
    request_id: str
    status: str  # queued | running | completed | failed | cancelled
    agent_type: str
    created_at: float
    updated_at: float
    exit_code: Optional[int]
    detail: str  # <= 500 chars, sanitized
    sequence: int


@dataclass(frozen=True)
class ApprovalSnapshot:
    approval_id: str
    run_id: str
    agent_id: str
    tool: str
    risk: str
    reason: str  # <= 500 chars; never command/cwd/prompt/secrets
    created_at: float
    expires_at: float
    status: str  # pending | accepted | rejected | expired


@dataclass(frozen=True)
class StatusSnapshot:
    version: str
    backend: str  # mock | live
    core_connected: bool
    running_count: int
    pending_approvals: int
    degraded: bool
    detail: str  # <= 500 chars
    sequence: int
    updated_at: float


@dataclass(frozen=True)
class Capabilities:
    version: str
    backend: str  # mock | live
    methods: list[str]
    signals: list[str]
    limits: dict[str, Any]


# --- Small validation helpers ----------------------------------------------
def _require_str(value: Any, *, field: str, min_len: int, max_len: int) -> str:
    if not isinstance(value, str):
        raise BridgeError(ERROR_INVALID_ARGUMENT, f"{field} must be a string")
    if len(value) < min_len or len(value) > max_len:
        raise BridgeError(
            ERROR_INVALID_ARGUMENT,
            f"{field} length must be {min_len}..{max_len}",
        )
    return value


def _load_json_object(raw: Any, *, field: str) -> dict[str, Any]:
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")
    if not isinstance(raw, str):
        raise BridgeError(ERROR_INVALID_ARGUMENT, f"{field} payload must be a JSON string")
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        raise BridgeError(ERROR_INVALID_ARGUMENT, f"{field} payload is not valid JSON")
    if not isinstance(obj, dict):
        raise BridgeError(ERROR_INVALID_ARGUMENT, f"{field} payload must be a JSON object")
    return obj


# --- Parsers ----------------------------------------------------------------
def parse_submit_task(raw: str) -> dict[str, Any]:
    """Validate and normalize a ``SubmitTask`` payload.

    Returns the canonical task dict (``cwd`` / ``metadata`` normalized to
    ``None`` when absent).  Rejects unknown top-level keys, missing required
    keys, over-length fields, a malformed ``client_request_id``, any ``..`` in
    ``cwd`` / ``workspace``, and non-absolute ``workspace``.
    """
    obj = _load_json_object(raw, field="SubmitTask")
    allowed = {"client_request_id", "agent_type", "prompt", "cwd", "metadata"}
    unknown = set(obj) - allowed
    if unknown:
        raise BridgeError(
            ERROR_INVALID_ARGUMENT,
            "unknown SubmitTask keys: " + ",".join(sorted(unknown)),
        )
    for required in ("client_request_id", "agent_type", "prompt"):
        if required not in obj:
            raise BridgeError(
                ERROR_INVALID_ARGUMENT,
                f"missing SubmitTask field: {required}",
            )

    client_request_id = obj["client_request_id"]
    if (
        not isinstance(client_request_id, str)
        or not _CLIENT_REQUEST_ID_RE.fullmatch(client_request_id)
    ):
        raise BridgeError(
            ERROR_INVALID_ARGUMENT,
            "client_request_id must match [A-Za-z0-9._:-]{1,128}",
        )

    agent_type = _require_str(
        obj["agent_type"], field="agent_type", min_len=1, max_len=MAX_AGENT_TYPE_LEN
    )
    prompt = _require_str(obj["prompt"], field="prompt", min_len=1, max_len=MAX_PROMPT_LEN)

    cwd = obj.get("cwd")
    if cwd is not None:
        if not isinstance(cwd, str):
            raise BridgeError(ERROR_INVALID_ARGUMENT, "cwd must be a string or null")
        if len(cwd) > MAX_CWD_LEN:
            raise BridgeError(ERROR_INVALID_ARGUMENT, "cwd too long")
        if ".." in cwd:
            raise BridgeError(ERROR_INVALID_ARGUMENT, "cwd must not contain '..'")

    metadata = obj.get("metadata")
    if metadata is not None:
        if not isinstance(metadata, dict):
            raise BridgeError(ERROR_INVALID_ARGUMENT, "metadata must be an object or null")
        if set(metadata) != {"workspace"}:
            raise BridgeError(
                ERROR_INVALID_ARGUMENT,
                "metadata must contain only the 'workspace' key",
            )
        workspace = metadata["workspace"]
        if workspace is not None:
            if not isinstance(workspace, str):
                raise BridgeError(ERROR_INVALID_ARGUMENT, "workspace must be a string or null")
            if len(workspace) > MAX_WORKSPACE_LEN:
                raise BridgeError(ERROR_INVALID_ARGUMENT, "workspace too long")
            if not workspace.startswith("/"):
                raise BridgeError(ERROR_INVALID_ARGUMENT, "workspace must be an absolute path")
            if ".." in workspace:
                raise BridgeError(ERROR_INVALID_ARGUMENT, "workspace must not contain '..'")

    return {
        "client_request_id": client_request_id,
        "agent_type": agent_type,
        "prompt": prompt,
        "cwd": cwd,
        "metadata": metadata,
    }


def parse_cancel_run(raw: str) -> str:
    return _require_str(raw, field="run_id", min_len=1, max_len=MAX_ID_LEN)


def parse_run_id(raw: str) -> str:
    return _require_str(raw, field="run_id", min_len=1, max_len=MAX_ID_LEN)


def parse_approval_id(raw: str) -> str:
    return _require_str(raw, field="approval_id", min_len=1, max_len=MAX_ID_LEN)


def parse_resolve_approval(
    approval_id: str, accepted: bool, challenge: str
) -> tuple[str, bool, str]:
    approval_id = _require_str(approval_id, field="approval_id", min_len=1, max_len=MAX_ID_LEN)
    if not isinstance(accepted, bool):
        raise BridgeError(ERROR_INVALID_ARGUMENT, "accepted must be a boolean")
    challenge = _require_str(challenge, field="challenge", min_len=0, max_len=MAX_CHALLENGE_LEN)
    return approval_id, accepted, challenge


def parse_desktop_action(raw: str) -> dict[str, Any]:
    """Validate an ``InvokeDesktopAction`` payload.

    Only the registered actions are allowed, each with an exact key set:
    ``{"action": "open_run", "run_id": str}`` or
    ``{"action": "open_approval", "approval_id": str}``.
    """
    obj = _load_json_object(raw, field="InvokeDesktopAction")
    action = obj.get("action")
    if action == "open_run":
        if set(obj) != {"action", "run_id"}:
            raise BridgeError(
                ERROR_INVALID_ARGUMENT,
                "open_run must have exactly the keys {action, run_id}",
            )
        run_id = _require_str(obj["run_id"], field="run_id", min_len=1, max_len=MAX_ID_LEN)
        return {"action": "open_run", "run_id": run_id}
    if action == "open_approval":
        if set(obj) != {"action", "approval_id"}:
            raise BridgeError(
                ERROR_INVALID_ARGUMENT,
                "open_approval must have exactly the keys {action, approval_id}",
            )
        approval_id = _require_str(obj["approval_id"], field="approval_id", min_len=1, max_len=MAX_ID_LEN)
        return {"action": "open_approval", "approval_id": approval_id}
    raise BridgeError(ERROR_INVALID_ARGUMENT, "unknown or missing desktop action")


# --- Caller authentication --------------------------------------------------
def authorize_caller(
    caller: Caller,
    *,
    euid: Optional[int] = None,
    proc_root: Path = Path("/proc"),
    blocked_markers: Optional[tuple[str, ...]] = None,
) -> None:
    """Fail-closed caller gate (defense-in-depth).

    Rules:

    * ``caller.uid`` must equal the service ``euid`` (``os.geteuid()`` when
      omitted), else ``Forbidden``.
    * If the peer's ``/proc/<pid>/cgroup`` text contains any blocked marker,
      ``Forbidden``.  Markers default to the value of the
      ``TRIMUM_DELEGATED_CGROUP_ROOT`` env / ``desktop.bridge.delegated_cgroup_root``
      config; when that is empty only ``"trimum-agent"`` is used.

    A matching UID is *not* proof of a real human; the Core is the final
    authorizer.  ``proc_root`` and ``euid`` are injectable so tests can use a
    fake ``/proc``.  A cgroup that cannot be read is treated as a failure
    (fail-safe deny), never a silent pass.
    """
    if euid is None:
        euid = os.geteuid()
    if caller.uid != euid:
        raise BridgeError(ERROR_FORBIDDEN, "caller uid does not match service euid")

    markers = blocked_markers if blocked_markers is not None else _default_blocked_markers()
    cgroup_text = _read_cgroup_text(proc_root, caller.pid)
    for marker in markers:
        if marker and marker in cgroup_text:
            raise BridgeError(ERROR_FORBIDDEN, "caller is inside a delegated cgroup")


def _default_blocked_markers() -> tuple[str, ...]:
    value = os.environ.get(DELEGATED_CGROUP_ENV)
    if value is None or not value.strip():
        value = _read_config_string(DELEGATED_CGROUP_CONFIG_KEY)
    if value is None or not value.strip():
        return ("trimum-agent",)
    return (value.strip(),)


def _read_config_string(key: str) -> Optional[str]:
    value = _read_config_value(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _read_cgroup_text(proc_root: Path, pid: int) -> str:
    path = Path(proc_root) / str(pid) / "cgroup"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        raise BridgeError(ERROR_FORBIDDEN, "cannot read caller cgroup")


# --- Idle timeout -----------------------------------------------------------
def _coerce_positive_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _read_config_value(key: str) -> Any:
    """Read a config value via the Core config, or ``None`` on any failure.

    The ``trimum_core`` import is deferred (and wrapped) so the desktop
    package stays importable when the Core is absent and a broken config
    silently falls through to the default.
    """
    try:
        import trimum_core.config as _cfgmod
    except Exception:
        return None
    try:
        return _cfgmod.Config().get(key)
    except Exception:
        return None


def resolve_idle_timeout(explicit: Optional[float] = None) -> float:
    """Resolve the Bridge idle timeout in seconds.

    Order: explicit argument > ``TRIMUM_BRIDGE_IDLE_TIMEOUT`` env >
    ``desktop.bridge.idle_timeout_seconds`` config > default (60.0).  A
    missing, malformed or non-positive value at any level silently falls
    through to the next level and never raises.
    """
    candidates = (
        explicit,
        os.environ.get(IDLE_TIMEOUT_ENV),
        _read_config_value(IDLE_TIMEOUT_CONFIG_KEY),
    )
    for candidate in candidates:
        value = _coerce_positive_float(candidate)
        if value is not None:
            return value
    return DEFAULT_IDLE_TIMEOUT


def resolve_backend(explicit: Optional[str] = None) -> str:
    """Resolve the Core backend: explicit > TRIMUM_BRIDGE_BACKEND env >
    ``desktop.bridge.backend`` config > ``"mock"``.

    An explicit value is authoritative: ``"mock"`` / ``"live"``
    (case-insensitive, surrounding whitespace ignored) are accepted; any
    other explicit value (non-str, empty, unknown) immediately returns
    ``"mock"`` without consulting env/config.  Only when ``explicit`` is
    ``None`` are env and config consulted in order; a missing or malformed
    value at either level silently falls through to the next level.
    """
    if explicit is not None:
        if isinstance(explicit, str):
            value = explicit.strip().lower()
            if value in ("mock", "live"):
                return value
        return "mock"
    candidates = (
        os.environ.get(BACKEND_ENV),
        _read_config_value(BACKEND_CONFIG_KEY),
    )
    for candidate in candidates:
        if isinstance(candidate, str):
            value = candidate.strip().lower()
            if value in ("mock", "live"):
                return value
    return "mock"


# --- Serialization ----------------------------------------------------------
def dump(payload: Any) -> str:
    """Serialize a payload (dataclass or plain structure) to compact JSON."""
    if dataclasses.is_dataclass(payload) and not isinstance(payload, type):
        payload = dataclasses.asdict(payload)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
