"""``run_agent``（子 Agent 运行器：看管 + 资源上限 + 用量回传）测试。

口径：所有用例**真调用** ``run_agent``（只断言字符串拼法会失去判别力）。
cgroup 包装口径用注入的 ``systemd_ok`` / ``killer`` 覆盖，不真跑 systemd。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from trimum_core import sandbox_limits
from trimum_core import agent_launcher
from trimum_core.agent_launcher import (
    LaunchResult,
    agent_log_dir,
    run_agent,
    usage_path_for,
)

USAGE_WRITER = '''
import json, os
path = os.environ.get("TRIMUM_AGENT_USAGE_PATH")
with open(path, "w", encoding="utf-8") as fh:
    json.dump({"steps": 3, "tokens": 120}, fh)
'''

NO_USAGE = "import sys\nsys.exit(0)\n"

BAD_JSON = '''
import os
with open(os.environ["TRIMUM_AGENT_USAGE_PATH"], "w", encoding="utf-8") as fh:
    fh.write("{not json")
'''

STRING_STEPS = '''
import json, os
with open(os.environ["TRIMUM_AGENT_USAGE_PATH"], "w", encoding="utf-8") as fh:
    json.dump({"steps": "3", "tokens": 120}, fh)
'''

SLEEPER = "import time\ntime.sleep(30)\n"


# 本轮红线探针：工作区外写**必须**失败（成功 ⇒ exit(4)），并回传 usage
LANDLOCK_PROBE = """
import json, os, sys
agent_id = os.environ.get('TRIMUM_AGENT_ID')
expected_cwd = os.path.dirname(os.path.abspath(__file__))
if not agent_id or os.getcwd() != expected_cwd:
    sys.exit(3)
try:
    with open(os.environ['TRIMUM_PROBE_OUTSIDE'], 'w', encoding='utf-8') as fh:
        fh.write('x')
except OSError:
    pass
else:
    sys.exit(4)
with open(os.environ['TRIMUM_AGENT_USAGE_PATH'], 'w', encoding='utf-8') as fh:
    json.dump({'steps': 1, 'tokens': 1}, fh)
"""


def write_landlock_probe(root, tag):
    """写探针脚本，返回 (脚本目录, 工作区外探针文件)。

    探针路径取 ``$HOME/.trimum-landlock-probe-<tag>``：它**不在**任何默认写根里
    （写根只有 ``~/.trimum`` / ``~/.local/share/trimum`` / ``/tmp`` 等），
    但用户本来就能写 ⇒ 写不进去只可能是 Landlock 在起作用（判据有效）。
    """
    script_dir = root / "worker"
    script = script_dir / "main.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(LANDLOCK_PROBE, encoding="utf-8")
    outside = Path.home() / f".trimum-landlock-probe-{tag}"
    if outside.exists():
        outside.unlink()
    return script_dir, outside


def write_agent(root, agent_type, body):
    script = root / agent_type / "main.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(body, encoding="utf-8")
    return script


class _ArgvProbe:
    """包一层 sandbox_exec.spawn_exec，记录真派生的 argv（用于验证 cgroup 包装）。"""

    def __init__(self, sandbox_exec_module):
        self._mod = sandbox_exec_module
        self._real = sandbox_exec_module.spawn_exec
        self.argvs = []

    async def __call__(self, plan, *argv, **kwargs):
        self.argvs.append(list(argv))
        return await self._real(plan, *argv, **kwargs)


class TestUsagePath:
    def test_usage_path_for(self, tmp_path):
        expected = agent_log_dir(tmp_path) / "a1.usage.json"
        assert usage_path_for("a1", tmp_path) == expected
        assert expected.parent == agent_log_dir(tmp_path)
        assert expected.name == "a1.usage.json"


class TestUsageReporting:
    @pytest.mark.asyncio
    async def test_normal_usage_round_trip(self, tmp_path):
        write_agent(tmp_path, "demo", USAGE_WRITER)
        run = await run_agent("u1", "demo", base=tmp_path, cgroup=False)

        assert run.usage_path == usage_path_for("u1", tmp_path)
        assert run.usage_reported is True
        assert run.steps_used == 3
        assert run.tokens_used == 120
        assert run.returncode == 0
        assert run.timed_out is False
        assert run.terminated is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "body",
        [
            pytest.param(NO_USAGE, id="missing-file"),
            pytest.param(BAD_JSON, id="bad-json"),
            pytest.param(STRING_STEPS, id="steps-is-string"),
        ],
    )
    async def test_invalid_usage_not_reported(self, tmp_path, body):
        write_agent(tmp_path, "demo", body)
        # 不许抛异常；坏/缺的 usage 一律不回填
        run = await run_agent("u2", "demo", base=tmp_path, cgroup=False)

        assert run.usage_reported is False
        assert run.steps_used is None
        assert run.tokens_used is None


class TestTimeoutTermination:
    @pytest.mark.asyncio
    async def test_timeout_actually_kills_process(self, tmp_path):
        write_agent(tmp_path, "sleeper", SLEEPER)
        run = await run_agent(
            "s1", "sleeper", base=tmp_path, cgroup=False, timeout=0.5
        )
        pid = run.launch.process.pid

        assert run.timed_out is True
        assert run.terminated is True
        assert run.returncode is not None
        # 进程真的没了（不只信标志位）
        await asyncio.sleep(0.1)
        try:
            os.kill(pid, 0)
            alive = True
        except ProcessLookupError:
            alive = False
        assert alive is False


class TestCgroupWrapping:
    """cgroup 包装口径：①② 用 ``build_command`` 纯产物校验（不依赖本机有没有 systemd-run），
    ③（killer 序列）用真派生的长命进程校验。都不真跑 systemd。"""

    def test_cgroup_command_shape(self):
        from trimum_core import sandbox_limits as sl

        base_argv = [sys.executable, "/tmp/worker/main.py", "w1"]
        cmd = sl.build_command(base_argv, agent_name="worker", systemd_ok=True)
        unit = sl.unit_name("worker")

        # ① 状态 + 单元名
        assert cmd.state == "systemd"
        assert cmd.unit == unit == "trimum-agent-worker.service"

        # ② argv 前缀 + -p 里含 MemoryMax=
        assert list(cmd.argv)[:7] == [
            "systemd-run", "--user", "--quiet", "--wait", "--pipe",
            "--collect", f"--unit={unit}",
        ]
        assert "MemoryMax=" in " ".join(cmd.argv)
        # 传入的原始 argv 被原样保留在 `--` 之后
        assert list(cmd.argv)[-len(base_argv):] == base_argv

    @pytest.mark.asyncio
    async def test_cgroup_killer_sequence_on_timeout(self, tmp_path, monkeypatch):
        """超时时走注入的 killer：TERM 先、宽限后 KILL。

        ``systemd_ok=True`` 让 ``build_command`` 真产出包装 argv + 单元名（校验 ①②），
        但**不真跑 systemd**（本机能跑 systemd-run 也会因无 user 会话秒退）：
        spawn_exec 的 spy 改用一个独立的长命真实进程，让 ``run_agent`` 真等到超时、
        真触发终止流程，从而校验注入 killer 的 (unit, signal) 序列。
        """
        import trimum_core.agent_launcher as al
        from trimum_core import sandbox_exec

        write_agent(tmp_path, "worker", SLEEPER)  # 让 base_argv 里的脚本路径存在
        # 记录真派生的 argv（来自 build_command 的包装），校验 cgroup 口径
        recorded_argv = []
        kill_argv = []
        real_spawn = sandbox_exec.spawn_exec

        unit = sandbox_limits.unit_name("worker")
        script_dir = tmp_path / "worker"
        base_argv = [sys.executable, str(script_dir / "main.py"), "w1"]

        class _LongLived:
            """挂起的协程 ⇒ wait() 永远不返回 ⇒ run_agent 必然超时走终止流程。"""

            def __init__(self):
                self.pid = os.getpid()
                self.returncode = None
                self._done = asyncio.Event()

            def terminate(self):
                pass

            def kill(self):
                self._done.set()

            async def wait(self):
                await self._done.wait()
                return self.returncode

        long_lived = _LongLived()
        calls = []

        async def spy_spawn(plan, *argv, **kwargs):
            # 记包装 argv；agent 本体用挂起进程模拟长命（不跑 systemd-run 二进制）。
            # 注入 killer 优先 ⇒ 终止信号不该走到 spawn_exec 的 systemctl 派生
            assert not (argv and argv[0] == "systemctl"), "注入 killer 时默认派生不该被触发"
            recorded_argv.append(list(argv))
            return long_lived

        monkeypatch.setattr(sandbox_exec, "spawn_exec", spy_spawn)

        # 注入的 killer 仍然优先（签名 (unit, signal_name) 不变），并顺手结束挂起进程
        async def fake_killer(unit_, signal_name):
            calls.append((unit_, signal_name))
            if signal_name == "KILL":
                long_lived.kill()
                long_lived.returncode = -9

        run = await run_agent(
            "w1",
            "worker",
            base=tmp_path,
            timeout=2.0,
            terminate_grace=0.3,
            cgroup=True,
            systemd_ok=True,
            killer=fake_killer,
        )

        # ② 真派生的 argv 确实是 systemd-run 包装，且 `--` 之后是「单元内 Layer K 施加 + agent 本体」
        assert recorded_argv
        assert recorded_argv[0][:7] == [
            "systemd-run", "--user", "--quiet", "--wait", "--pipe",
            "--collect", f"--unit={unit}",
        ]
        assert "MemoryMax=" in " ".join(recorded_argv[0])
        assert "SystemCallFilter" not in " ".join(recorded_argv[0])
        inner = recorded_argv[0][recorded_argv[0].index("--") + 1:]
        # U2-H：单元内 argv 外层包 ``env -i`` 前缀（清掉用户管理器会话环境）
        assert inner[:2] == ["env", "-i"]
        inner = inner[inner.index(sys.executable):]
        assert inner[:4] == [sys.executable, "-m", "trimum_core.sandbox_exec", "--profile"]
        assert inner[inner.index("--") + 1:] == base_argv, "单元内最终 exec 的必须是 agent 本体"
        # 缺陷 1/2 回归钉：TRIMUM_ 变量透传 + 工作目录钉在脚本目录
        assert "--setenv=TRIMUM_AGENT_ID=w1" in recorded_argv[0]
        assert f"--setenv=TRIMUM_AGENT_USAGE_PATH={usage_path_for('w1', tmp_path)}" in recorded_argv[0]
        assert f"--working-directory={script_dir}" in recorded_argv[0]
        # argv 顺序固定：--working-directory 与 --setenv 都排在 -p 之前、-- 之前
        wd_idx = recorded_argv[0].index(f"--working-directory={script_dir}")
        setenv_idx = recorded_argv[0].index("--setenv=TRIMUM_AGENT_ID=w1")
        first_p = next(i for i, a in enumerate(recorded_argv[0]) if a == "-p")
        sep_idx = recorded_argv[0].index("--")
        assert wd_idx < setenv_idx < first_p < sep_idx

        # ③ 超时走注入 killer，TERM 先、宽限后 KILL
        assert run.limits_state == "systemd"
        assert run.unit == unit
        assert run.timed_out is True
        assert run.terminated is True
        assert run.returncode is not None
        signals = [sig for (_u, sig) in calls]
        units = {u for (u, _s) in calls}
        assert units == {unit}
        assert signals[0] == "TERM"
        assert signals.index("TERM") < signals.index("KILL")
        # 注入 killer 优先：终止全程没走默认派生（kill_argv 恒空，spy 里另断言）
        assert kill_argv == []

    @pytest.mark.asyncio
    async def test_cgroup_argv_wraps_layer_k(self, tmp_path, monkeypatch):
        """cgroup 档 argv 口径：systemd-run 包装里必须再包一层「单元内 Layer K 施加」。

        不然 Landlock/seccomp 只施在 ``systemd-run`` 身上，真正的 agent 由 systemd
        重新 fork ⇒ 边界静默失效却仍上报已隔离（本轮修的就是它）。
        """
        from trimum_core import sandbox_exec

        script_dir = tmp_path / "worker"
        script = write_agent(tmp_path, "worker", NO_USAGE)
        recorded = []
        real_spawn = sandbox_exec.spawn_exec

        async def spy(plan, *argv, **kwargs):
            recorded.append(list(argv))
            return await real_spawn(plan, "/bin/true", **kwargs)

        monkeypatch.setattr(sandbox_exec, "spawn_exec", spy)
        run = await run_agent(
            "w3", "worker", base=tmp_path, timeout=5.0, cgroup=True, systemd_ok=True,
        )

        assert recorded, "cgroup 档必须真派生一次"
        argv = recorded[0]
        assert argv[0] == "systemd-run"
        assert "SystemCallFilter" not in " ".join(argv), "单元上不许再有第二套 syscall 口径"
        assert "--setenv=TRIMUM_AGENT_ID=w3" in argv
        assert f"--working-directory={script_dir}" in argv

        inner = argv[argv.index("--") + 1:]
        # U2-H：单元内 argv 外层包 ``env -i`` 前缀（清掉用户管理器会话环境）
        assert inner[:2] == ["env", "-i"]
        inner = inner[inner.index(sys.executable):]
        sep = inner.index("--")
        head, tail = inner[:sep], inner[sep + 1:]
        assert head[:4] == [sys.executable, "-m", "trimum_core.sandbox_exec", "--profile"]
        assert "--cwd" in head and str(script_dir) in head
        assert "--seccomp" in head
        assert "--write" in head, "单元内写面必须显式转录（含 usage 目录）"
        assert str(usage_path_for("w3", tmp_path).parent) in head
        assert tail == [sys.executable, str(script), "w3"]

        assert run.limits_state == "systemd"
        assert run.unit == sandbox_limits.unit_name("worker")

    @pytest.mark.asyncio
    async def test_default_killer_uses_kill_whom_all(self, tmp_path, monkeypatch):
        """默认 killer（不注入）在 cgroup 档超时时，argv 必须含 ``--kill-whom=all``。

        用 monkeypatch 抓 ``sandbox_exec.spawn_exec`` 实参，**别真杀东西**：
        ``_kill_unit`` 改走 spawn_exec 派生 systemctl，spy 把它转回真进程并记录 argv；
        agent 本体用挂起进程模拟长命，TERM/KILL 轮次真实走一遍。
        """
        import trimum_core.agent_launcher as al
        from trimum_core import sandbox_exec

        write_agent(tmp_path, "worker", SLEEPER)
        unit = sandbox_limits.unit_name("worker")
        real_spawn = sandbox_exec.spawn_exec

        class _LongLived:
            def __init__(self):
                self.pid = os.getpid()
                self.returncode = None
                self._done = asyncio.Event()

            def terminate(self):
                pass

            def kill(self):
                self._done.set()

            async def wait(self):
                await self._done.wait()
                return self.returncode

        long_lived = _LongLived()
        kill_argv = []

        async def spy_spawn(plan, *argv, **kwargs):
            if argv and argv[0] == "systemctl":
                kill_argv.append(list(argv))
                # TERM 轮：systemctl 不会杀挂起协程，放行让轮次走完；
                # KILL 轮：顺手结束挂起进程，避免测试悬挂
                if "--signal=KILL" in argv:
                    long_lived.kill()
                return await real_spawn(plan, *argv, **kwargs)
            return long_lived

        monkeypatch.setattr(sandbox_exec, "spawn_exec", spy_spawn)

        run = await run_agent(
            "w2", "worker", base=tmp_path, timeout=0.5,
            terminate_grace=0.2, cgroup=True, systemd_ok=True,
        )

        assert run.timed_out is True
        assert run.terminated is True
        assert run.unit == unit
        # 默认 killer 的 argv 必须含 --kill-whom=all（TERM、KILL 各一次）
        assert len(kill_argv) >= 2
        for argv in kill_argv:
            assert argv[0] == "systemctl"
            assert "--kill-whom=all" in argv
            assert unit in argv
        assert kill_argv[0][3] == "--signal=TERM"
        assert kill_argv[1][3] == "--signal=KILL"

    @pytest.mark.asyncio
    @pytest.mark.skipif(
        not sandbox_limits.systemd_available(),
        reason="systemd-run 不可用（本测试需在 systemd 真机上跑）",
    )
    async def test_cgroup_real_run_env_and_cwd(self, tmp_path):
        """真跑 systemd-run：TRIMUM_AGENT_ID / cwd 正确，且**工作区外写被拒**。

        子脚本写不到 TRIMUM_AGENT_ID、cwd 不对 ⇒ exit(3)；工作区外写得进去 ⇒ exit(4)。
        这两条合起来才证明「Layer K 在单元内真施上了」（本轮红线）。
        """
        script_dir, outside = write_landlock_probe(tmp_path, "cgroup")
        try:
            run = await run_agent(
                "real1", "worker", base=tmp_path, cgroup=True,
                extra_env={"TRIMUM_PROBE_OUTSIDE": str(outside)},
            )
        finally:
            leaked = outside.exists()
            if leaked:
                outside.unlink()
        assert not leaked, "cgroup 档：工作区外的写必须被 Landlock 拒绝"
        assert run.usage_reported is True
        assert run.returncode == 0

    @pytest.mark.asyncio
    async def test_no_cgroup_real_run_same_boundary(self, tmp_path):
        """cgroup=False 档必须是同一套边界（两条路不许一个严一个松）。"""
        script_dir, outside = write_landlock_probe(tmp_path, "nocgroup")
        try:
            run = await run_agent(
                "real2", "worker", base=tmp_path, cgroup=False,
                extra_env={"TRIMUM_PROBE_OUTSIDE": str(outside)},
            )
        finally:
            leaked = outside.exists()
            if leaked:
                outside.unlink()
        assert not leaked, "非 cgroup 档：工作区外的写必须被 Landlock 拒绝"
        assert run.usage_reported is True
        assert run.returncode == 0


class TestStartupFailure:
    @pytest.mark.asyncio
    async def test_missing_script_returns_error(self, tmp_path):
        run = await run_agent("g1", "ghost", base=tmp_path, cgroup=False)
        assert run.error
        assert "not found" in run.error
        assert run.returncode is None
        assert run.usage_reported is False


class TestUsageDirInWriteRoots:
    def test_plan_includes_usage_dir(self, tmp_path):
        from trimum_core import sandbox_exec

        usage_dir = str(usage_path_for("w1", tmp_path).parent)
        plan = sandbox_exec.plan_for(
            cwd=str(tmp_path),
            extra_write=[usage_dir],
        )
        assert usage_dir in plan.write_roots


class TestSpawnPointInvariants:
    """S2 架构红线自检（本文件内）：agent_launcher 不许留自己的派生通道，
    plan_for 只许出现一次。口径与 ``tests/test_sandbox_exec.py::TestNoBypass`` 一致，
    但不去动那个文件。"""

    @staticmethod
    def _launcher_text():
        here = Path(__file__).resolve().parent
        return (here / ".." / "src" / "trimum_core" / "agent_launcher.py").read_text(
            encoding="utf-8"
        )

    def test_no_direct_subprocess_spawn_in_launcher(self):
        text = self._launcher_text()
        assert "create_subprocess" not in text

    def test_single_plan_for_in_launcher(self):
        text = self._launcher_text()
        assert text.count("sandbox_exec.plan_for(") == 1


# ---------- 接线片：预算真叫停（E7 第 4 片后半）----------

OVER_BUDGET_SCRIPT = '''
import json, os, time
path = os.environ["TRIMUM_AGENT_USAGE_PATH"]
with open(path, "w", encoding="utf-8") as fh:
    json.dump({"steps": 5, "tokens": 50}, fh)
time.sleep(30)
'''

SMALL_USAGE_SCRIPT = '''
import json, os
path = os.environ["TRIMUM_AGENT_USAGE_PATH"]
with open(path, "w", encoding="utf-8") as fh:
    json.dump({"steps": 1, "tokens": 1}, fh)
'''

CORRUPT_AFTER_USAGE_SCRIPT = '''
import json, os, time
path = os.environ["TRIMUM_AGENT_USAGE_PATH"]
with open(path, "w", encoding="utf-8") as fh:
    json.dump({"steps": 5, "tokens": 50}, fh)
time.sleep(0.5)  # 先让看管方轮询读到这份合法 usage，再改成坏 JSON
with open(path, "w", encoding="utf-8") as fh:
    fh.write("{oops")
time.sleep(30)
'''


class _TinyBudget:
    """鸭子类型预算（别 import delegation）。"""

    def __init__(self, steps, tokens):
        self.steps = steps
        self.tokens = tokens


class TestBudgetStop:
    @pytest.mark.asyncio
    async def test_budget_stops_child(self, tmp_path):
        write_agent(tmp_path, "worker", OVER_BUDGET_SCRIPT)
        run = await run_agent(
            "b1", "worker", base=tmp_path, cgroup=False,
            budget=_TinyBudget(2, 20), timeout=0,
            usage_poll=0.05, terminate_grace=0.3,
        )
        pid = run.launch.process.pid
        assert run.budget_exhausted is True
        assert run.terminated is True
        assert run.timed_out is False
        assert run.steps_used == 5
        assert run.usage_reported is True
        await asyncio.sleep(0.1)
        try:
            os.kill(pid, 0)
            alive = True
        except ProcessLookupError:
            alive = False
        assert alive is False

    @pytest.mark.asyncio
    async def test_budget_not_exceeded_keeps_running(self, tmp_path):
        write_agent(tmp_path, "worker", SMALL_USAGE_SCRIPT)
        run = await run_agent(
            "b2", "worker", base=tmp_path, cgroup=False,
            budget=_TinyBudget(20, 200), timeout=0, usage_poll=0.05,
        )
        assert run.budget_exhausted is False
        assert run.returncode == 0

    @pytest.mark.asyncio
    async def test_seen_usage_fallback_after_kill(self, tmp_path):
        write_agent(tmp_path, "worker", CORRUPT_AFTER_USAGE_SCRIPT)
        run = await run_agent(
            "b3", "worker", base=tmp_path, cgroup=False,
            budget=_TinyBudget(2, 20), timeout=0,
            usage_poll=0.05, terminate_grace=0.3,
        )
        assert run.budget_exhausted is True
        assert run.usage_reported is True
        assert run.steps_used == 5


class TestBudgetPureFuncs:
    def test_budget_ceilings(self):
        from trimum_core.agent_launcher import _budget_ceilings

        assert _budget_ceilings(None) == (None, None)
        assert _budget_ceilings(_TinyBudget(2, 3)) == (2, 3)
        assert _budget_ceilings({"steps": 2}) == (2, None)
        assert _budget_ceilings({"steps": 2, "tokens": 5}) == (2, 5)
        assert _budget_ceilings({"steps": "3", "tokens": True}) == (None, None)
        assert _budget_ceilings(_TinyBudget(0, 0)) == (None, None)
        assert _budget_ceilings({"steps": True}) == (None, None)

    def test_over_budget(self):
        from trimum_core.agent_launcher import _over_budget

        # 等于不算超
        assert _over_budget(5, 50, 5, 50) is False
        # 严格大于才算超
        assert _over_budget(6, 50, 5, 50) is True
        assert _over_budget(5, 51, 5, 50) is True
        # None 维度本身不判超（逐维判定，与 delegate.delegate 同一口径）；另一维超了照样算超
        assert _over_budget(None, 50, 5, 50) is False   # steps 未知、tokens 恰好不超
        assert _over_budget(None, 51, 5, 50) is True    # steps 未知、tokens 超
        assert _over_budget(99, None, 5, 50) is True    # tokens 未知、steps 超
        assert _over_budget(None, None, 5, 50) is False
        assert _over_budget(99, 99, None, None) is False


@pytest.mark.skipif(not sandbox_limits.systemd_available(), reason="needs systemd user session")
class TestBudgetStopCgroup:
    @pytest.mark.asyncio
    async def test_budget_stops_child_cgroup(self, tmp_path):
        write_agent(tmp_path, "worker", OVER_BUDGET_SCRIPT)
        run = await run_agent(
            "b4", "worker", base=tmp_path, cgroup=True,
            budget=_TinyBudget(2, 20), timeout=0,
            usage_poll=0.05, terminate_grace=0.3,
        )
        assert run.budget_exhausted is True
        assert run.terminated is True
        assert run.timed_out is False
        assert run.steps_used == 5
        assert run.usage_reported is True
        if run.unit:
            proc = await asyncio.create_subprocess_exec(
                "systemctl", "--user", "status", run.unit,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            assert await proc.wait() != 0


class TestStaleUsageReset:
    #: 慢速 writer：先睡 0.5s 再写 usage —— 保证首片（0.1s）轮询一定先读到**陈旧的** 9999
    #: （全局 USAGE_WRITER 跑得太快，对这条 bug 没有判别力，别改它）
    SLOW_USAGE_WRITER = '''
import json, os, time
time.sleep(0.5)
path = os.environ.get("TRIMUM_AGENT_USAGE_PATH")
with open(path, "w", encoding="utf-8") as fh:
    json.dump({"steps": 3, "tokens": 120}, fh)
'''

    @pytest.mark.asyncio
    async def test_stale_usage_is_reset_before_launch(self, tmp_path):
        """上一轮遗留的 usage.json 不许叫停本轮（复用 agent_id 时）"""
        write_agent(tmp_path, "demo", self.SLOW_USAGE_WRITER)
        stale = usage_path_for("u9", tmp_path)
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_text(json.dumps({"steps": 9999, "tokens": 999999}), encoding="utf-8")

        run = await run_agent(
            "u9", "demo", base=tmp_path, cgroup=False, budget={"steps": 5, "tokens": 500},
        )

        # 旧实现（不清陈旧文件）会：首片读到 9999 > 5 ⇒ 提前 TERM，budget_exhausted=True / steps_used=9999
        assert run.budget_exhausted is False, run
        assert run.timed_out is False, run
        assert run.steps_used == 3, run
        assert run.tokens_used == 120, run

    @pytest.mark.asyncio
    async def test_usage_path_is_directory_does_not_raise(self, tmp_path):
        """usage.json 位置是个目录时：只告警降级，不许把 launch 打挂（删不掉时的优雅降级）"""
        write_agent(tmp_path, "demo", USAGE_WRITER)
        usage_path_for("u10", tmp_path).mkdir(parents=True, exist_ok=True)

        run = await run_agent("u10", "demo", base=tmp_path, cgroup=False)

        assert run.error == ""
        assert run.usage_reported is False


class TestLaunchErrorNoProcess:
    """launch.error 非空且 process is None 时 run_agent 不许触碰 process.pid"""

    @pytest.mark.asyncio
    async def test_launch_error_with_none_process_returns_error(self, tmp_path, monkeypatch):
        """T1: fake 返回 LaunchResult(error='boom', process=None) ⇒ 不抛异常，run.error=='boom'"""
        write_agent(tmp_path, "demo", USAGE_WRITER)

        async def fake_launch(*a, **kw):
            return LaunchResult(script=kw.get("script"), error="boom")

        monkeypatch.setattr(agent_launcher, "launch_agent", fake_launch)

        run = await run_agent("a1", "demo", base=tmp_path, cgroup=False)

        assert run.error == "boom"
        assert run.terminated is False
        assert run.timed_out is False

    @pytest.mark.asyncio
    async def test_launch_no_error_no_process_returns_script_not_found(self, tmp_path, monkeypatch):
        """T2: fake 返回 LaunchResult(error=None, process=None) ⇒ 既有 'agent script not found' 行为不回归"""
        write_agent(tmp_path, "demo", USAGE_WRITER)

        async def fake_launch(*a, **kw):
            return LaunchResult(error=None, process=None)

        monkeypatch.setattr(agent_launcher, "launch_agent", fake_launch)

        run = await run_agent("a1", "demo", base=tmp_path, cgroup=False)

        assert run.error == "agent script not found: demo"
        assert run.terminated is False
        assert run.timed_out is False


# ---------- R1-11c 第 2 片：统一 ResourcePolicy（systemd-run 入口，读回成证据） ----------


def _policy(enforcement, **limit_kwargs):
    """构造真 ResourcePolicy（唯一资源模型，不另搓鸭子类型）。"""
    from trimum_core import resource_controller

    return resource_controller.ResourcePolicy(
        enforcement=enforcement,
        limits=resource_controller.ResourceLimits(**limit_kwargs),
    )


class TestResourcePolicyGate:
    """hard/soft × systemd 可用性：hard 保证不了就不启动；soft 如实降级。"""

    @pytest.mark.asyncio
    async def test_soft_unsupported_still_starts(self, tmp_path):
        write_agent(tmp_path, "demo", USAGE_WRITER)
        run = await run_agent(
            "rp1", "demo", base=tmp_path, cgroup=True,
            systemd_ok=False, startup_grace=0, policy=_policy("soft"),
        )
        # soft 在 unsupported：仍按旧行为启动（如实降级），无 error、不伪造读回
        assert run.error == ""
        assert run.limits_state == "unsupported"
        assert run.unit is None
        assert run.usage_reported is True
        assert run.cpu_max == ""
        assert run.memory_max == ""

    @pytest.mark.asyncio
    async def test_hard_unsupported_refuses_to_start(self, tmp_path, monkeypatch):
        write_agent(tmp_path, "demo", USAGE_WRITER)
        started = []
        real_launch = agent_launcher.launch_agent

        async def spy_launch(*args, **kwargs):
            started.append(1)
            return await real_launch(*args, **kwargs)

        monkeypatch.setattr(agent_launcher, "launch_agent", spy_launch)

        run = await run_agent(
            "rp2", "demo", base=tmp_path, cgroup=True,
            systemd_ok=False, startup_grace=0, policy=_policy("hard"),
        )
        # hard + unsupported ⇒ 不启动（连 launch_agent 都不进）
        assert started == []
        assert "resource enforcement hard requires systemd unit" in run.error
        assert run.limits_state == "unsupported"
        assert run.cpu_max == ""
        assert run.memory_max == ""

    @pytest.mark.asyncio
    async def test_hard_off_refuses_to_start(self, tmp_path):
        write_agent(tmp_path, "demo", USAGE_WRITER)
        run = await run_agent(
            "rp3", "demo", base=tmp_path, cgroup=False,
            startup_grace=0, policy=_policy("hard"),
        )
        assert "resource enforcement hard requires systemd unit" in run.error
        assert run.limits_state == "off"
        assert run.cpu_max == ""
        assert run.memory_max == ""

    @pytest.mark.asyncio
    async def test_no_policy_old_path_unchanged(self, tmp_path):
        """不传 policy 的旧调用逐字段等价：不读回、新字段空串。"""
        write_agent(tmp_path, "demo", USAGE_WRITER)
        run = await run_agent("rp4", "demo", base=tmp_path, cgroup=False, startup_grace=0)
        assert run.error == ""
        assert run.limits_state == "off"
        assert run.cpu_max == ""
        assert run.memory_max == ""


class TestSystemdReadback:
    """systemd 路径读回：注入 unit_reader 不碰真实 systemd；默认实现经
    spawn_exec 派生 `systemctl --user show ... --value`（spy 拦截、假输出）。"""

    @pytest.fixture()
    def spawn_spy(self, monkeypatch):
        """拦 spawn_exec：systemd-run 包装 argv ⇒ 真派生 agent 本体（短命脚本）；
        systemctl argv ⇒ 记录 argv/kwargs 并返回带 show_payload 输出的假进程。"""
        from trimum_core import sandbox_exec

        class _FakeStream:
            def __init__(self, data):
                self._data = data

            async def read(self):
                return self._data

        class _FakeProc:
            def __init__(self, data):
                self.pid = os.getpid()
                self.returncode = 0
                self.stdout = _FakeStream(data)

            async def wait(self):
                return 0

        state = {
            "agent_argv": [],
            "systemctl_calls": [],
            "show_payload": b"",
        }
        real_spawn = sandbox_exec.spawn_exec

        async def spy(plan, *argv, **kwargs):
            argv = list(argv)
            if argv and argv[0] == "systemd-run":
                state["agent_argv"].append(argv)
                inner = argv[argv.index("--") + 1:]
                tail = inner[inner.index("--") + 1:]
                return await real_spawn(plan, *tail, **kwargs)
            if argv and argv[0] == "systemctl":
                state["systemctl_calls"].append((list(argv), dict(kwargs)))
                return _FakeProc(state["show_payload"])
            return await real_spawn(plan, *argv, **kwargs)

        monkeypatch.setattr(sandbox_exec, "spawn_exec", spy)
        return state

    @pytest.mark.asyncio
    async def test_injected_reader_consistent(self, tmp_path, spawn_spy):
        write_agent(tmp_path, "worker", NO_USAGE)
        unit = sandbox_limits.unit_name("worker")
        policy = _policy("soft", max_cpu_percent=80.0, max_memory_mb=512.0)
        limits = sandbox_limits.Limits.from_policy(policy)
        seen = []

        async def fake_reader(unit_name):
            seen.append(unit_name)
            return (
                str(sandbox_limits.expected_quota_usec(limits)),
                str(limits.memory_max_bytes),
            )

        run = await run_agent(
            "rs1", "worker", base=tmp_path, cgroup=True, systemd_ok=True,
            startup_grace=0, policy=policy, unit_reader=fake_reader,
        )
        assert seen == [unit]
        assert spawn_spy["systemctl_calls"] == [], "注入 unit_reader ⇒ 不派生默认 systemctl"
        # 读回一致 ⇒ cpu_max/memory_max 填充、limits_state=systemd
        assert run.error == ""
        assert run.limits_state == "systemd"
        assert run.unit == unit
        assert run.cpu_max == str(sandbox_limits.expected_quota_usec(limits))
        assert run.memory_max == str(limits.memory_max_bytes)

    @pytest.mark.asyncio
    async def test_hard_mismatch_kills_unit(self, tmp_path, spawn_spy):
        write_agent(tmp_path, "worker", NO_USAGE)
        unit = sandbox_limits.unit_name("worker")
        policy = _policy("hard", max_cpu_percent=80.0, max_memory_mb=512.0)

        async def bad_reader(unit_name):
            return "0", "1"  # 两维都不一致

        kill_calls = []

        async def fake_killer(unit_name, signal_name):
            kill_calls.append((unit_name, signal_name))

        run = await run_agent(
            "rs2", "worker", base=tmp_path, cgroup=True, systemd_ok=True,
            startup_grace=0, policy=policy, unit_reader=bad_reader,
            killer=fake_killer,
        )
        # hard 读回不一致 ⇒ killer 被调（停单元）且返回 error，不伪装成功
        assert kill_calls, "hard 不一致必须调 killer 停单元"
        assert all(u == unit for u, _ in kill_calls)
        assert kill_calls[0][1] == "TERM"
        assert run.error
        assert "resource readback mismatch" in run.error
        assert run.limits_state == "systemd"
        # 证据 = 实际读回值（不伪造、不清空）
        assert run.cpu_max == "0"
        assert run.memory_max == "1"
        assert run.terminated is False
        assert run.timed_out is False

    @pytest.mark.asyncio
    async def test_hard_mismatch_killer_raises_still_returns_error(self, tmp_path, spawn_spy):
        """hard 不一致 + killer 抛异常 ⇒ 异常不许冒出 run_agent，仍返回带 error 的 AgentRun。"""
        write_agent(tmp_path, "worker", NO_USAGE)
        unit = sandbox_limits.unit_name("worker")
        policy = _policy("hard", max_cpu_percent=80.0, max_memory_mb=512.0)

        async def bad_reader(unit_name):
            return "0", "1"  # 两维都不一致

        boom_calls = []

        async def boom_killer(unit_name, signal_name):
            boom_calls.append((unit_name, signal_name))
            raise RuntimeError("killer exploded")

        run = await run_agent(
            "rs7", "worker", base=tmp_path, cgroup=True, systemd_ok=True,
            startup_grace=0, policy=policy, unit_reader=bad_reader,
            killer=boom_killer,
        )
        # killer 异常被吞（记 warning）：killer 调过、run_agent 返回 error 而不是抛
        assert boom_calls, "hard 不一致必须调 killer 停单元"
        assert all(u == unit for u, _ in boom_calls)
        assert run.error
        assert "resource readback mismatch" in run.error
        # 证据 = 实际读回值（不伪造、不清空）
        assert run.cpu_max == "0"
        assert run.memory_max == "1"

    @pytest.mark.asyncio
    async def test_soft_mismatch_keeps_process(self, tmp_path, spawn_spy):
        write_agent(tmp_path, "worker", NO_USAGE)
        unit = sandbox_limits.unit_name("worker")
        policy = _policy("soft", max_cpu_percent=80.0, max_memory_mb=512.0)

        async def bad_reader(unit_name):
            return "0", "1"

        kill_calls = []

        async def fake_killer(unit_name, signal_name):
            kill_calls.append((unit_name, signal_name))

        run = await run_agent(
            "rs3", "worker", base=tmp_path, cgroup=True, systemd_ok=True,
            startup_grace=0, policy=policy, unit_reader=bad_reader,
            killer=fake_killer,
        )
        # soft 读回不一致：保留进程、不写 error（delegation 不得判 FAILED）、不杀
        assert run.error == ""
        assert run.limits_state == "systemd-unverified"
        assert kill_calls == []
        assert run.cpu_max == "0"
        assert run.memory_max == "1"
        assert run.returncode == 0

    @pytest.mark.asyncio
    async def test_default_reader_systemctl_argv(self, tmp_path, spawn_spy):
        """默认实现：`systemctl --user show -p MemoryMax -p CPUQuotaPerSecUSec --value`，stdout PIPE。"""
        write_agent(tmp_path, "worker", NO_USAGE)
        unit = sandbox_limits.unit_name("worker")
        policy = _policy("soft", max_cpu_percent=80.0, max_memory_mb=512.0)
        limits = sandbox_limits.Limits.from_policy(policy)
        spawn_spy["show_payload"] = (
            f"{limits.memory_max_bytes}\n{limits.cpu_quota_percent * 10000}\n".encode()
        )

        run = await run_agent(
            "rs4", "worker", base=tmp_path, cgroup=True, systemd_ok=True,
            startup_grace=0, policy=policy,
        )
        calls = spawn_spy["systemctl_calls"]
        assert len(calls) == 1
        argv, kwargs = calls[0]
        assert argv == [
            "systemctl", "--user", "show",
            "-p", "MemoryMax", "-p", "CPUQuotaPerSecUSec", "--value", unit,
        ]
        assert kwargs.get("stdout") is asyncio.subprocess.PIPE
        # 读回一致 ⇒ limits_state=systemd、证据 = 规范化十进制
        assert run.error == ""
        assert run.limits_state == "systemd"
        assert run.cpu_max == str(sandbox_limits.expected_quota_usec(limits))
        assert run.memory_max == str(limits.memory_max_bytes)
        assert run.returncode == 0

    @pytest.mark.asyncio
    async def test_default_reader_timespan_normalized(self, tmp_path, spawn_spy):
        """systemd timespan（800ms）读回必须归一成十进制（与 memory 字段同口径）。"""
        write_agent(tmp_path, "worker", NO_USAGE)
        policy = _policy("soft", max_cpu_percent=80.0, max_memory_mb=512.0)
        limits = sandbox_limits.Limits.from_policy(policy)
        spawn_spy["show_payload"] = f"{limits.memory_max_bytes}\n800ms\n".encode()

        run = await run_agent(
            "rs5", "worker", base=tmp_path, cgroup=True, systemd_ok=True,
            startup_grace=0, policy=policy,
        )
        assert run.limits_state == "systemd"
        assert run.cpu_max == "800000"
        assert run.memory_max == str(limits.memory_max_bytes)

    @pytest.mark.asyncio
    async def test_default_reader_infinity_soft_unverified(self, tmp_path, spawn_spy):
        """infinity = 无限制 ⇒ 解析 None ⇒ soft 标 unverified，证据保持原值。"""
        write_agent(tmp_path, "worker", NO_USAGE)
        spawn_spy["show_payload"] = b"infinity\ninfinity\n"

        run = await run_agent(
            "rs6", "worker", base=tmp_path, cgroup=True, systemd_ok=True,
            startup_grace=0, policy=_policy("soft"),
        )
        assert run.error == ""
        assert run.limits_state == "systemd-unverified"
        assert run.cpu_max == "infinity"
        assert run.memory_max == "infinity"

    @pytest.mark.asyncio
    async def test_default_reader_extra_garbage_line_hard_fails(self, tmp_path, spawn_spy):
        """读回输出多于 2 个非空行（第三行垃圾）⇒ 视为读回失败：hard 必须 error，soft 标 unverified，不崩溃。"""
        write_agent(tmp_path, "worker", NO_USAGE)
        policy = _policy("hard", max_cpu_percent=80.0, max_memory_mb=512.0)
        limits = sandbox_limits.Limits.from_policy(policy)
        spawn_spy["show_payload"] = (
            f"{limits.memory_max_bytes}\n{limits.cpu_quota_percent * 10000}\nGARBAGE EXTRA\n".encode()
        )

        run = await run_agent(
            "rs8", "worker", base=tmp_path, cgroup=True, systemd_ok=True,
            startup_grace=0, policy=policy,
        )
        # 多余垃圾行 ⇒ 读回失败（两侧空）⇒ hard mismatch ⇒ error，不伪造证据
        assert run.error
        assert "resource readback mismatch" in run.error
        assert run.cpu_max == ""
        assert run.memory_max == ""

        soft_run = await run_agent(
            "rs8b", "worker", base=tmp_path, cgroup=True, systemd_ok=True,
            startup_grace=0,
            policy=_policy("soft", max_cpu_percent=80.0, max_memory_mb=512.0),
        )
        # 同一份读回在 soft 下：标 unverified、不写 error、不崩溃
        assert soft_run.error == ""
        assert soft_run.limits_state == "systemd-unverified"
        assert soft_run.cpu_max == ""
        assert soft_run.memory_max == ""


# ---------- U2-H env 白名单探针（#5 阻断项②）----------
# 口径：父进程先置一个随机标记变量，再真派生子脚本转储自己的 env 到文件，
# 断言标记不在子进程、键集严格受白名单约束（继承完整父进程 ⇒ 必红）。

ENV_DUMP_SCRIPT = """
import json, os
with open("env_dump.json", "w", encoding="utf-8") as fh:
    json.dump(dict(os.environ), fh)
"""


class TestChildEnvWhitelist:
    @pytest.mark.asyncio
    async def test_child_env_excludes_parent_env(self, tmp_path, monkeypatch):
        write_agent(tmp_path, "envprobe", ENV_DUMP_SCRIPT)
        marker = f"leak-{os.getpid()}-{uuid.uuid4().hex}"
        monkeypatch.setenv("TRIMUM_TEST_ENV_LEAK_MARKER", marker)
        parent_env = dict(os.environ)

        run = await run_agent(
            "env1", "envprobe", base=tmp_path, cgroup=False,
            extra_env={"TRIMUM_TEST_EXTRA_KEY": "extra-val"},
        )
        assert run.error == ""
        assert run.returncode == 0
        dump = json.loads(
            (tmp_path / "envprobe" / "env_dump.json").read_text(encoding="utf-8")
        )

        # ① 调用方标记不得泄进子进程
        assert "TRIMUM_TEST_ENV_LEAK_MARKER" not in dump
        # ② 子进程键集 ⊆ 白名单 + trimum 约定变量 + 本用例显式注入
        allowed = (
            set(agent_launcher._CHILD_ENV_ALLOWLIST)
            | {"TRIMUM_AGENT_ID", "TRIMUM_AGENT_TYPE", "TRIMUM_SOCKET_PATH"}
            | {"TRIMUM_AGENT_USAGE_PATH"}  # run_agent 显式注入
            | {"TRIMUM_TEST_EXTRA_KEY"}    # 本用例 extra
        )
        assert set(dump) <= allowed, f"白名单外的键: {sorted(set(dump) - allowed)}"
        # ③ 键数远小于父进程（上界 = 白名单 + 3 约定变量 + 1 注入）
        assert len(dump) <= len(agent_launcher._CHILD_ENV_ALLOWLIST) + 4
        assert len(dump) < len(parent_env)
        # ④ trimum 约定变量仍在
        assert dump["TRIMUM_AGENT_ID"] == "env1"
        assert dump["TRIMUM_AGENT_TYPE"] == "envprobe"
        # 未传 socket_path ⇒ 约定变量缺席（与旧行为一致）
        assert "TRIMUM_SOCKET_PATH" not in dump
        # ⑤ 白名单键：父进程有则必须在子进程且值一致
        for key in agent_launcher._CHILD_ENV_ALLOWLIST:
            if key in parent_env:
                assert dump.get(key) == parent_env[key], key
        # ⑥ 显式注入的 extra 仍在
        assert dump["TRIMUM_TEST_EXTRA_KEY"] == "extra-val"
        # ⑦ run_agent 注入的 usage 路径仍在
        assert dump.get("TRIMUM_AGENT_USAGE_PATH") == str(usage_path_for("env1", tmp_path))

    @pytest.mark.asyncio
    @pytest.mark.skipif(
        not sandbox_limits.systemd_available(),
        reason="systemd-run 不可用（本测试需在 systemd 真机上跑）",
    )
    async def test_cgroup_child_env_excludes_parent_env(self, tmp_path, monkeypatch):
        """cgroup=True 档必须是同一套白名单口径（不许以 TRIMUM_ 前缀扫父进程）。

        对照 cgroup=False 用例：父进程置随机标记 / 自定义变量 / 代理变量，
        真跑 systemd-run 单元后断言它们都进不了子进程；extra 显式注入的
        非 TRIMUM_ 键（LANG 覆盖）必须能到单元内（extra 优先级在 cgroup 路径成立）。
        """
        write_agent(tmp_path, "envprobe", ENV_DUMP_SCRIPT)
        marker = f"leak-{os.getpid()}-{uuid.uuid4().hex}"
        monkeypatch.setenv("TRIMUM_TEST_ENV_LEAK_MARKER", marker)
        monkeypatch.setenv("CALLER_TEST_VAR", "caller-val")
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")
        parent_env = dict(os.environ)

        run = await run_agent(
            "env2", "envprobe", base=tmp_path, cgroup=True,
            extra_env={"TRIMUM_TEST_CGROUP_EXTRA": "cg-extra", "LANG": "C.UTF-8"},
        )
        assert run.error == ""
        assert run.returncode == 0
        dump = json.loads(
            (tmp_path / "envprobe" / "env_dump.json").read_text(encoding="utf-8")
        )

        # ① 父进程标记 / 调用方自定义变量 / 代理变量不得泄进子进程
        assert "TRIMUM_TEST_ENV_LEAK_MARKER" not in dump
        assert "CALLER_TEST_VAR" not in dump
        assert "HTTP_PROXY" not in dump
        assert "HTTPS_PROXY" not in dump
        # ② 子进程 TRIMUM_ 键 ⊆ 约定变量 ∪ 本用例 extra 注入的 TRIMUM_ 键
        trimum_keys = {k for k in dump if k.startswith("TRIMUM_")}
        allowed_trimum = (
            {"TRIMUM_AGENT_ID", "TRIMUM_AGENT_TYPE",
             "TRIMUM_SOCKET_PATH", "TRIMUM_AGENT_USAGE_PATH"}
            | {"TRIMUM_TEST_CGROUP_EXTRA"}   # 本用例 extra
        )
        assert trimum_keys <= allowed_trimum, (
            f"白名单外的 TRIMUM_ 键: {sorted(trimum_keys - allowed_trimum)}"
        )
        # ③ extra 显式注入的非 TRIMUM_ 键必须到单元内（extra 优先级在 cgroup 路径成立）
        assert dump.get("LANG") == "C.UTF-8"
        # ④ trimum 约定变量仍在
        assert dump["TRIMUM_AGENT_ID"] == "env2"
        assert dump["TRIMUM_AGENT_TYPE"] == "envprobe"
        # 未传 socket_path ⇒ 约定变量缺席（与 cgroup=False 用例口径一致）
        assert "TRIMUM_SOCKET_PATH" not in dump
        # ⑤ extra 注入的 TRIMUM_ 键仍在
        assert dump.get("TRIMUM_TEST_CGROUP_EXTRA") == "cg-extra"
        # ⑥ run_agent 注入的 usage 路径仍在
        assert dump.get("TRIMUM_AGENT_USAGE_PATH") == str(usage_path_for("env2", tmp_path))
        # ⑦ 子进程键集 ⊆ 白名单 + trimum 约定变量 + 本用例显式注入
        #    （systemd 用户管理器会话环境 DISPLAY / DBUS_* 等不得出现在子 env）
        allowed = (
            set(agent_launcher._CHILD_ENV_ALLOWLIST)
            | {"TRIMUM_AGENT_ID", "TRIMUM_AGENT_TYPE", "TRIMUM_SOCKET_PATH"}
            | {"TRIMUM_AGENT_USAGE_PATH"}   # run_agent 显式注入
            | {"TRIMUM_TEST_CGROUP_EXTRA"}  # 本用例 extra
        )
        assert set(dump) <= allowed, f"白名单外的键: {sorted(set(dump) - allowed)}"
        # ⑧ 键数必须远小于父进程（上界 = 白名单 + 3 约定变量 + 1 extra；
        #    复现脚本的 bad 条件 len(child) >= len(parent) 必须为假）
        assert len(dump) <= len(agent_launcher._CHILD_ENV_ALLOWLIST) + 5
        assert len(dump) < len(parent_env)
