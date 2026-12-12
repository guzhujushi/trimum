"""G1 第二片：LiveCore —— 经现有 JSON-RPC/IPC 接 live Core 的 Bridge 后端。

硬约束（task.md / docs/architecture/desktop-bridge.md §11）：

* **不新增绕过 Tool Gateway 的执行通道**：本模块不直接起子进程、不写审批文件；
  所有状态与变更只走 `RpcClient.call` 调现有 IPC（`health` / `agents.*` /
  `approvals.*` / `events.history`）。
* **live 审批必须经 Core RPC**：`resolve_approval` 只调 `approvals.resolve`，
  由 Core 的 ApprovalStore 最终裁决（decided_by="desktop-bridge"）。
* **敏感信息不落 D-Bus**：投影只含冻结 schema 字段；错误消息用固定脱敏串
  （绝不内嵌异常文本 / 路径 / 参数）。
* **不硬编码 socket 路径 / 超时**：显式参数 > Config > 默认值；socket 走
  `trimum_core.config.discover_socket()`；坏配置静默走默认。
* `trimum_core` 在函数内延迟导入：本模块（与整个 `desktop.bridge` 包）在
  Core 缺席的机器上仍可导入，默认 mock 路径完全不依赖 Core。
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from typing import Any, Callable, Optional

from . import contract
from .contract import (
    ApprovalSnapshot,
    BridgeError,
    Caller,
    Capabilities,
    RunSnapshot,
    StatusSnapshot,
)

log = logging.getLogger("desktop.bridge.live")

_BACKEND = "live"
_RPC_TIMEOUT_DEFAULT = 10.0
_RPC_TIMEOUT_CONFIG_KEY = "desktop.bridge.rpc_timeout_seconds"
_SUBMIT_TIMEOUT_CONFIG_KEY = "desktop.bridge.submit_timeout_seconds"
_POLL_EVENT_LIMIT = 50
_DETAIL_MAX_LEN = 500

# Core AgentStatus → Bridge RunSnapshot.status（冻结映射）
_STATUS_MAP = {
    "initialized": "running",
    "waiting_tool": "running",
    "running": "running",
    "completed": "completed",
    "failed": "failed",
    "stopped": "cancelled",
}
_ACTIVE_CORE_STATUSES = ("initialized", "waiting_tool", "running")

# Core 审批 status → Bridge ApprovalSnapshot.status（冻结枚举）
_APPROVAL_STATUS_MAP = {
    "pending": "pending",
    "approved": "accepted",
    "denied": "rejected",
    "expired": "expired",
    "consumed": "accepted",
}

# detail 摘要只取事件 payload 的白名单字符串键（防 command 等敏感字段外泄）
_DETAIL_KEYS = ("detail", "reason", "status", "message")

# 值级脱敏（task-fix ②/③）：敏感键值对 + 裸路径，防敏感值嵌入普通字段外泄。
_SENSITIVE_KEY_RE = re.compile(
    r"(?i)\b(prompt|cwd|command|cmd|token|secret|env|password|passwd|"
    r"api_key|apikey|authorization)"
    r"(\s*[:=]\s*)"
    r"(.*?)"
    r"(?=\s+\w+\s*[:=]|\s*$)"
)
_BARE_PATH_RE = re.compile(r"~/[\w./-]*|/(?:[\w.-]+/)+[\w.-]*")


def _scrub_text(value: str, max_len: int = _DETAIL_MAX_LEN) -> str:
    r"""detail / tool / reason 等自由文本的值级脱敏（键级白名单的纵深）。

    顺序：① 敏感键值对（``key=value`` / ``key: value`` → ``key=<redacted>``，
    值消费到下一个 ``\s+\w+\s*[=:]`` 之前或串尾）；② 裸绝对路径
    （``/a/b``、``~/a`` → ``<path>``，单段如 ``a/b`` / ``/tmp`` 不动）；
    ③ 截断到 ``max_len``。任何输入都不抛。
    """
    text = _SENSITIVE_KEY_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}<redacted>", value
    )
    text = _BARE_PATH_RE.sub("<path>", text)
    return text[:max_len]


# ApprovalSnapshot.risk 只接受冻结枚举（其余一律 ""，防任意文本上 D-Bus）
_RISK_LEVELS = ("low", "medium", "high", "critical")


def _normalize_risk(raw: str) -> str:
    value = raw.strip().lower()
    return value if value in _RISK_LEVELS else ""


def _config_value(key: str) -> Any:
    """读 Core 配置（延迟导入 + 包裹）：任何失败返回 None（静默）。"""
    try:
        import trimum_core.config as _cfgmod
    except Exception:
        return None
    try:
        return _cfgmod.Config().get(key)
    except Exception:
        return None


def _positive_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


class LiveCore:
    """与 MockCore 同接口的 live Core 后端（同一份冻结契约，backend="live"）。

    * `rpc_factory` 注入 client 构造器（测试用 fake）；缺省时
      `RpcClient(str(discover_socket()), timeout=...)`（延迟导入 Core）。
    * client 跨调用复用；任何失败重置缓存，下次调用重连（每次调用最多一次
      连接尝试，不内部重试）。
    * `sequence` 是本 Bridge 侧唯一单调计数器（submit/cancel/resolve 变更 +1），
      不是第二个序列源。
    """

    def __init__(
        self,
        *,
        rpc_factory: Optional[Callable[[], Any]] = None,
        socket_path: Optional[str] = None,
        timeout: Optional[float] = None,
        codex_command: Optional[str] = None,
        submit_timeout: Optional[float] = None,
    ):
        self._lock = threading.RLock()
        self._rpc_factory = rpc_factory
        self._socket_path = socket_path
        self._timeout = (
            _positive_float(timeout)
            or _positive_float(_config_value(_RPC_TIMEOUT_CONFIG_KEY))
            or _RPC_TIMEOUT_DEFAULT
        )
        self._submit_timeout = (
            _positive_float(submit_timeout)
            or _positive_float(_config_value(_SUBMIT_TIMEOUT_CONFIG_KEY))
            or self._timeout
        )
        # 预留的 agent 类型命令来源（显式参数）；本片不构造、不执行任何命令。
        self._codex_command = codex_command
        self._idle_timeout = contract.resolve_idle_timeout(None)
        self._client: Optional[Any] = None
        self._client_timeout: Optional[float] = None
        self._sequence = 0
        self._runs: dict[str, dict[str, str]] = {}
        self._idempotency: dict[str, dict[str, Any]] = {}
        # 挑战只留在 Bridge 进程内（wire schema 无 challenge 字段，冻结）：
        # ResolveApproval 带空 challenge 时由本进程回填最近一次 open 的挑战。
        self._challenges: dict[str, str] = {}
        self._resolved: dict[str, str] = {}
        self._seen_signals: set[tuple[str, str]] = set()

    # -- client 管理 ---------------------------------------------------------

    def _client_for(self, timeout: Optional[float] = None) -> Any:
        if self._rpc_factory is not None:
            if self._client is not None:
                return self._client
            self._client = self._rpc_factory()
            return self._client
        key = self._timeout if timeout is None else timeout
        if self._client is not None and self._client_timeout == key:
            return self._client
        from trimum_core.config import discover_socket
        from trimum_core.ipc_handler import RpcClient

        path = self._socket_path or str(discover_socket())
        self._client = RpcClient(path, timeout=key)
        self._client_timeout = key
        return self._client

    def _reset_client(self) -> None:
        self._client = None
        self._client_timeout = None

    def _call(
        self,
        method: str,
        params: Optional[dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Any:
        """一次 IPC 调用。连接异常 / RpcError ⇒ Unavailable；其它意外 ⇒ Unavailable。

        固定脱敏消息（异常文本可能含路径 / 参数，绝不外带）；每次调用最多一次
        连接尝试，不重试。
        """
        client = self._client_for(timeout)
        try:
            return client.call(method, params or {})
        except BridgeError:
            raise
        except Exception:
            self._reset_client()
            raise BridgeError(contract.ERROR_UNAVAILABLE, "core ipc unreachable")

    # -- queries -------------------------------------------------------------

    def capabilities(self, caller: Caller) -> Capabilities:
        return Capabilities(
            version=contract.BRIDGE_VERSION,
            backend=_BACKEND,
            methods=list(contract.METHOD_SIGNATURES),
            signals=list(contract.SIGNAL_SIGNATURES),
            limits={
                "max_prompt_bytes": contract.MAX_PROMPT_LEN,
                "idle_timeout_seconds": self._idle_timeout,
                "submit_timeout_seconds": self._submit_timeout,
            },
        )

    def status(self, caller: Caller) -> StatusSnapshot:
        running = 0
        pending = 0
        connected = True
        degraded = False
        detail = ""
        try:
            self._call("health", {})
            agents = self._call("agents.list", {})
            approvals = self._call("approvals.list", {})
            if not isinstance(agents, list):
                agents = []
            if not isinstance(approvals, list):
                approvals = []
            running = sum(
                1
                for agent in agents
                if isinstance(agent, dict)
                and agent.get("status") in _ACTIVE_CORE_STATUSES
            )
            pending = len(approvals)
        except BridgeError:
            connected = False
            degraded = True
            running = 0
            pending = 0
            detail = "core unreachable"
        with self._lock:
            return StatusSnapshot(
                version=contract.BRIDGE_VERSION,
                backend=_BACKEND,
                core_connected=connected,
                running_count=running,
                pending_approvals=pending,
                degraded=degraded,
                detail=detail[:_DETAIL_MAX_LEN],
                sequence=self._sequence,
                updated_at=time.time(),
            )

    def run_snapshot(self, caller: Caller, run_id: str) -> RunSnapshot:
        info = self._agent_info(run_id)
        if info is None:
            raise BridgeError(contract.ERROR_NOT_FOUND, "run not found")
        raw_status = str(info.get("status") or "")
        status = _STATUS_MAP.get(raw_status, "running")
        now = time.time()
        try:
            uptime = float(info.get("uptime") or 0.0)
        except (TypeError, ValueError):
            uptime = 0.0
        if status == "completed":
            exit_code: Optional[int] = 0
        else:
            # AgentInfo 无真实退出码字段：按口径用 None，不编造。
            exit_code = None
        with self._lock:
            run = self._runs.get(run_id)
            agent_type = str(info.get("agent_type") or "")
            if not agent_type and run is not None:
                agent_type = run.get("agent_type", "")
            request_id = run.get("request_id", "") if run is not None else ""
            sequence = self._sequence
        return RunSnapshot(
            run_id=run_id,
            request_id=request_id,
            status=status,
            agent_type=agent_type,
            created_at=max(0.0, now - uptime),
            updated_at=now,
            exit_code=exit_code,
            detail=self._latest_detail(run_id)[:_DETAIL_MAX_LEN],
            sequence=sequence,
        )

    def open_approval(self, caller: Caller, approval_id: str) -> ApprovalSnapshot:
        result = self._call("approvals.open", {"approval_id": approval_id})
        if not isinstance(result, dict) or not result.get("ok"):
            error = result.get("error") if isinstance(result, dict) else None
            if error == "not_found":
                raise BridgeError(contract.ERROR_NOT_FOUND, "approval not found")
            if error == "forbidden":
                raise BridgeError(contract.ERROR_FORBIDDEN, "caller is not authorized")
            raise BridgeError(contract.ERROR_INTERNAL, "approval unavailable")
        approval = result.get("approval")
        if not isinstance(approval, dict):
            raise BridgeError(contract.ERROR_INTERNAL, "approval unavailable")
        challenge = result.get("challenge")
        if isinstance(challenge, str) and challenge:
            with self._lock:
                self._challenges[approval_id] = challenge
        # 挑战只留进程内；快照（D-Bus JSON）不含 challenge / command / cwd。
        return self._approval_snapshot(approval_id, approval)

    def invoke_desktop_action(self, caller: Caller, action: dict[str, Any]) -> dict[str, Any]:
        """只回执已登记导航动作；不执行任何命令、不转发任何 D-Bus 调用。"""
        if action.get("action") == "open_run":
            return {
                "action": "open_run",
                "run_id": str(action.get("run_id") or ""),
                "status": "acknowledged",
            }
        return {
            "action": "open_approval",
            "approval_id": str(action.get("approval_id") or ""),
            "status": "acknowledged",
        }

    # -- mutations -----------------------------------------------------------

    def submit_task(self, caller: Caller, task: dict[str, Any]) -> dict[str, str]:
        now = time.time()
        with self._lock:
            self._touch_idempotency(now)
            key = str(task.get("client_request_id") or "")
            entry = self._idempotency.get(key)
            if entry is not None:
                if entry["payload"] == task:
                    return {"request_id": entry["request_id"], "run_id": entry["run_id"]}
                raise BridgeError(
                    contract.ERROR_CONFLICT,
                    "client_request_id reused with a different payload",
                )
            agent_type = str(task.get("agent_type") or "")
            if not agent_type:
                raise BridgeError(contract.ERROR_INVALID_ARGUMENT, "agent_type is required")
            metadata = task.get("metadata")
            workspace: str = ""
            if isinstance(metadata, dict):
                candidate = metadata.get("workspace")
                if isinstance(candidate, str) and candidate:
                    workspace = candidate
            if not workspace:
                cwd = task.get("cwd")
                if isinstance(cwd, str):
                    workspace = cwd
        # 任务经 Core 的 agents.spawn 走 AgentManager → Tool Gateway 全链；
        # env 三键是 Bridge 与 agent 进程之间的约定（IPC 面，同用户 socket）。
        params = {
            "agent_type": agent_type,
            "config": {
                "env": {
                    "TRIMUM_TASK": str(task.get("prompt") or ""),
                    "TRIMUM_WORKSPACE": workspace,
                    "TRIMUM_CLIENT_REQUEST_ID": key,
                }
            },
        }
        try:
            result = self._call("agents.spawn", params, timeout=self._submit_timeout)
        except BridgeError:
            raise
        agent_id = result.get("agent_id") if isinstance(result, dict) else None
        if not isinstance(agent_id, str) or not agent_id:
            raise BridgeError(contract.ERROR_INTERNAL, "spawn did not return an agent id")
        request_id = key
        run_id = agent_id  # 回执口径：run_id = Core 返回的 agent_id
        with self._lock:
            self._runs[run_id] = {"request_id": request_id, "agent_type": agent_type}
            self._idempotency[key] = {
                "payload": dict(task),
                "request_id": request_id,
                "run_id": run_id,
                "expires_at": now + contract.IDEMPOTENCY_TTL_SECONDS,
            }
            self._sequence += 1
        return {"request_id": request_id, "run_id": run_id}

    def cancel_run(self, caller: Caller, run_id: str) -> dict[str, bool]:
        info = self._agent_info(run_id)
        if info is None:
            raise BridgeError(contract.ERROR_NOT_FOUND, "run not found")
        status = str(info.get("status") or "")
        if status == "stopped":
            raise BridgeError(contract.ERROR_CONFLICT, "run already cancelled")
        if status not in _ACTIVE_CORE_STATUSES:
            raise BridgeError(contract.ERROR_CONFLICT, "run already finished")
        result = self._call("agents.stop", {"agent_id": run_id})
        if not (isinstance(result, dict) and bool(result.get("success"))):
            raise BridgeError(contract.ERROR_CONFLICT, "core refused the stop")
        with self._lock:
            self._sequence += 1
        return {"cancelled": True}

    def resolve_approval(
        self, caller: Caller, approval_id: str, accepted: bool, challenge: str
    ) -> ApprovalSnapshot:
        if not isinstance(accepted, bool):
            raise BridgeError(contract.ERROR_INVALID_ARGUMENT, "accepted must be a boolean")
        with self._lock:
            if approval_id in self._resolved:
                raise BridgeError(contract.ERROR_CONFLICT, "approval already resolved")
            effective = (
                challenge
                if isinstance(challenge, str) and challenge
                else self._challenges.get(approval_id, "")
            )
        result = self._call(
            "approvals.resolve",
            {
                "approval_id": approval_id,
                "accepted": accepted,
                "challenge": effective,
            },
        )
        if not isinstance(result, dict) or not result.get("ok"):
            error = result.get("error") if isinstance(result, dict) else None
            name_by_error = {
                "forbidden": contract.ERROR_FORBIDDEN,
                "conflict": contract.ERROR_CONFLICT,
                "not_found": contract.ERROR_NOT_FOUND,
            }
            message_by_error = {
                "forbidden": "challenge verification failed",
                "conflict": "approval is not pending",
                "not_found": "approval not found",
            }
            raise BridgeError(
                name_by_error.get(error, contract.ERROR_INTERNAL),
                message_by_error.get(error, "internal bridge error"),
            )
        approval = result.get("approval")
        if not isinstance(approval, dict):
            raise BridgeError(contract.ERROR_INTERNAL, "internal bridge error")
        with self._lock:
            self._resolved[approval_id] = str(approval.get("status") or "")
            self._challenges.pop(approval_id, None)
        return self._approval_snapshot(approval_id, approval)

    # -- signals -------------------------------------------------------------

    def poll_once(self) -> list[tuple[str, str]]:
        """拉一次 `events.history`，返回新出现的 (信号名, id)。

        * 只产出冻结的 `RunChanged` / `ApprovalPending` 两种信号。
        * 进程内按 (信号, id) 去重：无变化 ⇒ []。
        * 绝不抛：任何失败返回 []（仅记日志），不拖垮 D-Bus 方法与主循环。
        """
        try:
            events = self._call("events.history", {"limit": _POLL_EVENT_LIMIT})
        except Exception as exc:  # noqa: BLE001 —— 信号轮询失败必须静默
            log.debug("live_bridge_poll_failed: %s", type(exc).__name__)
            return []
        if not isinstance(events, list):
            return []
        signals: list[tuple[str, str]] = []
        for event in events:
            if not isinstance(event, dict):
                continue
            payload = event.get("payload")
            if not isinstance(payload, dict):
                continue
            run_ref = payload.get("run_id") or payload.get("agent_id")
            approval_ref = payload.get("approval_id")
            if isinstance(run_ref, str) and run_ref:
                candidate = ("RunChanged", run_ref)
            elif isinstance(approval_ref, str) and approval_ref:
                candidate = ("ApprovalPending", approval_ref)
            else:
                continue
            with self._lock:
                if candidate in self._seen_signals:
                    continue
                self._seen_signals.add(candidate)
            signals.append(candidate)
        return signals

    # -- internals -----------------------------------------------------------

    def _agent_info(self, run_id: str) -> Optional[dict[str, Any]]:
        info = self._call("agents.get", {"agent_id": run_id})
        return info if isinstance(info, dict) else None

    def _latest_detail(self, run_id: str) -> str:
        """最近一条该 run 事件的脱敏摘要（白名单键，<=500 字符）。"""
        try:
            events = self._call("events.history", {"limit": _POLL_EVENT_LIMIT})
        except Exception:
            return ""
        if not isinstance(events, list):
            return ""
        for event in reversed(events):  # newest last ⇒ 倒序取第一条命中
            if not isinstance(event, dict):
                continue
            payload = event.get("payload")
            if not isinstance(payload, dict):
                continue
            if payload.get("run_id") != run_id and payload.get("agent_id") != run_id:
                continue
            event_type = str(event.get("event_type") or "")
            parts = [event_type] if event_type else []
            for key in _DETAIL_KEYS:
                value = payload.get(key)
                if isinstance(value, str) and value:
                    parts.append(value)
                    break
            return _scrub_text(" ".join(parts))
        return ""

    @staticmethod
    def _approval_snapshot(
        approval_id: str, approval: dict[str, Any]
    ) -> ApprovalSnapshot:
        """Core 审批记录 → 冻结 ApprovalSnapshot（不含 command/cwd/challenge）。"""
        agent_id = str(approval.get("agent_id") or "")
        created_at = _positive_float(approval.get("created_at")) or 0.0
        expires_at = _positive_float(approval.get("expires_at")) or 0.0
        raw_status = str(approval.get("status") or "")
        return ApprovalSnapshot(
            approval_id=str(approval.get("id") or approval_id),
            run_id=agent_id,
            agent_id=agent_id,
            tool=_scrub_text(str(approval.get("tool") or "")),
            risk=_normalize_risk(str(approval.get("risk_level") or "")),
            reason=_scrub_text(str(approval.get("reason") or "")),
            created_at=created_at,
            expires_at=expires_at,
            status=_APPROVAL_STATUS_MAP.get(raw_status, "pending"),
        )

    def _touch_idempotency(self, now: float) -> None:
        for key in [
            key
            for key, entry in self._idempotency.items()
            if entry["expires_at"] <= now
        ]:
            del self._idempotency[key]
