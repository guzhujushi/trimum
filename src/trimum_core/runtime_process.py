"""Local process backend for manually activated workflows and stdio MCP."""

from __future__ import annotations

import asyncio
import os
import signal
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping
from uuid import uuid4

from . import sandbox_exec
from .config import Config
from .resource_controller import CgroupV2Controller, ResourceLimits, default_resource_enforcement


@dataclass(frozen=True)
class RuntimeRequest:
    """Constructed by the already authorized local entry point."""

    source: str
    argv: tuple[str, ...]
    cwd: str | None = None
    environment: Mapping[str, str] = field(default_factory=dict, repr=False)
    limits: ResourceLimits = field(default_factory=ResourceLimits)
    request_id: str = field(default_factory=lambda: uuid4().hex)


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


async def spawn_local(request: RuntimeRequest, *, stdin, stdout, stderr) -> RuntimeResult:
    plan = sandbox_exec.plan_for(cwd=request.cwd)
    hard = default_resource_enforcement() == "hard"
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
    if root:
        controller = CgroupV2Controller(root)
        try:
            leaf = controller.reserve_run(uuid4().hex)
            prepared = await controller.prepare_cgroup(leaf.name, request.limits)
            if not prepared.prepared or not os.access(leaf / "cgroup.kill", os.W_OK):
                raise ValueError(prepared.detail or "cannot manage run cgroup")
            preexec = controller.preexec_hook(leaf.name)
        except (OSError, ValueError) as exc:
            if leaf is not None:
                leaf.rmdir()
                leaf = None
            if hard:
                raise sandbox_exec.SandboxError(str(exc), plan=plan) from exc

    try:
        proc = await sandbox_exec.spawn_exec(
            plan, *request.argv, cwd=request.cwd, env=env, stdin=stdin, stdout=stdout,
            stderr=stderr, preexec=preexec, close_fds=True, start_new_session=os.name == "posix",
        )
    except BaseException:
        if leaf is not None:
            leaf.rmdir()
        raise
    return RuntimeResult(
        request.request_id, request.source, proc, plan.state, plan.seccomp_state,
        "cgroup-v2" if leaf else "soft:unverified", leaf,
    )
