"""AgentManager resource-controller wiring tests."""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from trimum_core.agent_manager import AgentManager
from trimum_core.models import SpawnRequest
from trimum_core.resource_controller import CgroupApplyResult, ResourceLimits


class RecordingController:
    """Minimal ResourceController double for wiring assertions."""

    def __init__(self):
        self.limits = {}
        self.applied = []

    async def get_usage(self, agent_id):
        raise NotImplementedError

    async def check_limits(self, agent_id, usage=None):
        raise NotImplementedError

    async def set_limits(self, agent_id, limits):
        self.limits[agent_id] = limits

    async def get_limits(self, agent_id):
        return ResourceLimits()

    async def apply_cgroup(self, agent_id, pid, limits):
        self.applied.append((agent_id, pid, limits))


class UnenforcedController(RecordingController):
    async def apply_cgroup(self, agent_id, pid, limits):
        self.applied.append((agent_id, pid, limits))
        return CgroupApplyResult(False, False, "cgroup unavailable")


class PreparedController(RecordingController):
    """Controller double that proves hard pre-spawn preparation was used."""

    def __init__(self, marker):
        super().__init__()
        self.marker = marker
        self.prepared = []
        self.killed = []

    async def prepare_cgroup(self, agent_id, limits):
        self.prepared.append((agent_id, limits))
        return CgroupApplyResult(
            applied=True,
            verified=None,
            limits_verified=True,
            detail="fake limits verified before spawn",
        )

    def preexec_hook(self, agent_id):
        target = self.marker

        def _hook():
            import os

            fd = os.open(target, os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                os.write(fd, str(os.getpid()).encode("ascii"))
            finally:
                os.close(fd)

        return _hook

    async def apply_cgroup(self, agent_id, pid, limits):
        self.applied.append((agent_id, pid, limits))
        return CgroupApplyResult(
            applied=True,
            verified=True,
            limits_verified=True,
            detail="fake pid and limits verified after spawn",
        )

    async def kill_cgroup(self, agent_id):
        self.killed.append(agent_id)
        return True


class PostSpawnFailureController(PreparedController):
    async def apply_cgroup(self, agent_id, pid, limits):
        self.applied.append((agent_id, pid, limits))
        return CgroupApplyResult(
            applied=True,
            verified=True,
            limits_verified=False,
            detail="kernel changed memory.max after spawn",
        )


SLEEPER = "import time\nwhile True: time.sleep(0.05)\n"


def write_agent(root, agent_type):
    script = root / agent_type / "main.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(SLEEPER, encoding="utf-8")
    return script


@pytest.mark.asyncio
async def test_spawn_sets_resource_limits(tmp_path):
    """没有 Agent 脚本时只登记：限额照常记录，但不去绑 cgroup。

    ``agents_root`` 必须指向 tmp：否则会读到真实用户目录里的 Agent 脚本，
    测试结果随宿主环境变化（真机上就因此翻车过一次）。
    """
    controller = RecordingController()
    manager = AgentManager(resource_controller=controller, agents_root=str(tmp_path))

    resp = await manager.spawn(SpawnRequest(
        agent_type="demo",
        config={"resource_limits": {"max_memory_mb": 128, "max_cpu_percent": 25}},
    ))

    limits = controller.limits.get(resp.agent_id)
    assert limits is not None
    assert limits.max_memory_mb == 128.0
    assert limits.max_cpu_percent == 25.0
    assert controller.applied == []


@pytest.mark.asyncio
async def test_spawn_applies_cgroup_with_real_pid(tmp_path):
    """有脚本时真实起进程：cgroup 绑的是真实 PID（P1-e 之后的新语义）。"""
    write_agent(tmp_path, "demo")
    controller = RecordingController()
    manager = AgentManager(resource_controller=controller, agents_root=str(tmp_path))

    resp = await manager.spawn(SpawnRequest(
        agent_type="demo",
        config={"resource_limits": {"max_memory_mb": 128, "max_cpu_percent": 25}},
    ))

    try:
        assert resp.pid is not None
        assert controller.applied, "有脚本时应把真实 PID 绑到 cgroup"
        applied_agent_id, applied_pid, applied_limits = controller.applied[0]
        assert applied_agent_id == resp.agent_id
        assert applied_pid == resp.pid
        assert applied_limits.max_memory_mb == 128.0
    finally:
        await manager.stop(resp.agent_id)


@pytest.mark.asyncio
async def test_hard_enforcement_failure_refuses_to_keep_agent_running(tmp_path):
    """hard 模式：无法在启动前准备 cgroup → 根本不启动进程。"""
    write_agent(tmp_path, "demo")
    controller = UnenforcedController()
    manager = AgentManager(resource_controller=controller, agents_root=str(tmp_path))

    resp = await manager.spawn(SpawnRequest(
        agent_type="demo",
        config={"resource_enforcement": "hard"},
    ))

    assert resp.status.value == "failed"
    assert "resource enforcement required" in resp.message
    assert resp.pid is None
    assert controller.applied == []


@pytest.mark.asyncio
async def test_hard_enforcement_prepares_before_spawn_and_cleans_cgroup(tmp_path):
    """hard：准备 → 子进程 preexec 入组 → 启动后读回验证 → stop 清进程树。"""
    write_agent(tmp_path, "demo")
    marker = tmp_path / "preexec.pid"
    controller = PreparedController(str(marker))
    manager = AgentManager(resource_controller=controller, agents_root=str(tmp_path))

    resp = await manager.spawn(SpawnRequest(
        agent_type="demo",
        config={"resource_enforcement": "hard"},
    ))

    try:
        assert resp.status.value == "running"
        assert resp.pid is not None
        assert controller.prepared, "hard 必须先准备并读回 cgroup 限额"
        assert marker.read_text(encoding="ascii") == str(resp.pid)
        assert controller.applied and controller.applied[0][1] == resp.pid
    finally:
        await manager.stop(resp.agent_id)

    assert controller.killed == [resp.agent_id]
    assert not _pid_alive(resp.pid)


@pytest.mark.asyncio
async def test_hard_post_spawn_verification_failure_terminates_process_tree(tmp_path):
    """hard：启动后限额读回不一致 → 终止主进程并清理整个 cgroup。"""
    write_agent(tmp_path, "demo")
    marker = tmp_path / "preexec.pid"
    controller = PostSpawnFailureController(str(marker))
    manager = AgentManager(resource_controller=controller, agents_root=str(tmp_path))

    resp = await manager.spawn(SpawnRequest(
        agent_type="demo",
        config={"resource_enforcement": "hard"},
    ))

    assert resp.status.value == "failed"
    assert "resource enforcement required" in resp.message
    assert resp.pid is not None
    assert not _pid_alive(resp.pid)
    assert controller.killed == [resp.agent_id]


@pytest.mark.asyncio
async def test_soft_enforcement_failure_is_reported_but_keeps_running(tmp_path):
    """soft 模式：允许降级，但 spawn 结果必须显式标注降级。"""
    write_agent(tmp_path, "demo")
    controller = UnenforcedController()
    manager = AgentManager(resource_controller=controller, agents_root=str(tmp_path))

    resp = await manager.spawn(SpawnRequest(agent_type="demo"))

    try:
        assert resp.status.value == "running"
        assert "resource limits degraded" in resp.message
    finally:
        await manager.stop(resp.agent_id)


def _pid_alive(pid: int) -> bool:
    import psutil

    return psutil.pid_exists(pid)


# ---------------------------------------------------------------------------
# R1-10b 第二片：spawn 接线 —— 经 runtime_adapter 附带统一 runtime 证据
# （以下全部为新增用例；上方现有 6 个用例与辅助类原样保留。）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_spawn_exposes_runtime_contract_evidence(tmp_path):
    """接线：响应附带统一 runtime 证据，旧字段与准入判定不变。

    brief 原要求 ``runtime.error == ""``，但冻结真源
    runtime_adapter.spawn_result_contract 恒为 ``error = response.message``；
    此处按真源断言（error == 旧 message），待人工确认。
    """
    import json

    controller = RecordingController()
    manager = AgentManager(
        resource_controller=controller,
        agents_root=str(tmp_path),
        resource_enforcement="soft",
    )

    resp = await manager.spawn(SpawnRequest(
        agent_type="demo",
        config={"resource_limits": {"max_memory_mb": 128, "max_cpu_percent": 25}},
    ))

    assert resp.runtime is not None
    assert resp.runtime.entry == "agent_manager.spawn"
    assert resp.runtime.request_id
    assert resp.runtime.policy.outcome.value == "allow"
    assert resp.runtime.policy.source == "agent_manager.spawn"
    assert resp.runtime.resource.enforcement == "soft"
    assert resp.runtime.resource.requested["max_memory_mb"] == 128.0
    assert resp.runtime.resource.requested["max_cpu_percent"] == 25.0
    assert resp.runtime.resource.verified is None
    assert resp.runtime.resource.degraded is False
    assert resp.runtime.status.value == "running"
    # 冻结契约：error 承载旧 message（与 brief 的 "" 冲突，见 docstring）。
    assert resp.runtime.error == resp.message
    # IPC/HTTP 走 model_dump() 后 JSON 编码，str Enum 必须可序列化。
    assert json.dumps(resp.model_dump())
    assert (
        resp.model_dump(mode="json")["runtime"]["policy"]["outcome"] == "allow"
    )


@pytest.mark.asyncio
async def test_spawn_legacy_fields_are_byte_for_byte_compatible(tmp_path):
    """旧调用方视角：SpawnResponse 前 4 字段与 model_dump(exclude) 形状不变。"""
    from trimum_core.models import SpawnResponse

    controller = RecordingController()
    manager = AgentManager(
        resource_controller=controller,
        agents_root=str(tmp_path),
        resource_enforcement="soft",
    )

    resp = await manager.spawn(SpawnRequest(agent_type="demo"))

    assert list(SpawnResponse.model_fields)[:4] == [
        "agent_id",
        "status",
        "pid",
        "message",
    ]
    assert resp.model_dump(exclude={"runtime"}) == {
        "agent_id": resp.agent_id,
        "status": "initialized",
        "pid": None,
        "message": (
            f"Agent '{resp.agent_id}' registered "
            "(no agent script installed for type 'demo')"
        ),
    }


@pytest.mark.asyncio
async def test_spawn_forwards_request_id_and_source(tmp_path):
    """请求上的 request_id / source 经适配层原样进入证据。"""
    controller = RecordingController()
    manager = AgentManager(
        resource_controller=controller,
        agents_root=str(tmp_path),
        resource_enforcement="soft",
    )

    resp = await manager.spawn(SpawnRequest(
        agent_type="demo",
        request_id="req-1",
        source="cli",
    ))

    assert resp.runtime.request_id == "req-1"
    # 冻结 RuntimeResultContract 不内嵌完整请求契约（无 .request 属性，
    # 只有 request_id）；source 的流向经 policy.source 观察
    # （brief 的 runtime.request.source 在冻结 schema 上不存在）。
    assert resp.runtime.policy.source == "cli"


@pytest.mark.asyncio
async def test_spawn_default_enforcement_comes_from_manager(tmp_path):
    """default_enforcement 真接上 manager 的 resource_enforcement。"""
    controller = RecordingController()
    manager = AgentManager(
        resource_controller=controller,
        agents_root=str(tmp_path),
        resource_enforcement="hard",
    )

    resp = await manager.spawn(SpawnRequest(agent_type="demo"))

    assert resp.status.value == "initialized"
    assert resp.runtime.resource.enforcement == "hard"


@pytest.mark.asyncio
async def test_spawn_uses_adapter_admission(tmp_path, monkeypatch):
    """monkeypatch 模块级 prepare_spawn：证据来自适配层而非自造。"""
    import dataclasses

    from trimum_core import agent_manager
    from trimum_core.runtime_adapter import prepare_spawn as real_prepare_spawn

    def fake_prepare_spawn(request, **kwargs):
        admission = real_prepare_spawn(request, **kwargs)
        return dataclasses.replace(
            admission,
            request=dataclasses.replace(
                admission.request, request_id="sentinel-req"
            ),
        )

    monkeypatch.setattr(agent_manager, "prepare_spawn", fake_prepare_spawn)

    controller = RecordingController()
    manager = AgentManager(
        resource_controller=controller,
        agents_root=str(tmp_path),
        resource_enforcement="soft",
    )

    resp = await manager.spawn(SpawnRequest(agent_type="demo"))

    assert resp.runtime.request_id == "sentinel-req"


@pytest.mark.asyncio
async def test_spawn_runtime_sandbox_evidence_from_launch(tmp_path, monkeypatch):
    """sandbox / seccomp 证据取自 launch 返回体。"""
    from types import SimpleNamespace

    from trimum_core import agent_manager

    script = write_agent(tmp_path, "demo")

    async def fake_launch_agent(agent_id, agent_type, **kwargs):
        return SimpleNamespace(
            process=None,
            pid=None,
            script=script,
            error=None,
            sandbox="landlock",
            seccomp="strict",
        )

    monkeypatch.setattr(agent_manager, "launch_agent", fake_launch_agent)

    controller = RecordingController()
    manager = AgentManager(
        resource_controller=controller,
        agents_root=str(tmp_path),
        resource_enforcement="soft",
    )

    resp = await manager.spawn(SpawnRequest(agent_type="demo"))

    assert resp.runtime.sandbox.sandbox == "landlock"
    assert resp.runtime.sandbox.seccomp == "strict"
    assert resp.runtime.sandbox.enforcing is True
    assert resp.runtime.status.value == "running"


@pytest.mark.asyncio
async def test_spawn_limit_and_duplicate_use_request_stage(tmp_path):
    """容量 / 重复拒绝分别落 resource / request 阶段，旧字段不变。"""
    controller = RecordingController()
    manager = AgentManager(
        max_agents=1,
        resource_controller=controller,
        agents_root=str(tmp_path),
        resource_enforcement="soft",
    )

    first = await manager.spawn(SpawnRequest(agent_type="demo"))
    assert first.status.value == "initialized"
    second = await manager.spawn(SpawnRequest(agent_type="demo"))

    assert second.status.value == "failed"
    assert "Agent limit reached (1)" in second.message
    assert second.runtime.failure_stage.value == "resource"
    assert second.runtime.resource.verified is None

    other = AgentManager(
        resource_controller=RecordingController(),
        agents_root=str(tmp_path),
        resource_enforcement="soft",
    )
    dup_first = await other.spawn(
        SpawnRequest(agent_type="demo", agent_id="dup-agent")
    )
    dup_second = await other.spawn(
        SpawnRequest(agent_type="demo", agent_id="dup-agent")
    )

    assert dup_first.status.value == "initialized"
    assert dup_second.status.value == "failed"
    assert "already exists" in dup_second.message
    assert dup_second.runtime.failure_stage.value == "request"


@pytest.mark.asyncio
async def test_spawn_soft_degradation_is_marked_degraded(tmp_path):
    """soft 降级分支：旧字段不变，证据带 degraded / verified。"""
    write_agent(tmp_path, "demo")
    controller = UnenforcedController()
    manager = AgentManager(
        resource_controller=controller,
        agents_root=str(tmp_path),
        resource_enforcement="soft",
    )

    resp = await manager.spawn(SpawnRequest(agent_type="demo"))

    try:
        assert resp.status.value == "running"
        assert "resource limits degraded" in resp.message
        assert resp.runtime.status.value == "running"
        assert resp.runtime.resource.degraded is True
        assert resp.runtime.resource.verified is False
        assert resp.runtime.failure_class.value == "none"
    finally:
        await manager.stop(resp.agent_id)


@pytest.mark.asyncio
async def test_spawn_hard_failure_uses_resource_stage(tmp_path):
    """hard 准备失败：拒绝理由不变，证据落 resource 阶段。"""
    write_agent(tmp_path, "demo")
    controller = UnenforcedController()
    manager = AgentManager(
        resource_controller=controller,
        agents_root=str(tmp_path),
        resource_enforcement="hard",
    )

    resp = await manager.spawn(SpawnRequest(agent_type="demo"))

    assert resp.status.value == "failed"
    assert "resource enforcement required" in resp.message
    assert resp.pid is None
    assert resp.runtime.status.value == "failed"
    assert resp.runtime.failure_stage.value == "resource"
    assert resp.runtime.failure_class.value == "resource"
    assert resp.runtime.resource.enforcement == "hard"
    assert resp.runtime.resource.verified is None
    assert resp.runtime.resource.degraded is False


# ---------------------------------------------------------------------------
# R1-11a：硬策略读回值与全局策略上限
# ---------------------------------------------------------------------------

class ReadbackController(RecordingController):
    """硬策略控制器：准备/入组都返回 cpu.max / memory.max 实值。"""

    def __init__(self):
        super().__init__()
        self.prepared = []
        self.killed = []

    async def prepare_cgroup(self, agent_id, limits):
        self.prepared.append((agent_id, limits))
        return CgroupApplyResult(
            applied=True,
            verified=None,
            limits_verified=True,
            cpu_max="25000 100000",
            memory_max="134217728",
            detail="limits verified before spawn",
        )

    def preexec_hook(self, agent_id):
        return lambda: None

    async def apply_cgroup(self, agent_id, pid, limits):
        self.applied.append((agent_id, pid, limits))
        return CgroupApplyResult(
            applied=True,
            verified=True,
            limits_verified=True,
            cpu_max="25000 100000",
            memory_max="134217728",
            detail="pid and limits verified after spawn",
        )

    async def kill_cgroup(self, agent_id):
        self.killed.append(agent_id)
        return True


@pytest.mark.asyncio
async def test_spawn_hard_surfaces_kernel_readback_values(tmp_path):
    write_agent(tmp_path, "demo")
    controller = ReadbackController()
    manager = AgentManager(
        resource_controller=controller,
        agents_root=str(tmp_path),
        resource_enforcement="hard",
    )

    resp = await manager.spawn(SpawnRequest(
        agent_type="demo",
        config={"resource_limits": {"max_cpu_percent": 25, "max_memory_mb": 128}},
    ))
    try:
        assert resp.status.value == "running"
        assert resp.runtime.resource.cpu_max == "25000 100000"
        assert resp.runtime.resource.memory_max == "134217728"
        assert resp.runtime.resource.requested["max_cpu_percent"] == 25.0
        assert resp.runtime.resource.requested["max_memory_mb"] == 128.0
        assert controller.prepared
    finally:
        await manager.stop(resp.agent_id)


@pytest.mark.asyncio
async def test_spawn_request_cannot_loosen_manager_policy(tmp_path, monkeypatch):
    import trimum_core.agent_manager as am

    monkeypatch.setattr(
        am,
        "_manager_resource_config",
        lambda explicit: {
            "resource_enforcement": explicit or "soft",
            "resource_limits": {"max_cpu_percent": 50, "max_memory_mb": 256},
        },
    )
    controller = RecordingController()
    manager = AgentManager(
        resource_controller=controller,
        agents_root=str(tmp_path),
        resource_enforcement="soft",
    )
    resp = await manager.spawn(SpawnRequest(
        agent_type="demo",
        config={"resource_limits": {"max_cpu_percent": 90, "max_memory_mb": 1024}},
    ))
    assert resp.status.value == "initialized"
    limits = controller.limits[resp.agent_id]
    assert limits.max_cpu_percent == 50.0
    assert limits.max_memory_mb == 256.0
    assert resp.runtime.resource.requested["max_cpu_percent"] == 50.0
    assert resp.runtime.resource.requested["max_memory_mb"] == 256.0


@pytest.mark.asyncio
async def test_spawn_reads_manager_config_at_spawn_time(tmp_path, monkeypatch):
    import trimum_core.agent_manager as am

    state = {"limits": {"max_cpu_percent": 50, "max_memory_mb": 256}}
    monkeypatch.setattr(
        am,
        "_manager_resource_config",
        lambda explicit: {"resource_limits": dict(state["limits"])},
    )
    controller = RecordingController()
    manager = AgentManager(
        resource_controller=controller,
        agents_root=str(tmp_path),
        resource_enforcement="soft",
    )

    first = await manager.spawn(SpawnRequest(agent_type="demo"))
    state["limits"] = {"max_cpu_percent": 10, "max_memory_mb": 64}
    second = await manager.spawn(SpawnRequest(agent_type="demo"))

    assert controller.limits[first.agent_id].max_cpu_percent == 50.0
    assert controller.limits[first.agent_id].max_memory_mb == 256.0
    assert controller.limits[second.agent_id].max_cpu_percent == 10.0
    assert controller.limits[second.agent_id].max_memory_mb == 64.0


@pytest.mark.asyncio
async def test_spawn_resolves_resource_policy_once(tmp_path, monkeypatch):
    import trimum_core.runtime_adapter as ra

    calls = []
    real = ra.resolve_resource_policy

    def spy(*args, **kwargs):
        calls.append(kwargs.get("source", ""))
        return real(*args, **kwargs)

    monkeypatch.setattr(ra, "resolve_resource_policy", spy)
    manager = AgentManager(
        resource_controller=RecordingController(),
        agents_root=str(tmp_path),
        resource_enforcement="soft",
    )

    await manager.spawn(SpawnRequest(agent_type="demo"))
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# #5 阻断项④：spawn 路径 runtime.resource.detail 补失败原因。
# 三场景各有一个可区分的标记子串（两两不同，对应关系如下）：
#   场景① 无 controller ⇒ "pre-spawn"
#       ⇐ "controller does not support pre-spawn cgroup preparation"
#   场景② 准备失败 ⇒ "preparation failed"
#       ⇐ 准备异常的「类型: 内容」本例为
#       "RuntimeError: cgroup preparation failed: fake memory controller offline"
#       （controller 返回空 detail 时回退文案 "cgroup preparation failed" 同标记）
#   场景③ 读回不一致 ⇒ "assignment could not be verified"
#       ⇐ "cgroup assignment could not be verified"
# ---------------------------------------------------------------------------


class PreparationFailureController(RecordingController):
    """场景② 桩：prepare_cgroup 抛异常（准备失败）。"""

    async def prepare_cgroup(self, agent_id, limits):
        raise RuntimeError(
            "cgroup preparation failed: fake memory controller offline"
        )


class ReadbackMismatchController(RecordingController):
    """场景③ 桩：准备成功，启动后读回不一致（enforced 为 False、detail 空）。"""

    async def prepare_cgroup(self, agent_id, limits):
        return CgroupApplyResult(
            applied=True,
            verified=None,
            limits_verified=True,
            detail="",
        )

    def preexec_hook(self, agent_id):
        return lambda: None

    async def apply_cgroup(self, agent_id, pid, limits):
        return CgroupApplyResult(
            applied=True,
            verified=True,
            limits_verified=False,
            detail="",
        )


@pytest.mark.asyncio
async def test_spawn_detail_no_controller_support(tmp_path):
    """场景①：controller 无 prepare_cgroup ⇒ detail 非空且带 "pre-spawn" 标记。"""
    write_agent(tmp_path, "demo")
    controller = RecordingController()
    manager = AgentManager(
        resource_controller=controller,
        agents_root=str(tmp_path),
        resource_enforcement="hard",
    )

    resp = await manager.spawn(SpawnRequest(agent_type="demo"))

    assert resp.status.value == "failed"
    assert resp.runtime.failure_stage.value == "resource"
    detail = resp.runtime.resource.detail
    assert detail
    assert "pre-spawn" in detail


@pytest.mark.asyncio
async def test_spawn_detail_preparation_failed(tmp_path):
    """场景②：prepare_cgroup 抛异常 ⇒ detail 非空且带 "preparation failed" 标记。"""
    write_agent(tmp_path, "demo")
    manager = AgentManager(
        resource_controller=PreparationFailureController(),
        agents_root=str(tmp_path),
        resource_enforcement="hard",
    )

    resp = await manager.spawn(SpawnRequest(agent_type="demo"))

    assert resp.status.value == "failed"
    assert resp.runtime.failure_stage.value == "resource"
    detail = resp.runtime.resource.detail
    assert detail
    assert "preparation failed" in detail


@pytest.mark.asyncio
async def test_spawn_detail_readback_mismatch(tmp_path):
    """场景③：启动后读回不一致 ⇒ detail 非空且带 "assignment could not be verified" 标记。"""
    write_agent(tmp_path, "demo")
    manager = AgentManager(
        resource_controller=ReadbackMismatchController(),
        agents_root=str(tmp_path),
        resource_enforcement="hard",
    )

    resp = await manager.spawn(SpawnRequest(agent_type="demo"))

    assert resp.status.value == "failed"
    assert resp.runtime.failure_stage.value == "resource"
    detail = resp.runtime.resource.detail
    assert detail
    assert "assignment could not be verified" in detail
