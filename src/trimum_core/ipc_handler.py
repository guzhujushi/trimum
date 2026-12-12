"""IPC handler — JSON-RPC 2.0 over Unix Socket (and TCP fallback).

Defines a lightweight JSON-RPC 2.0 server that accepts connections on
the trimum Core Unix socket and proxies requests to the existing
FastAPI handlers (ToolGateway, AgentManager, EventBus, etc.).

Protocol:
    - Newline-delimited JSON (one request/response per line)
    - Request:  {"jsonrpc":"2.0","id":<int>,"method":"<name>","params":{...}}
    - Response: {"jsonrpc":"2.0","id":<int>,"result":{...}}
    - Error:    {"jsonrpc":"2.0","id":<int>,"error":{"code":<int>,"message":"..."}}
    - Notifications: {"jsonrpc":"2.0","method":"<name>","params":{...}}  (no id, no response)

Supported methods:
    - execute             ->  ToolGateway.execute()
    - execute.check       ->  policy check only
    - agents.list         ->  AgentManager.list()
    - agents.get          ->  AgentManager.get()
    - agents.spawn        ->  AgentManager.spawn()
    - agents.stop         ->  AgentManager.stop()
    - events.history      ->  EventBus.get_history()
    - context.get         ->  ContextManager.list_namespace()
    - context.set         ->  ContextManager.set()
    - health              ->  health check
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import socket as stdlib_socket
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Coroutine, Optional

from pydantic import BaseModel

from .logger import get_logger
from .models import (
    ExecuteRequest,
    ExecuteResponse,
    SpawnRequest,
    SpawnResponse,
    SystemEvent,
    ContextEntry,
)

logger = get_logger("ipc_handler")


class IpcUnavailableError(RuntimeError):
    """IPC 通道起不来、而进程又没有别的入口时抛出（HTTP 被关掉那一种）。

    `ipc_handler` 自己只记错误、不抛：daemon 还开着 HTTP 时，用户仍然有路可走。
    「core.http_enabled=false 且 socket 没起来」才是致命的 —— 那时进程对 systemd
    报 active、实际什么都不提供，只能当场启动失败。
    """


# ── JSON-RPC Error Codes ────────────────────────────────────────

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
METHOD_TIMEOUT = -32001


# ── RPC request/response helpers ────────────────────────────────

def socket_is_live(path: str) -> bool:
    """探测 `path` 上是否真有进程在监听。

    socket 文件存在 ≠ 有服务：进程被 SIGKILL 后会留下无人监听的 stale
    文件。只有 `connect()` 成功才说明有 listener。Windows 无 AF_UNIX，
    恒返回 False。
    """
    if os.name == "nt":
        return False

    probe = stdlib_socket.socket(stdlib_socket.AF_UNIX, stdlib_socket.SOCK_STREAM)
    try:
        probe.settimeout(0.5)
        probe.connect(path)
        return True
    except OSError:
        return False
    finally:
        probe.close()


def make_response(id: int | None, result: Any = None, error: dict | None = None) -> str:
    """Build a JSON-RPC 2.0 response string."""
    resp: dict[str, Any] = {"jsonrpc": "2.0"}
    if id is not None:
        resp["id"] = id
    if error:
        resp["error"] = error
    else:
        resp["result"] = result
    return json.dumps(resp, ensure_ascii=False, default=str) + "\n"


def make_error(id: int | None, code: int, message: str) -> str:
    return make_response(id, error={"code": code, "message": message})


# ── RPC Router ──────────────────────────────────────────────────

Handler = Callable[..., Coroutine[Any, Any, Any]]


class RpcRouter:
    """Simple method-name -> handler dict with validation."""

    def __init__(self) -> None:
        self._handlers: dict[str, Handler] = {}

    def register(self, method: str, handler: Handler | None = None) -> Callable | None:
        """Register a handler by method name.
        Can be used as a decorator: @router.register("health")
        or as a function: router.register("health", handler).
        """
        if handler is not None:
            self._handlers[method] = handler
            return None
        # Decorator mode: return a wrapper that receives the handler function
        def decorator(fn: Handler) -> Handler:
            self._handlers[method] = fn
            return fn
        return decorator

    def get(self, method: str) -> Handler | None:
        return self._handlers.get(method)


# ── Caller identity (approvals.* fail-closed gate) ─────────────────

_DELEGATED_CGROUP_ENV = "TRIMUM_DELEGATED_CGROUP_ROOT"


@dataclass(frozen=True)
class PeerCredentials:
    """对端凭据（pid/uid/gid），来自 AF_UNIX socket 的 SO_PEERCRED。"""

    pid: int
    uid: int
    gid: int


def peer_credentials_from_socket(conn: Any) -> Optional[PeerCredentials]:
    """取 AF_UNIX 连接的对端 ucred；非 Unix socket / 异常 / 平台无
    ``SO_PEERCRED`` ⇒ ``None``（不抛）。"""
    if conn is None:
        return None
    try:
        if conn.family != stdlib_socket.AF_UNIX:
            return None
        raw = conn.getsockopt(
            stdlib_socket.SOL_SOCKET, stdlib_socket.SO_PEERCRED, 12
        )
        pid, uid, gid = struct.unpack("iii", raw)
    except (OSError, AttributeError, ValueError):
        return None
    return PeerCredentials(pid=pid, uid=uid, gid=gid)


_current_peer: contextvars.ContextVar[Optional[PeerCredentials]] = (
    contextvars.ContextVar("trimum_ipc_peer", default=None)
)


def current_peer_credentials() -> Optional[PeerCredentials]:
    """当前连接的对端凭据（``_dispatch_line`` 在 handler 调用期间设置）。"""
    return _current_peer.get()


def _default_blocked_markers() -> tuple[str, ...]:
    # 与 desktop/bridge/contract.py 的 _default_blocked_markers 同口径
    # （Core 不 import desktop 包，两处需保持同步）：
    # env TRIMUM_DELEGATED_CGROUP_ROOT 非空时用其 strip 值，否则 ("trimum-agent",)。
    value = os.environ.get(_DELEGATED_CGROUP_ENV)
    if value is not None and value.strip():
        return (value.strip(),)
    return ("trimum-agent",)


def approval_caller_authorized(
    peer: Optional[PeerCredentials] = None,
    *,
    euid: Optional[int] = None,
    proc_root: Path = Path("/proc"),
    blocked_markers: Optional[tuple[str, ...]] = None,
) -> bool:
    """approvals.* 的调用方身份校验（fail-closed，与 Bridge 侧
    ``contract.authorize_caller`` 同路：SO_PEERCRED pid/uid + cgroup marker）。

    ``peer=None`` 时取 contextvar 当前值（连接建立时由 ``_dispatch_line`` 设置）。
    逐条 fail-closed：无 peer / uid != euid / pid <= 0 / 读不到
    ``/proc/<pid>/cgroup`` / cgroup 文本含任一 blocked marker ⇒ ``False``；
    否则 ``True``。沙箱内 Agent（delegated cgroup）因此不可自批。
    """
    if peer is None:
        peer = _current_peer.get()
    if peer is None:
        return False
    if euid is None:
        euid = os.geteuid()
    if peer.uid != euid:
        return False
    if peer.pid <= 0:
        return False
    try:
        cgroup_text = (Path(proc_root) / str(peer.pid) / "cgroup").read_text()
    except (OSError, ValueError):
        return False
    markers = (
        blocked_markers if blocked_markers is not None else _default_blocked_markers()
    )
    for marker in markers:
        if marker and marker in cgroup_text:
            return False
    return True


# ── IPC Handler ─────────────────────────────────────────────────

class IpcHandler:
    """JSON-RPC 2.0 server over Unix Socket.

    Usage:
        handler = IpcHandler(socket_path="/run/user/1000/trimum.sock")
        handler.router.register("health", lambda: {"status": "ok"})
        asyncio.create_task(handler.start())
    """

    def __init__(
        self,
        socket_path: str,
        *,
        max_conn: int = 5,
        request_timeout: float = 30.0,
        tcp_fallback_port: int | None = None,
    ) -> None:
        self.socket_path = socket_path
        self.max_conn = max_conn
        self.request_timeout = request_timeout
        self.tcp_fallback_port = tcp_fallback_port

        self.router = RpcRouter()

        # 启动时发现 socket 已被别的实例监听 → True（本实例退让，不抢）
        self.socket_held_by_other = False
        # bind 失败的原因（成功为 None）。原先只 warning 一声就咽了，于是
        # 「daemon 报 active、IPC 通道其实不存在」这件事没人知道。
        self.socket_start_error: str | None = None
        self._server: stdlib_socket.socket | None = None
        self._tcp_server: stdlib_socket.socket | None = None

    @property
    def listening(self) -> bool:
        """本进程是否真的在 listen Unix socket（Windows 上恒 False）。

        「文件存在」不算：SIGKILL 会留下 stale 文件。这一位由 `health` 报给
        `trm status`，好让人一眼看出 IPC 通道在不在。
        """
        return self._server is not None

    # ── Lifecycle ──────────────────────────────────────────────

    async def start(self) -> None:
        """Start the Unix Socket server (and optional TCP fallback)."""
        await self._start_unix_socket()
        if self.tcp_fallback_port:
            await self._start_tcp_fallback()

    async def _start_unix_socket(self) -> None:
        if os.name == "nt":
            logger.info("unix_socket_skipped_windows")
            return

        path = self.socket_path
        if os.path.exists(path):
            if socket_is_live(path):
                # 已有实例在监听：无脑 unlink 会把它的 RPC 通道抢走
                # （短命进程 unlink+bind 后自杀 → 客户端静默降级成 HTTP）。
                self.socket_held_by_other = True
                logger.warning(
                    "unix_socket_in_use",
                    path=path,
                    detail="已有进程在监听，本实例拒绝抢占",
                )
                return
            # 无人监听的 stale 文件（进程被 kill 后残留），清理重建
            logger.info("unix_socket_stale_removed", path=path)
            os.unlink(path)

        try:
            parent = os.path.dirname(path)
            if parent:
                # 父目录不存在时 bind() 直接 ENOENT（真机踩过：/run/trimum 没建出来
                # 就静默没有 socket）。能建就建，建不了交给下面的 except 喊出来。
                os.makedirs(parent, exist_ok=True)
            sock = stdlib_socket.socket(
                stdlib_socket.AF_UNIX, stdlib_socket.SOCK_STREAM
            )
            # loop.sock_accept() 只在 debug 模式下校验非阻塞标志：阻塞 socket
            # 会让 accept() 直接卡在事件循环线程里（daemon 整体假死）。
            sock.setblocking(False)
            sock.bind(path)
            sock.listen(self.max_conn)
            os.chmod(path, 0o700)
            self._server = sock
            logger.info("unix_socket_listening", path=path)
        except Exception as e:
            # 这里绝不能再是「warning 一声就完」：socket 起不来 = IPC 整条通道不存在，
            # 而结构化日志落在 JSON 文件里、systemd 只看得到 active —— 只能靠 stderr
            # 冒到 journal，人才会看见。
            self.socket_start_error = str(e)
            logger.error("unix_socket_start_failed", path=path, error=str(e))
            print(
                f"trmd: IPC socket 起不来 —— {path}（{e}）；"
                "客户端会静默降级成 HTTP",
                file=sys.stderr,
            )
            return

        loop = asyncio.get_event_loop()

        async def accept_loop() -> None:
            while True:
                try:
                    conn, addr = await loop.sock_accept(self._server)
                    asyncio.create_task(self._handle_connection(conn, addr))
                except (OSError, AttributeError):
                    break

        asyncio.create_task(accept_loop())

    async def _start_tcp_fallback(self) -> None:
        port = self.tcp_fallback_port
        try:
            sock = stdlib_socket.socket(
                stdlib_socket.AF_INET, stdlib_socket.SOCK_STREAM
            )
            sock.setsockopt(stdlib_socket.SOL_SOCKET, stdlib_socket.SO_REUSEADDR, 1)
            sock.setblocking(False)
            sock.bind(("127.0.0.1", port))
            sock.listen(self.max_conn)
            self._tcp_server = sock
            logger.info("tcp_ipc_listening", port=port)
        except Exception as e:
            logger.warning("tcp_ipc_start_failed", error=str(e))
            return

        loop = asyncio.get_event_loop()

        async def accept_loop() -> None:
            while True:
                try:
                    conn, addr = await loop.sock_accept(self._tcp_server)
                    asyncio.create_task(
                        self._handle_connection(conn, f"tcp:{addr}")
                    )
                except (OSError, AttributeError):
                    break

        asyncio.create_task(accept_loop())

    async def stop(self) -> None:
        """Stop the IPC server and clean up socket file."""
        if self._server:
            self._server.close()
            self._server = None
            if os.path.exists(self.socket_path):
                os.unlink(self.socket_path)
        if self._tcp_server:
            self._tcp_server.close()
            self._tcp_server = None
        logger.info("ipc_handler_stopped")

    # ── Connection handling ────────────────────────────────────

    async def _handle_connection(
        self, conn: stdlib_socket.socket, addr: Any
    ) -> None:
        """Read NDJSON lines, dispatch, write responses."""
        reader = None
        writer = None
        try:
            conn.settimeout(self.request_timeout)
            loop = asyncio.get_event_loop()
            peer = peer_credentials_from_socket(conn)

            buf = b""
            while True:
                try:
                    chunk = await loop.sock_recv(conn, 4096)
                except (OSError, TimeoutError):
                    break
                if not chunk:
                    break
                buf += chunk

                # Process complete lines
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.strip()
                    if not line:
                        continue
                    response = await self._dispatch_line(line, peer=peer)
                    if response:
                        try:
                            await loop.sock_sendall(conn, response.encode("utf-8"))
                        except OSError:
                            break
        except Exception as e:
            logger.debug("ipc_connection_error", error=str(e))
        finally:
            try:
                conn.close()
            except OSError:
                pass

    async def _dispatch_line(
        self, line: bytes, peer: Optional[PeerCredentials] = None
    ) -> str | None:
        """Parse and dispatch a single JSON-RPC request line."""
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return make_error(None, PARSE_ERROR, "Parse error: invalid JSON")

        # Validate structure
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return make_error(
                msg.get("id"), INVALID_REQUEST, "Invalid Request: must be JSON-RPC 2.0"
            )

        method = msg.get("method", "")
        params = msg.get("params", {})
        req_id = msg.get("id")  # None for notifications

        if not method or not isinstance(method, str):
            return make_error(req_id, INVALID_REQUEST, "Method name required")

        # Notifications have no id, no response expected
        is_notification = req_id is None

        # Route
        handler = self.router.get(method)
        if handler is None:
            err = make_error(req_id, METHOD_NOT_FOUND, f"Method not found: {method}")
            return err if not is_notification else None

        token = _current_peer.set(peer)
        try:
            if asyncio.iscoroutinefunction(handler):
                result = await handler(params)
            else:
                result = handler(params)
        except TypeError as e:
            err = make_error(req_id, INVALID_PARAMS, f"Invalid params: {e}")
            return err if not is_notification else None
        except Exception as e:
            logger.exception("rpc_handler_error", method=method)
            err = make_error(req_id, INTERNAL_ERROR, str(e))
            return err if not is_notification else None
        finally:
            _current_peer.reset(token)

        return make_response(req_id, result) if not is_notification else None


# ── JSON-RPC Client (for trimum-client CLI) ─────────────────────

class RpcClient:
    """Synchronous JSON-RPC client for Unix Socket.

    Used by trimum-client CLI and external scripts.
    """

    def __init__(self, socket_path: str, timeout: float = 10.0):
        self.socket_path = socket_path
        self.timeout = timeout

    def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        """Send a JSON-RPC request and wait for response."""
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params or {},
        }
        payload = json.dumps(request, ensure_ascii=False) + "\n"

        sock = stdlib_socket.socket(stdlib_socket.AF_UNIX, stdlib_socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.socket_path)
            sock.sendall(payload.encode("utf-8"))

            # Read response
            buf = b""
            while b"\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk

            line = buf.split(b"\n", 1)[0]
            if not line:
                return None

            response = json.loads(line)
            if "error" in response:
                raise RpcError(
                    response["error"].get("code", -1),
                    response["error"].get("message", "Unknown error"),
                )
            return response.get("result")
        finally:
            sock.close()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        """Send a JSON-RPC notification (fire-and-forget)."""
        request = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params or {},
        }
        payload = json.dumps(request, ensure_ascii=False) + "\n"

        sock = stdlib_socket.socket(stdlib_socket.AF_UNIX, stdlib_socket.SOCK_STREAM)
        sock.settimeout(2.0)
        try:
            sock.connect(self.socket_path)
            sock.sendall(payload.encode("utf-8"))
        finally:
            sock.close()


class RpcError(Exception):
    """JSON-RPC error response."""

    def __init__(self, code: int, message: str):
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")
