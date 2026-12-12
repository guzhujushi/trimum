"""G1 第二片：Bridge live 接线安全负测（纯单元，不起真实 daemon/socket/D-Bus）。

覆盖 task.md 第四节 / verify.md 第八节对 ``tests/test_desktop_security.py`` 的要求：

* 伪造 caller uid / 假 /proc cgroup marker 调 live 方法 ⇒ Forbidden，
  且 fake RPC **0 次调用**（闸门在任何 core 调用之前，复刻 Gio 壳
  ``_on_method_call`` 的 authorize → handle 顺序）；
* 断线（RpcError / ConnectionError）⇒ Unavailable，不重试轰炸
  （单次方法调用 ≤1 次连接尝试，用工厂计数取证）；
* 重复 ``client_request_id``：同 payload ⇒ 同 run_id（不重复 spawn）；
  异 payload ⇒ Conflict；
* 重复 resolve 同一 approval ⇒ 第二次 Conflict，且底层
  ``approvals.resolve`` 只被调一次；
* 未知 desktop action ⇒ InvalidArgument，不执行任何命令；
  approval snapshot 无 command/cwd/challenge；
* 源码级：``desktop/`` 下不得出现 subprocess / os.system / shell=True
  （只允许经 RpcClient 走 IPC）。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

import pytest

_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import desktop.bridge.contract as contract
import desktop.bridge.live as live
import desktop.bridge.service as service

from trimum_core.ipc_handler import RpcError

# 固定的“受信”身份：uid 与 euid 显式对齐，不依赖跑测试的机器。
GOOD_UID = 1000
GOOD_PID = 424242
MARKER = "trimum-agent"


class FakeRpc:
    """记录 (method, params)；可注入一次性异常模拟断线；不连真实 socket。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.results: dict[str, Any] = {}
        self.raise_next: Optional[Exception] = None

    def set_result(self, method: str, result: Any) -> None:
        self.results[method] = result

    def call(self, method: str, params: Optional[dict[str, Any]] = None) -> Any:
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


def _live_core() -> tuple[live.LiveCore, FakeRpc, dict[str, int]]:
    """LiveCore + fake rpc + 连接尝试计数（factory 每次调用 = 一次连接）。"""
    fake = FakeRpc()
    uses = {"connections": 0}

    def factory() -> FakeRpc:
        uses["connections"] += 1
        return fake

    return live.LiveCore(rpc_factory=factory), fake, uses


def _good_caller() -> contract.Caller:
    return contract.Caller(uid=GOOD_UID, pid=GOOD_PID)


def _make_proc(tmp_path: Path, pid: int, cgroup_text: str) -> Path:
    proc_root = tmp_path / "proc"
    pid_dir = proc_root / str(pid)
    pid_dir.mkdir(parents=True)
    (pid_dir / "cgroup").write_text(cgroup_text, encoding="utf-8")
    return proc_root


def _shell_call(
    svc: service.BridgeService,
    method: str,
    caller: contract.Caller,
    proc_root: Path,
    *args: Any,
    euid: int = GOOD_UID,
) -> str:
    """复刻 Gio 壳 ``_on_method_call`` 的顺序：先 authorize_caller 再 handle。

    闸门拒绝时 handle（即任何 core 方法）根本不会被调到 ⇒ fake RPC 0 次。
    """
    contract.authorize_caller(
        caller,
        euid=euid,
        proc_root=proc_root,
        blocked_markers=(MARKER,),
    )
    return svc.handle(method, *args, caller=caller)


# 1. caller 闸门：伪造 uid / 假 cgroup marker ⇒ Forbidden，0 次 RPC ------------


def test_forged_uid_rejected_before_any_rpc(tmp_path):
    core, fake, uses = _live_core()
    proc_root = _make_proc(tmp_path, GOOD_PID, "0::/user.slice/user-1000.slice\n")
    svc = service.BridgeService(core=core)
    forged = contract.Caller(uid=GOOD_UID + 1, pid=GOOD_PID)
    for method in ("GetCapabilities", "GetStatus"):
        with pytest.raises(contract.BridgeError) as exc:
            _shell_call(svc, method, forged, proc_root)
        assert exc.value.name == contract.ERROR_FORBIDDEN
    assert fake.calls == []
    assert uses["connections"] == 0


def test_delegated_cgroup_marker_rejected_before_any_rpc(tmp_path):
    core, fake, uses = _live_core()
    proc_root = _make_proc(
        tmp_path, GOOD_PID, f"0::/user.slice/{MARKER}/sandbox.slice\n"
    )
    svc = service.BridgeService(core=core)
    with pytest.raises(contract.BridgeError) as exc:
        _shell_call(svc, "GetStatus", _good_caller(), proc_root)
    assert exc.value.name == contract.ERROR_FORBIDDEN
    assert fake.calls == []
    assert uses["connections"] == 0


def test_unreadable_cgroup_fails_closed(tmp_path):
    core, fake, uses = _live_core()
    # 只造了一个 pid 的假 /proc；缺 pid 的 caller 读不到 cgroup ⇒ 拒绝。
    proc_root = _make_proc(tmp_path, GOOD_PID, "0::/user.slice\n")
    svc = service.BridgeService(core=core)
    stranger = contract.Caller(uid=GOOD_UID, pid=GOOD_PID + 7)
    with pytest.raises(contract.BridgeError) as exc:
        _shell_call(svc, "GetStatus", stranger, proc_root)
    assert exc.value.name == contract.ERROR_FORBIDDEN
    assert fake.calls == []
    assert uses["connections"] == 0


def test_matching_uid_and_clean_cgroup_passes_gate(tmp_path):
    core, fake, uses = _live_core()
    proc_root = _make_proc(tmp_path, GOOD_PID, "0::/user.slice/user-1000.slice\n")
    svc = service.BridgeService(core=core)
    result = _shell_call(svc, "GetStatus", _good_caller(), proc_root)
    assert json.loads(result)["backend"] == "live"
    assert uses["connections"] >= 1  # 闸门放行后才会触达 core


# 2. 断线 ⇒ Unavailable，不重试轰炸 ---------------------------------------------


def test_connection_error_maps_unavailable_single_attempt():
    core, fake, uses = _live_core()
    fake.raise_next = ConnectionError("socket dead /run/user/99/trimum.sock")
    with pytest.raises(contract.BridgeError) as exc:
        core.run_snapshot(_good_caller(), "a1")
    assert exc.value.name == contract.ERROR_UNAVAILABLE
    assert "/run/user" not in exc.value.message  # 脱敏：不内嵌异常文本
    assert uses["connections"] == 1  # 单次调用只允许一次连接尝试

    # 下一次调用再允许恰好一次新连接，不做内部重试轰炸
    fake.raise_next = OSError("broken pipe")
    with pytest.raises(contract.BridgeError) as exc2:
        core.run_snapshot(_good_caller(), "a1")
    assert exc2.value.name == contract.ERROR_UNAVAILABLE
    assert uses["connections"] == 2


def test_rpc_error_maps_unavailable_single_attempt():
    core, fake, uses = _live_core()
    fake.raise_next = RpcError(-32000, "core exploded with prompt=SECRET")
    with pytest.raises(contract.BridgeError) as exc:
        core.open_approval(_good_caller(), "p1")
    assert exc.value.name == contract.ERROR_UNAVAILABLE
    assert "SECRET" not in exc.value.message
    assert uses["connections"] == 1


def test_status_degraded_not_raised_on_disconnect():
    core, fake, uses = _live_core()
    fake.raise_next = ConnectionError("down")
    snap = core.status(_good_caller())  # status 不抛，降级返回
    assert snap.core_connected is False
    assert snap.degraded is True
    assert "/run/user" not in snap.detail
    assert uses["connections"] == 1


# 3. client_request_id 幂等 / 冲突 ---------------------------------------------


def test_duplicate_client_request_id_idempotent_and_conflict():
    core, fake, uses = _live_core()
    fake.set_result("agents.spawn", {"agent_id": "a1", "status": "initialized"})
    task = {
        "client_request_id": "r1",
        "agent_type": "codex",
        "prompt": "do the thing",
        "cwd": None,
        "metadata": None,
    }
    first = core.submit_task(_good_caller(), task)
    assert first == {"request_id": "r1", "run_id": "a1"}

    again = core.submit_task(_good_caller(), dict(task))
    assert again == first  # 同 payload ⇒ 同 run_id
    spawns = [m for m, _ in fake.calls if m == "agents.spawn"]
    assert len(spawns) == 1  # 不重复 spawn

    with pytest.raises(contract.BridgeError) as exc:
        core.submit_task(_good_caller(), dict(task, prompt="different payload"))
    assert exc.value.name == contract.ERROR_CONFLICT
    spawns = [m for m, _ in fake.calls if m == "agents.spawn"]
    assert len(spawns) == 1  # 冲突不产生第二次 spawn


# 4. 重复 resolve ⇒ Conflict，底层只调一次 --------------------------------------


def _open_approval_fake(
    fake: FakeRpc,
    approval_id: str,
    challenge: str,
    *,
    tool: str = "shell",
    risk: str = "high",
    reason: str = "rm is destructive",
) -> None:
    fake.set_result(
        "approvals.open",
        {
            "ok": True,
            "challenge": challenge,
            "approval": {
                "id": approval_id,
                "agent_id": "a1",
                "tool": tool,
                "command": "rm -rf /tmp/x",
                "cwd": "/home/u",
                "risk_level": risk,
                "reason": reason,
                "created_at": 1.0,
                "expires_at": 2.0,
                "status": "pending",
            },
        },
    )


def test_duplicate_resolve_conflict_single_rpc():
    core, fake, uses = _live_core()
    _open_approval_fake(fake, "p1", "ch-1")
    core.open_approval(_good_caller(), "p1")
    fake.set_result(
        "approvals.resolve",
        {
            "ok": True,
            "approval": {
                "id": "p1",
                "agent_id": "a1",
                "tool": "shell",
                "risk_level": "high",
                "reason": "rm is destructive",
                "created_at": 1.0,
                "expires_at": 2.0,
                "status": "approved",
            },
        },
    )
    first = core.resolve_approval(_good_caller(), "p1", True, "ch-1")
    assert first.status == "accepted"

    with pytest.raises(contract.BridgeError) as exc:
        core.resolve_approval(_good_caller(), "p1", True, "ch-1")
    assert exc.value.name == contract.ERROR_CONFLICT
    resolves = [c for c in fake.calls if c[0] == "approvals.resolve"]
    assert len(resolves) == 1  # Bridge 侧去重：底层只被调一次


# 5. 未知 action ⇒ InvalidArgument；snapshot 无 command/cwd/challenge -----------


def test_unknown_desktop_action_invalid_argument_no_execution():
    core, fake, uses = _live_core()
    svc = service.BridgeService(core=core)
    with pytest.raises(contract.BridgeError) as exc:
        svc.handle(
            "InvokeDesktopAction",
            json.dumps({"action": "run_command", "cmd": "id"}),
            caller=_good_caller(),
        )
    assert exc.value.name == contract.ERROR_INVALID_ARGUMENT
    assert fake.calls == []  # 不执行、不转发任何命令

    # 已登记的导航 action 只回执，同样 0 次 RPC
    ack = json.loads(
        svc.handle(
            "InvokeDesktopAction",
            json.dumps({"action": "open_run", "run_id": "a1"}),
            caller=_good_caller(),
        )
    )
    assert ack["status"] == "acknowledged"
    assert fake.calls == []


def test_approval_snapshot_has_no_command_cwd_or_challenge():
    core, fake, uses = _live_core()
    _open_approval_fake(fake, "p1", "ch-1")
    snap = core.open_approval(_good_caller(), "p1")
    text = contract.dump(snap)
    data = json.loads(text)
    for key in ("command", "cwd", "challenge", "prompt", "token", "secret"):
        assert key not in data, f"ApprovalSnapshot D-Bus JSON 含 {key!r}"
    assert "rm -rf" not in text
    assert "/home/u" not in text
    assert "ch-1" not in text  # challenge 只留进程内，不落 D-Bus JSON


# 6. 值级脱敏：敏感值嵌入普通字段也必须清洗（task-fix ②/③）----------------------


def test_run_detail_value_level_scrub_ds_probe():
    core, fake, _ = _live_core()
    fake.set_result(
        "events.history",
        [
            {
                "event_type": "agent_event",
                "payload": {
                    "run_id": "a1",
                    "detail": "prompt=SECRET-PROMPT cwd=/home/u/proj command=rm -rf /",
                },
            }
        ],
    )
    fake.set_result(
        "agents.get",
        {"agent_id": "a1", "agent_type": "codex", "status": "running"},
    )
    snap = core.run_snapshot(_good_caller(), "a1")
    detail = snap.detail
    assert "SECRET-PROMPT" not in detail
    assert "/home/u/proj" not in detail
    assert "rm -rf" not in detail
    assert detail  # 清洗后非空
    assert len(detail) <= 500
    assert detail.startswith("agent_event")  # event_type 原样（非敏感值）


def test_run_detail_normal_values_not_mangled():
    core, fake, _ = _live_core()
    fake.set_result(
        "agents.get",
        {"agent_id": "a1", "agent_type": "codex", "status": "running"},
    )
    fake.set_result(
        "events.history",
        [{"event_type": "agent_event",
           "payload": {"run_id": "a1", "detail": "status=running"}}],
    )
    assert core.run_snapshot(_good_caller(), "a1").detail == "agent_event status=running"
    fake.set_result(
        "events.history",
        [{"event_type": "agent_event",
           "payload": {"run_id": "a1", "message": "ratio is 1/2, ok"}}],
    )
    assert core.run_snapshot(_good_caller(), "a1").detail == (
        "agent_event ratio is 1/2, ok"
    )


def test_approval_snapshot_value_level_scrub_ds_probe():
    core, fake, _ = _live_core()
    fake.set_result(
        "approvals.open",
        {
            "ok": True,
            "challenge": "ch-1",
            "approval": {
                "id": "p1",
                "agent_id": "a1",
                "tool": "shell token=abc123",
                "command": "rm -rf /",
                "cwd": "/home/u",
                "risk_level": "high",
                "reason": "command=rm -rf / cwd=/home/u prompt=SECRET-PROMPT",
                "created_at": 1.0,
                "expires_at": 2.0,
                "status": "pending",
            },
        },
    )
    snap = core.open_approval(_good_caller(), "p1")
    text = contract.dump(snap)
    assert "abc123" not in text
    assert "SECRET-PROMPT" not in text
    assert "/home/u" not in text
    assert "rm -rf" not in text
    assert snap.tool == "shell token=<redacted>"
    assert snap.reason == "command=<redacted> cwd=<redacted> prompt=<redacted>"
    assert snap.risk == "high"


def test_approval_snapshot_normal_tool_reason_preserved():
    core, fake, _ = _live_core()
    _open_approval_fake(fake, "p2", "ch-2")
    snap = core.open_approval(_good_caller(), "p2")
    assert snap.tool == "shell"
    assert snap.reason == "rm is destructive"
    assert snap.risk == "high"


def test_approval_snapshot_risk_normalized_or_empty():
    for raw, expected in [
        ("High", "high"),
        (" critical ", "critical"),
        ("LOW", "low"),
        ("weird=1", ""),
        ("", ""),
    ]:
        core, fake, _ = _live_core()
        _open_approval_fake(fake, "p3", "ch-3", risk=raw)
        snap = core.open_approval(_good_caller(), "p3")
        assert snap.risk == expected, (raw, snap.risk)


# 7. 源码级：desktop/ 下不得出现进程执行原语 -------------------------------------


def test_desktop_sources_have_no_process_execution_primitives():
    root = Path(_ROOT) / "desktop"
    py_files = sorted(root.rglob("*.py"))
    assert py_files, "desktop/ 下找不到任何 .py 文件"
    forbidden = ("subprocess", "os.system", "shell=True", "Popen", "os.exec")
    for path in py_files:
        text = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"{path.name} 出现 {token!r}"
