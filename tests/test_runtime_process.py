"""R1-11b 单元测试：``trimum_core.runtime_process`` 接统一 ResourcePolicy。

纯单元：``CgroupV2Controller`` / ``sandbox_exec.spawn_exec`` / ``plan_for`` /
``delegated_root`` 全部 fake，不依赖真实 cgroup / systemd，CI 与真机同跑。

覆盖：无 policy 旧调用等价（request.limits + 全局默认 enforcement）、
policy 传入后 prepare 用 policy.limits（只收紧）、hard 准备失败/读回不一致
⇒ 不启动且抛 SandboxError + 清理叶组、soft 失败 ⇒ 启动且 degraded 显式、
成功路径 cpu_max/memory_max 与 prepared 读回一致。
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest

import trimum_core.runtime_process as runtime_process
from trimum_core import sandbox_exec
from trimum_core.resource_controller import CgroupApplyResult, ResourceLimits, ResourcePolicy
from trimum_core.runtime_process import RuntimeRequest, spawn_local


class _FakeProcess:
    def __init__(self, pid: int = 4242):
        self.pid = pid
        self.returncode = None
        self.stdin = None

    async def wait(self):
        self.returncode = 0
        return 0

    def kill(self):
        self.returncode = -9


class _FakeSeccomp:
    enforcing = True
    fail_closed = False
    state = "workspace-write"


class _FakePlan:
    enforcing = True
    fail_closed = False
    state = "workspace-write"
    seccomp_state = "workspace-write"
    seccomp = _FakeSeccomp()

    @property
    def seccomp_enforcing(self) -> bool:
        return self.seccomp is not None and self.seccomp.enforcing


class _RecordingPath(Path):
    """记录 cgroup.kill 写入与 rmdir，供清理断言。"""

    events: list[str] = []

    def write_text(self, data, encoding=None):
        _RecordingPath.events.append(f"write:{self.parent.name}/{self.name}")
        return super().write_text(data, encoding=encoding or "utf-8")

    def rmdir(self, *args, **kwargs):
        _RecordingPath.events.append(f"rmdir:{self.name}")
        # 模拟内核 cgroup 目录：rmdir 时内核文件（cgroup.kill）一并消失。
        child = self / "cgroup.kill"
        if child.exists():
            child.unlink()
        return super().rmdir(*args, **kwargs)


class _FakeController:
    """脚本化 prepare_cgroup；记录 reserve/limits/清理。"""

    instances: list["_FakeController"] = []
    next_prepare: CgroupApplyResult | None = None

    def __init__(self, root):
        self.root = Path(root)
        self.prepared_limits: list[ResourceLimits] = []
        self.last_leaf: Path | None = None
        _FakeController.instances.append(self)

    def reserve_run(self, run_id: str) -> Path:
        leaf = _RecordingPath(self.root) / run_id
        leaf.mkdir(parents=True, exist_ok=True)
        Path(leaf / "cgroup.kill").write_text("", encoding="utf-8")
        self.last_leaf = leaf
        return leaf

    async def prepare_cgroup(self, name: str, limits: ResourceLimits) -> CgroupApplyResult:
        self.prepared_limits.append(limits)
        if type(self).next_prepare is not None:
            return type(self).next_prepare
        cpu = (
            f"{int(limits.max_cpu_percent * 1000)} 100000"
            if limits.max_cpu_percent > 0
            else "max 100000"
        )
        memory = (
            str(int(limits.max_memory_mb * 1024 * 1024))
            if limits.max_memory_mb > 0
            else "max"
        )
        return CgroupApplyResult(
            applied=True,
            verified=None,
            limits_verified=True,
            detail="limits verified",
            cpu_max=cpu,
            memory_max=memory,
        )

    def preexec_hook(self, name: str):
        return None


@pytest.fixture
def unit(monkeypatch, tmp_path):
    root = tmp_path / "cgroot"
    root.mkdir()
    _FakeController.instances.clear()
    _FakeController.next_prepare = None
    _RecordingPath.events.clear()

    monkeypatch.setenv("TRIMUM_RESOURCE_ENFORCEMENT", "soft")
    monkeypatch.setattr(runtime_process, "CgroupV2Controller", _FakeController)
    monkeypatch.setattr(runtime_process, "delegated_root", lambda explicit=None: str(root))

    spawned = []

    async def fake_spawn(plan, *argv, **kwargs):
        spawned.append({"argv": argv, "plan": plan, **kwargs})
        return _FakeProcess()

    monkeypatch.setattr(runtime_process.sandbox_exec, "spawn_exec", fake_spawn)
    monkeypatch.setattr(runtime_process.sandbox_exec, "plan_for", lambda cwd=None: _FakePlan())
    return SimpleNamespace(root=root, spawned=spawned, events=_RecordingPath.events)


def _request(**kwargs) -> RuntimeRequest:
    base = dict(source="test", argv=("/bin/true",))
    base.update(kwargs)
    return RuntimeRequest(**base)


def _spawn(request: RuntimeRequest):
    return spawn_local(request, stdin=None, stdout=None, stderr=None)


# ── 无 policy：旧调用逐字段等价 ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_no_policy_keeps_request_limits_and_soft(unit):
    limits = ResourceLimits(max_cpu_percent=120.0, max_memory_mb=333.0)
    result = await _spawn(_request(limits=limits))
    controller = _FakeController.instances[-1]
    assert controller.prepared_limits[0] == limits
    assert unit.spawned and unit.spawned[0]["argv"] == ("/bin/true",)
    assert result.resource == "cgroup-v2"
    assert result.degraded is False
    assert result.cpu_max == "120000 100000"
    assert result.memory_max == str(int(333 * 1024 * 1024))
    assert result.detail == "limits verified"


@pytest.mark.asyncio
async def test_no_policy_global_hard_still_uses_request_limits(unit, monkeypatch):
    monkeypatch.setenv("TRIMUM_RESOURCE_ENFORCEMENT", "hard")
    limits = ResourceLimits(max_cpu_percent=55.0, max_memory_mb=128.0)
    result = await _spawn(_request(limits=limits))
    assert _FakeController.instances[-1].prepared_limits[0] == limits
    assert unit.spawned
    assert result.resource == "cgroup-v2"
    assert result.degraded is False


# ── 显式 policy：默认 → env → request.limits → explicit（只收紧）──────────

@pytest.mark.asyncio
async def test_explicit_policy_tightens_request_limits(unit):
    limits = ResourceLimits(max_cpu_percent=120.0, max_memory_mb=333.0)
    policy = ResourcePolicy(
        limits=ResourceLimits(max_cpu_percent=42.0, max_memory_mb=64.0), source="test",
        specified=frozenset({"max_cpu_percent", "max_memory_mb"}),
    )
    result = await _spawn(_request(limits=limits, policy=policy))
    got = _FakeController.instances[-1].prepared_limits[0]
    assert (got.max_cpu_percent, got.max_memory_mb) == (42.0, 64.0)
    assert result.resource == "cgroup-v2"
    assert result.cpu_max == "42000 100000"
    assert result.memory_max == str(int(64 * 1024 * 1024))


@pytest.mark.asyncio
async def test_unspecified_policy_fields_do_not_loosen_request_limits(unit):
    # 显式 policy 未指定任何字段（specified 为空）：request.limits 只能被
    # 默认值收紧，不得放宽。
    limits = ResourceLimits(max_cpu_percent=120.0, max_memory_mb=333.0)
    await _spawn(_request(limits=limits, policy=ResourcePolicy()))
    got = _FakeController.instances[-1].prepared_limits[0]
    assert (got.max_cpu_percent, got.max_memory_mb) == (80.0, 333.0)


# ── hard：准备失败 / 读回不一致 ⇒ 不启动 + 清理叶组 ────────────────────────

@pytest.mark.asyncio
async def test_hard_prepare_failure_refuses_spawn(unit, monkeypatch):
    monkeypatch.setenv("TRIMUM_RESOURCE_ENFORCEMENT", "hard")
    _FakeController.next_prepare = CgroupApplyResult(
        applied=False, verified=False, limits_verified=False,
        detail="write cpu.max failed",
    )
    with pytest.raises(sandbox_exec.SandboxError):
        await _spawn(_request())
    assert unit.spawned == []
    leaf = _FakeController.instances[-1].last_leaf
    assert leaf is not None and not leaf.exists()
    assert f"write:{leaf.name}/cgroup.kill" in unit.events
    assert f"rmdir:{leaf.name}" in unit.events


@pytest.mark.asyncio
async def test_hard_readback_mismatch_refuses_spawn(unit, monkeypatch):
    monkeypatch.setenv("TRIMUM_RESOURCE_ENFORCEMENT", "hard")
    _FakeController.next_prepare = CgroupApplyResult(
        applied=True, verified=None, limits_verified=False,
        detail="limit readback mismatch: cpu.max='max 100000' expected '80000 100000'",
        cpu_max="max 100000", memory_max="max",
    )
    with pytest.raises(sandbox_exec.SandboxError):
        await _spawn(_request())
    assert unit.spawned == []
    leaf = _FakeController.instances[-1].last_leaf
    assert leaf is not None and not leaf.exists()
    assert f"rmdir:{leaf.name}" in unit.events


@pytest.mark.asyncio
async def test_hard_policy_field_also_refuses(unit, monkeypatch):
    # 显式 policy 的 hard（env 仍是 soft）同样拒绝启动。
    policy = ResourcePolicy(enforcement="hard", source="test")
    _FakeController.next_prepare = CgroupApplyResult(
        applied=False, verified=False, limits_verified=False, detail="boom",
    )
    with pytest.raises(sandbox_exec.SandboxError):
        await _spawn(_request(policy=policy))
    assert unit.spawned == []


@pytest.mark.asyncio
async def test_hard_readback_empty_despite_verified_refuses_spawn(unit, monkeypatch):
    # ③ limits_verified=True 但读回为空（空证据）：prepared 不能单独作数，
    # 仍拒绝启动 + 清理叶组（kill/rmdir 有痕）。
    monkeypatch.setenv("TRIMUM_RESOURCE_ENFORCEMENT", "hard")
    _FakeController.next_prepare = CgroupApplyResult(
        applied=True, verified=None, limits_verified=True,
        detail="limits verified", cpu_max="", memory_max="",
    )
    with pytest.raises(sandbox_exec.SandboxError):
        await _spawn(_request())
    assert unit.spawned == []
    leaf = _FakeController.instances[-1].last_leaf
    assert leaf is not None and not leaf.exists()
    assert f"write:{leaf.name}/cgroup.kill" in unit.events
    assert f"rmdir:{leaf.name}" in unit.events


@pytest.mark.asyncio
async def test_hard_readback_mismatch_despite_verified_refuses_spawn(unit, monkeypatch):
    # ④ limits_verified=True 但读回与请求不一致：同样拒绝启动 + 清理叶组。
    monkeypatch.setenv("TRIMUM_RESOURCE_ENFORCEMENT", "hard")
    _FakeController.next_prepare = CgroupApplyResult(
        applied=True, verified=None, limits_verified=True,
        detail="limits verified", cpu_max="max 100000", memory_max="max",
    )
    with pytest.raises(sandbox_exec.SandboxError):
        await _spawn(_request())
    assert unit.spawned == []
    leaf = _FakeController.instances[-1].last_leaf
    assert leaf is not None and not leaf.exists()
    assert f"rmdir:{leaf.name}" in unit.events


# ── soft：失败仍启动，但 degraded 必须显式 ─────────────────────────────────

@pytest.mark.asyncio
async def test_soft_prepare_failure_still_spawns_degraded(unit):
    # ⑤ 新降级语义只作用于显式 policy：soft 准备失败仍启动 + degraded 显式。
    # （无 policy 的旧调用走旧行为，见 test_legacy_no_root_keeps_old_unverified_behavior。）
    _FakeController.next_prepare = CgroupApplyResult(
        applied=False, verified=False, limits_verified=False,
        detail="no cgroup2 here",
    )
    result = await _spawn(_request(policy=ResourcePolicy(enforcement="soft")))
    assert unit.spawned
    assert result.resource.startswith("soft:degraded:")
    assert result.degraded is True
    assert "no cgroup2 here" in result.detail
    assert result.cpu_max == "" and result.memory_max == ""
    assert result.leaf is None


@pytest.mark.asyncio
async def test_soft_readback_mismatch_still_spawns_degraded(unit):
    # ⑤ soft 读回不一致：继续启动 + degraded 显式 + detail 能区分原因
    # （读回不一致 ≠ 准备失败 ≠ 无 root）；cpu_max/memory_max 填读回实值，
    # 不清理叶组（RuntimeResult.close() 照常）。
    _FakeController.next_prepare = CgroupApplyResult(
        applied=True, verified=None, limits_verified=True,
        detail="mismatch tolerated",
        cpu_max="max 100000", memory_max="max",
    )
    policy = ResourcePolicy(
        enforcement="soft",
        limits=ResourceLimits(max_cpu_percent=80.0, max_memory_mb=512.0),
        specified=frozenset({"max_cpu_percent", "max_memory_mb"}),
    )
    result = await _spawn(_request(policy=policy))
    assert unit.spawned
    assert result.degraded is True
    assert result.resource == "soft:degraded:readback-mismatch"
    assert "readback mismatch" in result.detail
    assert "cpu.max='max 100000' expected '80000 100000'" in result.detail
    assert "memory.max='max' expected '536870912'" in result.detail
    assert result.cpu_max == "max 100000"
    assert result.memory_max == "max"
    assert result.leaf is not None and result.leaf.exists()


@pytest.mark.asyncio
async def test_soft_without_root_is_explicitly_degraded(unit, monkeypatch):
    monkeypatch.setattr(runtime_process, "delegated_root", lambda explicit=None: None)
    result = await _spawn(_request(policy=ResourcePolicy(enforcement="soft")))
    assert unit.spawned
    assert result.resource == "soft:degraded:no-cgroup-root"
    assert result.degraded is True
    assert result.leaf is None
    assert _FakeController.instances == []


@pytest.mark.asyncio
async def test_legacy_no_root_keeps_old_unverified_behavior(unit, monkeypatch):
    # ① 无 policy 旧调用 + 无 cgroup root：与旧 HEAD 逐字段等价
    # （soft:unverified、不 degraded、新增字段全默认值）。
    monkeypatch.setattr(runtime_process, "delegated_root", lambda explicit=None: None)
    result = await _spawn(_request())
    assert unit.spawned
    assert result.resource == "soft:unverified"
    assert result.degraded is False
    assert result.detail == ""
    assert result.cpu_max == "" and result.memory_max == ""
    assert result.leaf is None
