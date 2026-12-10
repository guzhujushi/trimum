"""Local process backend for manually activated workflows and stdio MCP."""

from __future__ import annotations

import asyncio
import os
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping
from uuid import uuid4

from . import sandbox_exec
from .config import Config
from .logger import get_logger
from .resource_controller import (
    CgroupV2Controller,
    ResourceLimits,
    ResourcePolicy,
    _format_cpu_max,
    _format_memory_max,
    default_resource_enforcement,
    resolve_resource_policy,
)

log = get_logger("trimum_core.runtime_process")


@dataclass(frozen=True)
class RuntimeRequest:
    """Constructed by the already authorized local entry point."""

    source: str
    argv: tuple[str, ...]
    cwd: str | None = None
    environment: Mapping[str, str] = field(default_factory=dict, repr=False)
    limits: ResourceLimits = field(default_factory=ResourceLimits)
    request_id: str = field(default_factory=lambda: uuid4().hex)
    policy: ResourcePolicy | None = None


@dataclass
class RuntimeResult:
    request_id: str
    source: str
    process: asyncio.subprocess.Process
    sandbox: str
    seccomp: str
    resource: str

    leaf: Path | None = None
    oom_kills: int | None = None
    high_events: int | None = None
    cpu_max: str = ""
    memory_max: str = ""
    degraded: bool = False
    detail: str = ""

    async def close(self) -> None:
        """Reap the owned POSIX process group, including after leader exit."""
        proc = self.process
        try:
            if self.leaf is not None:
                (self.leaf / "cgroup.kill").write_text("1")
            elif os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            elif proc.returncode is None:
                proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        if self.leaf is not None:
            # cgroup.kill initiates termination. Descendants can outlive wait(pid).
            async with asyncio.timeout(5):
                while "populated 1" in (self.leaf / "cgroup.events").read_text().splitlines():
                    await asyncio.sleep(0.01)
            # Each invocation owns a fresh leaf. Its local counters began at zero.
            controller = CgroupV2Controller(self.leaf.parent.parent)
            counters = (await controller.get_usage(self.leaf.name)).memory_events
            if counters is not None:
                self.oom_kills = counters.get("oom_kill")
                self.high_events = counters.get("high")
            self.leaf.rmdir()


def delegated_root(explicit: str | None = None) -> str | None:
    """Parent of the preconfigured trimum subtree; absent means undelegated."""
    value = explicit or os.environ.get("TRIMUM_DELEGATED_CGROUP_ROOT")
    if not value:
        try:
            value = Config().get("agent_manager.delegated_cgroup_root")
        except Exception:
            return None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


_POLICY_LIMIT_FIELDS = (
    "max_cpu_percent",
    "max_memory_mb",
    "max_file_writes_per_minute",
    "max_network_requests_per_minute",
    "memory_high_bytes",
    "swap_max_bytes",
    "pids_max",
)


def _policy_for_request(request: RuntimeRequest) -> ResourcePolicy:
    """Unified ResourcePolicy for this spawn (R1-11b).

    Old-style call (``policy is None``): ``request.limits`` plus the global
    default enforcement (env > config > soft) — field-for-field equivalent to
    the pre-unification behaviour.  New-style call: the explicit policy is
    layered over the unified resolver (default → env → ``request.limits`` →
    explicit); every layer may only tighten, never loosen.
    """
    enforcement = default_resource_enforcement()
    if request.policy is None:
        return ResourcePolicy(
            enforcement=enforcement,
            limits=request.limits,
            source="request",
        )
    return resolve_resource_policy(
        explicit=request.policy,
        parent=ResourcePolicy(
            enforcement=enforcement,
            limits=request.limits,
            source="request.limits",
            specified=frozenset(_POLICY_LIMIT_FIELDS),
        ),
    )


def _hard_readback_problems(
    prepared: CgroupApplyResult, limits: ResourceLimits
) -> list[str]:
    """③④ hard 读回校验：``limits_verified=True`` 本身不等于证据充分。

    读回为空（内核未回显）或与请求值不一致，都必须按 hard 失败拒绝启动；
    期望值与 ``CgroupV2Controller.prepare_cgroup`` 写入内核的口径同源。
    """
    expected_cpu = _format_cpu_max(limits.max_cpu_percent)
    expected_memory = _format_memory_max(limits.max_memory_mb)
    problems: list[str] = []
    if not prepared.cpu_max:
        problems.append("cpu.max readback empty")
    elif prepared.cpu_max != expected_cpu:
        problems.append(f"cpu.max={prepared.cpu_max!r} expected {expected_cpu!r}")
    if not prepared.memory_max:
        problems.append("memory.max readback empty")
    elif prepared.memory_max != expected_memory:
        problems.append(f"memory.max={prepared.memory_max!r} expected {expected_memory!r}")
    return problems


def _best_effort_remove(leaf: Path) -> None:
    """Remove the just-created run leaf: ``cgroup.kill`` then ``rmdir``, both best-effort.

    ``cgroup.kill`` only signals; ``rmdir`` is retried briefly because
    descendants can outlive the signal.  A final failure is logged, never
    raised — the caller's main error must keep propagating.
    """
    try:
        (leaf / "cgroup.kill").write_text("1")
    except OSError:
        pass
    for _ in range(20):
        try:
            leaf.rmdir()
            return
        except OSError:
            time.sleep(0.05)
    log.warning("run leaf removal failed", path=str(leaf))


async def spawn_local(request: RuntimeRequest, *, stdin, stdout, stderr) -> RuntimeResult:
    plan = sandbox_exec.plan_for(cwd=request.cwd)
    policy = _policy_for_request(request)
    hard = policy.enforcement == "hard"
    legacy = request.policy is None
    root = delegated_root()
    if hard and (not root or not plan.enforcing or not plan.seccomp_enforcing):
        raise sandbox_exec.SandboxError(
            f"{request.source}: required sandbox or delegated cgroup unavailable", plan=plan
        )
    if hard:
        plan.fail_closed = True
        plan.seccomp.fail_closed = True
    env = {
        key: os.environ[key]
        for key in ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "SYSTEMROOT", "WINDIR")
        if key in os.environ
    }
    env.update(request.environment)
    leaf = None
    preexec = None
    cpu_max = ""
    memory_max = ""
    degraded = False
    readback_mismatch = False
    detail = ""
    if root:
        controller = CgroupV2Controller(root)
        try:
            leaf = controller.reserve_run(uuid4().hex)
            prepared = await controller.prepare_cgroup(leaf.name, policy.limits)
            if not prepared.prepared or not os.access(leaf / "cgroup.kill", os.W_OK):
                raise ValueError(prepared.detail or "cannot manage run cgroup")
            problems = _hard_readback_problems(prepared, policy.limits)
            if problems:
                if hard:
                    raise ValueError(
                        "hard limit readback rejected: " + "; ".join(problems)
                    )
                # ⑤ soft 读回不一致：继续运行，但显式标降级（证据 = 读回实值）
                readback_mismatch = True
                degraded = True
                detail = "soft limit readback mismatch: " + "; ".join(problems)
            preexec = controller.preexec_hook(leaf.name)
            cpu_max = prepared.cpu_max
            memory_max = prepared.memory_max
            if not readback_mismatch:
                detail = prepared.detail
        except (OSError, ValueError) as exc:
            if leaf is not None:
                _best_effort_remove(leaf)
                leaf = None
            if hard:
                raise sandbox_exec.SandboxError(str(exc), plan=plan) from exc
            if not legacy:
                degraded = True
                detail = str(exc)
    elif not legacy:
        degraded = True
        detail = "no delegated cgroup root: no pre-execution resource guarantees"

    try:
        proc = await sandbox_exec.spawn_exec(
            plan, *request.argv, cwd=request.cwd, env=env, stdin=stdin, stdout=stdout,
            stderr=stderr, preexec=preexec, close_fds=True, start_new_session=os.name == "posix",
        )
    except BaseException:
        if leaf is not None:
            leaf.rmdir()
        raise
    if leaf is not None:
        resource = (
            "soft:degraded:readback-mismatch"
            if readback_mismatch
            else "cgroup-v2"
        )
    elif legacy:
        resource = "soft:unverified"
    elif root is None:
        resource = "soft:degraded:no-cgroup-root"
    else:
        resource = "soft:degraded:prepare-failed"
    return RuntimeResult(
        request.request_id, request.source, proc, plan.state, plan.seccomp_state,
        resource, leaf,
        cpu_max=cpu_max, memory_max=memory_max, degraded=degraded, detail=detail,
    )
