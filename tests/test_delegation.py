"""子 Agent 委派编排测试（E7 第 4 片前半，只做编排、不接线）。

真调 ``delegation`` 的公开函数，不重写编排。异步用例用 ``@pytest.mark.asyncio``。
真 spawn 用例 Linux 专用（非 Linux 跳过）；不起服务、不连网。
"""

import asyncio
import json
import os
import signal
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from trimum_core import delegation
from trimum_core.event_bus import EventBus


def parent_caps(tools, **extra):
    block = {"tools": tools}
    block.update(extra)
    return block


def task(text, **kwargs):
    return delegation.DelegationRequest(task=text, **kwargs)


# ---------- ① plan_delegation 基本口径 ----------

class TestPlanBasics:
    def test_empty_task_raises(self):
        with pytest.raises(ValueError):
            delegation.plan_delegation(parent_caps(["*"]), task("   "))

    def test_none_capabilities_inherits_parent_verbatim(self):
        parent = {"tools": ["file.*"], "max_risk": "low", "expires_at": "2030-01-01T00:00:00Z", "scope": "trusted"}
        plan = delegation.plan_delegation(parent, task("fix the bug"))
        assert plan.status == delegation.PLAN_READY
        assert plan.capabilities["tools"] == ["file.*"]
        assert plan.capabilities["max_risk"] == "low"
        assert plan.capabilities["expires_at"] == "2030-01-01T00:00:00Z"
        assert plan.capabilities["scope"] == "trusted"

    def test_star_inherits_parent_tools(self):
        parent = {"tools": ["file.*", "shell"]}
        plan = delegation.plan_delegation(
            parent, task("x", capabilities={"tools": ["*"]})
        )
        assert plan.status == delegation.PLAN_READY
        assert plan.capabilities["tools"] == ["file.*", "shell"]

    def test_specific_tool_intersection(self):
        parent = {"tools": ["file.*"]}
        plan = delegation.plan_delegation(
            parent, task("x", capabilities={"tools": ["file.read"]})
        )
        assert plan.status == delegation.PLAN_READY
        assert plan.capabilities["tools"] == ["file.read"]


# ---------- ②③ 越权 / 交集空 ----------

class TestRejections:
    def test_overreach_named(self):
        plan = delegation.plan_delegation(
            parent_caps(["file.*"]), task("x", capabilities={"tools": ["shell"]})
        )
        assert plan.status == delegation.STATUS_REJECTED
        assert plan.reason == "tool_not_permitted:shell"

    def test_empty_intersection(self):
        plan = delegation.plan_delegation(
            parent_caps(["file.*"]), task("x", capabilities={"tools": ["net.*"]})
        )
        assert plan.status == delegation.STATUS_REJECTED
        assert plan.reason == "capability_intersection_empty"


# ---------- ④ 能力块读不出来 ----------

class TestUnreadable:
    def test_parent_unreadable(self):
        plan = delegation.plan_delegation({"tools": 123}, task("x"))
        assert plan.status == delegation.STATUS_REJECTED
        assert plan.reason == "capability_unreadable"
        assert len(plan.tightenings) == 1
        t = plan.tightenings[0]
        assert t["action"] == "deny"
        assert t["reason"] == "capability_problems"
        assert t["source"] == "parent"
        assert t["detail"]["problems"]

    def test_request_unreadable(self):
        plan = delegation.plan_delegation(
            parent_caps(["*"]), task("x", capabilities={"tools": 123})
        )
        assert plan.status == delegation.STATUS_REJECTED
        assert plan.reason == "capability_unreadable"
        assert plan.tightenings[0]["source"] == "request"
        assert plan.tightenings[0]["detail"]["problems"]


# ---------- ⑤ max_risk 三档 ----------

class TestMaxRisk:
    def test_request_wider_tightens_to_parent(self):
        plan = delegation.plan_delegation(
            parent_caps(["*"], max_risk="low"),
            task("x", capabilities={"tools": ["*"], "max_risk": "high"}),
        )
        assert plan.capabilities["max_risk"] == "low"

    def test_request_stricter_wins(self):
        plan = delegation.plan_delegation(
            parent_caps(["*"], max_risk="high"),
            task("x", capabilities={"tools": ["*"], "max_risk": "low"}),
        )
        assert plan.capabilities["max_risk"] == "low"

    def test_parent_inherit_uses_request(self):
        plan = delegation.plan_delegation(
            parent_caps(["*"], max_risk="inherit"),
            task("x", capabilities={"tools": ["*"], "max_risk": "medium"}),
        )
        assert plan.capabilities["max_risk"] == "medium"


# ---------- ⑥ expires_at ----------

class TestExpiresAt:
    def test_both_present_earlier_wins(self):
        plan = delegation.plan_delegation(
            parent_caps(["*"], expires_at="2030-06-01T00:00:00Z"),
            task("x", capabilities={"tools": ["*"], "expires_at": "2030-01-01T00:00:00Z"}),
        )
        assert plan.capabilities["expires_at"] == "2030-01-01T00:00:00Z"

    def test_one_empty_takes_other(self):
        plan = delegation.plan_delegation(
            parent_caps(["*"], expires_at="2031-01-01T00:00:00Z"),
            task("x", capabilities={"tools": ["*"]}),
        )
        assert plan.capabilities["expires_at"] == "2031-01-01T00:00:00Z"


# ---------- ⑦ scope ----------

class TestScope:
    def test_parent_untrusted_propagates(self):
        plan = delegation.plan_delegation(
            parent_caps(["*"], scope="untrusted"),
            task("x", capabilities={"tools": ["*"], "scope": "trusted"}),
        )
        assert plan.capabilities["scope"] == "untrusted"


# ---------- ⑧ 预算 ----------

class TestBudget:
    def test_none_uses_parent(self):
        plan = delegation.plan_delegation(
            parent_caps(["*"]), task("x"), parent_budget=delegation.Budget(5, 600)
        )
        assert plan.budget.steps == 5
        assert plan.budget.tokens == 600

    def test_request_larger_tightens_to_parent(self):
        plan = delegation.plan_delegation(
            parent_caps(["*"]),
            task("x", budget=delegation.Budget(100, 100000)),
            parent_budget=delegation.Budget(5, 600),
        )
        assert plan.budget.steps == 5
        assert plan.budget.tokens == 600

    def test_request_smaller_kept(self):
        plan = delegation.plan_delegation(
            parent_caps(["*"]),
            task("x", budget=delegation.Budget(2, 300)),
            parent_budget=delegation.Budget(5, 600),
        )
        assert plan.budget.steps == 2
        assert plan.budget.tokens == 300

    def test_zero_steps_raises(self):
        with pytest.raises(ValueError):
            delegation.Budget(0, 1)

    def test_zero_tokens_raises(self):
        with pytest.raises(ValueError):
            delegation.Budget(1, 0)


# ---------- ⑨ task_id / agent_id ----------

class TestIds:
    def test_explicit_task_id_unchanged(self):
        plan = delegation.plan_delegation(
            parent_caps(["*"]), task("x", agent_type="worker"), task_id="abcd1234ef"
        )
        assert plan.task_id == "abcd1234ef"
        assert plan.agent_id == "worker-abcd1234"

    def test_generated_task_id_nonempty_and_distinct(self):
        a = delegation.plan_delegation(parent_caps(["*"]), task("x"))
        b = delegation.plan_delegation(parent_caps(["*"]), task("x"))
        assert a.task_id
        assert b.task_id
        assert a.task_id != b.task_id
        assert a.agent_id == f"{a.agent_type}-{a.task_id[:8]}"
        assert b.agent_id == f"{b.agent_type}-{b.task_id[:8]}"


# ---------- ⑩ 不改传入 dict ----------

class TestNoMutation:
    def test_parent_dict_untouched(self):
        parent = {"tools": ["file.*"], "max_risk": "low"}
        snapshot = json.loads(json.dumps(parent))
        delegation.plan_delegation(parent, task("x"))
        delegation.plan_delegation(parent, task("y", capabilities={"tools": ["file.read"]}))
        assert parent == snapshot

    def test_request_dict_untouched(self):
        parent = {"tools": ["*"]}
        req_caps = {"tools": ["file.read"], "max_risk": "high"}
        snapshot = json.loads(json.dumps(req_caps))
        delegation.plan_delegation(parent, task("x", capabilities=req_caps))
        assert req_caps == snapshot


# ---------- delegate：正常 / 失败 / 崩溃 / dict / 预算 / 无自报 ----------

class TestDelegateHappy:
    @pytest.mark.asyncio
    async def test_happy_path(self):
        bus = EventBus()
        calls = []

        async def fake_spawn(plan):
            calls.append(plan)
            return delegation.ChildReport()

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=bus, task_id="t0001"
        )
        assert len(calls) == 1
        assert result.status == "completed"
        assert result.events == ("task.assigned", "task.completed")
        assert result.task_id == "t0001"
        assert result.usage_reported is False
        history = bus.get_history()
        types = [e.event_type for e in history]
        assert "task.assigned" in types and "task.completed" in types
        assert types.index("task.assigned") < types.index("task.completed")
        audit = result.audit
        for key in (
            "task_id", "agent_id", "agent_type", "parent_session", "status",
            "reason", "error", "steps_used", "tokens_used", "usage_reported",
            "budget", "capabilities", "tightenings", "pid", "log_path",
        ):
            assert key in audit
        assert audit["status"] == "completed"
        assert audit["budget"] == {"steps": 20, "tokens": 20000}
        assert audit["task_id"] == "t0001"

    @pytest.mark.asyncio
    async def test_spawn_failed(self):
        bus = EventBus()

        async def fake_spawn(plan):
            return delegation.ChildReport(status="failed", error="child died")

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=bus
        )
        assert result.status == delegation.STATUS_FAILED
        assert result.events == ("task.assigned", "task.failed")
        history = bus.get_history()
        assert history[-1].event_type == "task.failed"
        assert history[-1].payload["status"] == "failed"

    @pytest.mark.asyncio
    async def test_spawn_crash_not_raised(self):
        bus = EventBus()

        async def fake_spawn(plan):
            raise RuntimeError("boom")

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=bus
        )
        assert result.status == delegation.STATUS_CRASHED
        assert "boom" in result.error
        assert result.events == ("task.assigned", "task.failed")

    @pytest.mark.asyncio
    async def test_dict_report_adapted(self):
        async def fake_spawn(plan):
            return {"status": "completed", "steps_used": 3}

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=None
        )
        assert result.status == delegation.STATUS_COMPLETED
        assert result.steps_used == 3
        assert result.usage_reported is True
        assert result.events == ()


# ---------- ⑮ 预算耗尽 ----------

class TestBudgetExhausted:
    @pytest.mark.asyncio
    async def test_steps_over(self):
        async def fake_spawn(plan):
            return delegation.ChildReport(
                status="completed", steps_used=plan.budget.steps + 1
            )

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=None
        )
        assert result.status == delegation.STATUS_BUDGET_EXHAUSTED
        assert result.usage_reported is True

    @pytest.mark.asyncio
    async def test_tokens_over(self):
        async def fake_spawn(plan):
            return delegation.ChildReport(
                status="completed", tokens_used=plan.budget.tokens + 1
            )

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=None
        )
        assert result.status == delegation.STATUS_BUDGET_EXHAUSTED


# ---------- ⑯ 用量没自报 ----------

class TestNoUsageReported:
    @pytest.mark.asyncio
    async def test_not_reported(self):
        async def fake_spawn(plan):
            return delegation.ChildReport(status="completed")

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=None
        )
        assert result.usage_reported is False
        assert result.status == "completed"


# ---------- ⑰ 被拒路径：不 spawn、不发事件 ----------

class TestRejectedPath:
    @pytest.mark.asyncio
    async def test_rejected_no_spawn_no_events(self):
        bus = EventBus()
        calls = []

        async def fake_spawn(plan):
            calls.append(plan)
            return delegation.ChildReport()

        result = await delegation.delegate(
            parent_caps(["file.*"]),
            task("x", capabilities={"tools": ["shell"]}),
            spawn=fake_spawn,
            bus=bus,
        )
        assert result.status == delegation.STATUS_REJECTED
        assert result.reason == "tool_not_permitted:shell"
        assert calls == []                      # spawn 一次都没被调用
        assert result.events == ()
        history = bus.get_history()
        assert [e for e in history if e.event_type.startswith("task.")] == []


# ---------- ⑱ bus=None ----------

class TestNoBus:
    @pytest.mark.asyncio
    async def test_bus_none(self):
        async def fake_spawn(plan):
            return delegation.ChildReport()

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=None
        )
        assert result.status == "completed"
        assert result.events == ()


# ---------- ⑲ 真 spawn（Linux 专用）----------

REAL_SCRIPT = '''
import os, time
print("BUDGET=" + os.environ["TRIMUM_AGENT_BUDGET_STEPS"], flush=True)
time.sleep(0.6)
print("DONE", flush=True)
'''


@pytest.mark.skipif(os.name != "posix", reason="real spawn is Linux-only")
class TestRealSpawn:
    @pytest.mark.asyncio
    async def test_real_spawn_lifecycle(self, tmp_path):
        root = tmp_path / "agents"
        (root / "coder").mkdir(parents=True)
        (root / "coder" / "main.py").write_text(REAL_SCRIPT, encoding="utf-8")

        plan = delegation.plan_delegation(
            parent_caps(["*"]), task("real task"), parent_budget=delegation.Budget(7, 700)
        )
        spawn = delegation.default_spawn(agents_root=root)
        result = await delegation.delegate(
            parent_caps(["*"]),
            task("real task"),
            spawn=spawn,
            bus=None,
            parent_budget=delegation.Budget(7, 700),
            task_id=plan.task_id,
        )
        try:
            assert result.status == "completed"
            pid = result.audit["pid"]
            assert isinstance(pid, int) and pid > 0
            log_path = Path(result.audit["log_path"])

            def log_has(text):
                try:
                    return text in log_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    return False

            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if log_has(f"BUDGET={plan.budget.steps}") and log_has("DONE"):
                    break
                await asyncio.sleep(0.05)
            else:
                pytest.fail(f"child did not finish in time: {log_path}")
            assert log_has("BUDGET=7")
            assert log_has("DONE")
        finally:
            if result.audit.get("pid"):
                try:
                    os.kill(result.audit["pid"], signal.SIGTERM)
                except Exception:
                    pass


# ---------- ⑳ 红线静态检查 ----------

class TestRedlineStatic:
    @pytest.mark.asyncio
    async def test_no_subprocess_literals_and_lazy_launcher(self):
        here = os.path.dirname(os.path.abspath(__file__))
        source = Path(here, "..", "src", "trimum_core", "delegation.py").read_text(
            encoding="utf-8"
        )
        assert "subprocess" not in source
        assert "popen" not in source
        assert "os.system" not in source
        # 顶层不许 import agent_launcher（只许延迟 import 到 default_spawn 里）
        assert not any(
            line.startswith("import") and "agent_launcher" in line
            for line in source.splitlines()
        )
        # 延迟 import 确实存在（在 default_spawn 闭包里，缩进的 from ... import）
        assert "from . import agent_launcher" in source


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


# ---------- 接线片：usage_reported 自报优先 + default_spawn 真用 run_agent ----------

class TestUsageReportedPassThrough:
    @pytest.mark.asyncio
    async def test_usage_reported_pass_through(self):
        async def fake_spawn_true(plan):
            return delegation.ChildReport(
                status="completed", steps_used=1, tokens_used=1, usage_reported=True
            )

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn_true, bus=None
        )
        assert result.usage_reported is True

        async def fake_spawn_false(plan):
            # 矛盾输入：自报 False 优先于「有 steps 就推断 True」的旧口径
            return delegation.ChildReport(
                status="completed", steps_used=1, usage_reported=False
            )

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn_false, bus=None
        )
        assert result.usage_reported is False

    def test_child_report_usage_reported_default_none(self):
        assert delegation.ChildReport().usage_reported is None

        async def fake_spawn_infer(plan):
            return delegation.ChildReport(status="completed", steps_used=1)

        import asyncio as _asyncio

        async def _runner():
            return await delegation.delegate(
                parent_caps(["*"]), task("x"), spawn=fake_spawn_infer, bus=None
            )

        result = _asyncio.run(_runner())
        assert result.usage_reported is True


class TestDefaultSpawnWiring:
    @pytest.mark.asyncio
    async def test_default_spawn_uses_run_agent(self, monkeypatch):
        import trimum_core.agent_launcher as agent_launcher

        calls = []

        async def fake_run_agent(*args, **kwargs):
            calls.append((args, kwargs))
            return agent_launcher.AgentRun(
                launch=agent_launcher.LaunchResult(pid=4242, log_path=Path("/tmp/x.log")),
                steps_used=3,
                tokens_used=30,
                usage_reported=True,
            )

        monkeypatch.setattr(agent_launcher, "run_agent", fake_run_agent)
        spawn = delegation.default_spawn(agents_root=None, socket_path=None)
        plan = delegation.plan_delegation(
            parent_caps(["*"]), task("x"), parent_budget=delegation.Budget(9, 900)
        )

        report = await spawn(plan)

        assert len(calls) == 1
        args, kwargs = calls[0]
        assert kwargs.get("budget") is plan.budget
        assert kwargs["extra_env"][delegation.ENV_BUDGET_STEPS] == str(plan.budget.steps)
        assert report.pid == 4242
        assert report.steps_used == 3
        assert report.tokens_used == 30
        assert report.usage_reported is True
        assert report.status == delegation.STATUS_COMPLETED

        async def fake_run_agent_failed(*args, **kwargs):
            return agent_launcher.AgentRun(
                launch=agent_launcher.LaunchResult(
                    pid=4242, error="agent exited immediately (code=1)"
                ),
                returncode=1,
            )

        monkeypatch.setattr(agent_launcher, "run_agent", fake_run_agent_failed)
        report = await spawn(plan)
        assert report.status == delegation.STATUS_FAILED
        assert report.error

    @pytest.mark.asyncio
    async def test_default_spawn_timeout_maps_to_failed(self, monkeypatch):
        import trimum_core.agent_launcher as agent_launcher

        async def fake_run_agent(*args, **kwargs):
            return agent_launcher.AgentRun(
                launch=agent_launcher.LaunchResult(pid=1),
                timed_out=True,
                terminated=True,
            )

        monkeypatch.setattr(agent_launcher, "run_agent", fake_run_agent)
        spawn = delegation.default_spawn(agents_root=None, timeout=7.0)
        plan = delegation.plan_delegation(
            parent_caps(["*"]), task("x"), parent_budget=delegation.Budget(9, 900)
        )
        report = await spawn(plan)
        assert report.status == delegation.STATUS_FAILED
        assert "timed out" in report.error

# ---------- R1-10b 第三片：delegation 侧 runtime 请求/结果契约接线 ----------
# 只追加，不动上面既有 38 个用例；新增依赖在各用例函数内部 import。


class TestRuntimeContractWiring:
    @pytest.mark.asyncio
    async def test_t1_completed_full_runtime(self):
        from trimum_core import runtime_adapter, runtime_contract

        parent = parent_caps(["*"])
        plan = delegation.plan_delegation(parent, task("x"), task_id="t1")
        expected = runtime_adapter.prepare_delegation(
            plan,
            resource_config=None,
            request_id="req-1",
            source="custom.source",
            default_enforcement="soft",
        )

        async def fake_spawn(p):
            return delegation.ChildReport()

        result = await delegation.delegate(
            parent,
            task("x"),
            spawn=fake_spawn,
            bus=None,
            task_id="t1",
            request_id="req-1",
            source="custom.source",
            default_enforcement="soft",
        )
        assert result.status == delegation.STATUS_COMPLETED
        rt = result.runtime
        assert rt is not None
        assert rt.entry is runtime_contract.RuntimeEntry.DELEGATION_RUN_AGENT
        assert rt.request_id == "req-1"
        assert rt.status is runtime_contract.RuntimeStatus.SUCCEEDED
        assert rt.policy.outcome is runtime_contract.PolicyOutcome.ALLOW
        assert rt.policy.reason == "delegation admitted"
        assert rt.policy.source == "custom.source"
        assert rt.sandbox.sandbox == ""
        assert rt.sandbox.seccomp == ""
        assert rt.resource.enforcement == "soft"
        assert rt.resource.verified is None
        assert rt.resource.degraded is False
        assert rt.resource.requested == expected.resource.requested
        assert rt.failure_class is runtime_contract.RuntimeFailureClass.NONE
        assert rt.failure_stage is runtime_contract.RuntimeFailureStage.NONE
        assert rt.payload["status"] == "completed"
        assert rt.payload["task_id"] == "t1"

    @pytest.mark.asyncio
    async def test_t2_default_request_id_and_source(self):
        from trimum_core import runtime_contract

        async def fake_spawn(p):
            return delegation.ChildReport()

        # 缺省 request_id / source：走 plan.task_id 与 delegation.delegate
        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=None, task_id="t2"
        )
        assert result.status == delegation.STATUS_COMPLETED
        rt = result.runtime
        assert rt is not None
        assert rt.request_id == "t2"
        assert rt.policy.source == "delegation.delegate"
        assert rt.entry is runtime_contract.RuntimeEntry.DELEGATION_RUN_AGENT

    @pytest.mark.asyncio
    async def test_t3_rejected_runtime_denied(self):
        from trimum_core import runtime_contract

        bus = EventBus()
        calls = []

        async def fake_spawn(p):
            calls.append(p)
            return delegation.ChildReport()

        result = await delegation.delegate(
            parent_caps(["file.*"]),
            task("x", capabilities={"tools": ["shell"]}),
            spawn=fake_spawn,
            bus=bus,
        )
        assert calls == []
        assert result.status == delegation.STATUS_REJECTED
        assert result.events == ()
        rt = result.runtime
        assert rt is not None
        assert rt.status is runtime_contract.RuntimeStatus.DENIED
        assert rt.policy.outcome is runtime_contract.PolicyOutcome.DENY
        assert rt.policy.reason == "tool_not_permitted:shell"
        assert rt.failure_class is runtime_contract.RuntimeFailureClass.NONE
        assert rt.failure_stage is runtime_contract.RuntimeFailureStage.NONE

    @pytest.mark.asyncio
    async def test_t4_spawn_exception_runtime_failed(self):
        from trimum_core import runtime_contract

        async def fake_spawn(p):
            raise RuntimeError("boom")

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=None,
            default_enforcement="soft",
        )
        assert result.status == delegation.STATUS_CRASHED
        assert "boom" in result.error
        rt = result.runtime
        assert rt is not None
        assert rt.status is runtime_contract.RuntimeStatus.FAILED
        assert rt.failure_class is runtime_contract.RuntimeFailureClass.EXECUTION
        assert rt.failure_stage is runtime_contract.RuntimeFailureStage.EXECUTION
        assert rt.resource.verified is None
        assert rt.error == "boom"

    @pytest.mark.asyncio
    async def test_t5_budget_exhausted_runtime_resource(self):
        from trimum_core import runtime_contract

        async def fake_spawn(p):
            return delegation.ChildReport(
                status="completed", steps_used=p.budget.steps + 1
            )

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=None,
            default_enforcement="soft",
        )
        assert result.status == delegation.STATUS_BUDGET_EXHAUSTED
        rt = result.runtime
        assert rt is not None
        assert rt.status is runtime_contract.RuntimeStatus.FAILED
        assert rt.failure_class is runtime_contract.RuntimeFailureClass.RESOURCE
        assert rt.failure_stage is runtime_contract.RuntimeFailureStage.RESOURCE
        assert rt.resource.verified is None
        assert rt.error == "budget exhausted: steps 21/20"

    @pytest.mark.asyncio
    async def test_t6_hard_unverified_refused(self):
        from trimum_core import runtime_contract

        bus = EventBus()
        calls = []

        async def fake_spawn(p):
            calls.append(p)
            return delegation.ChildReport(
                status="failed",
                error="resource limits cannot be verified",
                failure_stage="resource",
            )

        # hard 下拿不到 verified=True 读回证据 ⇒ 失败由 spawn 给出，delegation 按报告分类归 FAILED
        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=bus,
            default_enforcement="hard",
        )
        assert len(calls) == 1
        assert result.status == delegation.STATUS_FAILED
        assert "task.assigned" in result.events
        assert "task.failed" in result.events
        assert result.error == "resource limits cannot be verified"
        rt = result.runtime
        assert rt is not None
        assert rt.status is runtime_contract.RuntimeStatus.FAILED
        assert rt.policy.outcome is runtime_contract.PolicyOutcome.ALLOW
        assert rt.policy.reason == "delegation admitted"
        assert rt.resource.enforcement == "hard"
        assert rt.resource.verified is None
        assert rt.resource.requires_refusal is True
        assert rt.failure_class is runtime_contract.RuntimeFailureClass.RESOURCE
        assert rt.failure_stage is runtime_contract.RuntimeFailureStage.RESOURCE

    @pytest.mark.asyncio
    async def test_t7_soft_off_degraded(self, monkeypatch):
        import trimum_core.agent_launcher as agent_launcher
        from trimum_core import runtime_contract

        async def fake_run_agent(*args, **kwargs):
            return agent_launcher.AgentRun(
                launch=agent_launcher.LaunchResult(pid=9, sandbox="off"),
                limits_state="off",
            )

        monkeypatch.setattr(agent_launcher, "run_agent", fake_run_agent)
        result = await delegation.delegate(
            parent_caps(["*"]), task("x"),
            spawn=delegation.default_spawn(), bus=None,
            default_enforcement="soft",
        )
        assert result.status == delegation.STATUS_COMPLETED
        rt = result.runtime
        assert rt is not None
        assert rt.status is runtime_contract.RuntimeStatus.SUCCEEDED
        assert rt.resource.enforcement == "soft"
        assert rt.resource.degraded is True
        assert rt.resource.verified is None
        assert "off" in rt.resource.detail

    @pytest.mark.asyncio
    async def test_t8_default_spawn_evidence(self, monkeypatch):
        import trimum_core.agent_launcher as agent_launcher

        async def fake_run_agent(*args, **kwargs):
            return agent_launcher.AgentRun(
                launch=agent_launcher.LaunchResult(
                    pid=7,
                    sandbox="bwrap",
                    seccomp="seccomp-enabled",
                    log_path=Path("/tmp/t8.log"),
                ),
                limits_state="systemd",
                unit="trm-agent-t8",
                usage_reported=True,
                steps_used=1,
            )

        monkeypatch.setattr(agent_launcher, "run_agent", fake_run_agent)
        spawn = delegation.default_spawn()
        plan = delegation.plan_delegation(parent_caps(["*"]), task("x"))
        report = await spawn(plan)
        assert report.sandbox == "bwrap"
        assert report.seccomp == "seccomp-enabled"
        assert report.limits_state == "systemd"
        assert report.unit == "trm-agent-t8"
        assert report.resource_degraded is False
        assert report.resource_detail == "limits_state=systemd; unit=trm-agent-t8"

        async def fake_run_agent_off(*args, **kwargs):
            return agent_launcher.AgentRun(
                launch=agent_launcher.LaunchResult(pid=7, sandbox="off"),
                limits_state="off",
            )

        monkeypatch.setattr(agent_launcher, "run_agent", fake_run_agent_off)
        report2 = await spawn(plan)
        assert report2.sandbox == "off"
        assert report2.seccomp == ""
        assert report2.limits_state == "off"
        assert report2.unit is None
        assert report2.resource_degraded is True
        assert report2.resource_detail == "limits_state=off"

    def test_t9_backward_compat_defaults(self):
        r = delegation.DelegationResult(
            task_id="t9", agent_id="coder-t9", agent_type="coder", status="completed"
        )
        assert r.runtime is None
        cr = delegation.ChildReport()
        assert cr.sandbox == ""
        assert cr.seccomp == ""
        assert cr.limits_state == ""
        assert cr.unit is None
        assert cr.resource_degraded is False
        assert cr.resource_detail == ""
        # 旧 8 字段保持原名/默认值
        assert cr.status == delegation.STATUS_COMPLETED
        assert cr.output == ""
        assert cr.error == ""
        assert cr.steps_used is None
        assert cr.tokens_used is None
        assert cr.pid is None
        assert cr.log_path == ""
        assert cr.usage_reported is None


class TestHardExecutionFailureStaysExecution:
    """hard 闸门下，spawn 未明确报告资源阶段失败的失败仍是 EXECUTION。

    资源失败必须由 spawn 以 ``failure_stage="resource"`` 显式报告
    （见 test_t6）；普通 failed / 抛异常 / crashed 报告不升格为 RESOURCE。
    """

    @pytest.mark.asyncio
    async def test_t10_hard_plain_failed_stays_execution(self):
        from trimum_core import runtime_contract

        async def fake_spawn(p):
            return delegation.ChildReport(status="failed", error="boom")

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=None,
            default_enforcement="hard",
        )
        assert result.status == delegation.STATUS_FAILED
        assert result.error == "boom"
        rt = result.runtime
        assert rt is not None
        assert rt.status is runtime_contract.RuntimeStatus.FAILED
        assert rt.failure_class is runtime_contract.RuntimeFailureClass.EXECUTION
        assert rt.failure_stage is runtime_contract.RuntimeFailureStage.EXECUTION
        assert rt.resource.verified is None

    @pytest.mark.asyncio
    async def test_t11_hard_spawn_exception_stays_execution(self):
        from trimum_core import runtime_contract

        async def fake_spawn(p):
            raise RuntimeError("boom")

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=None,
            default_enforcement="hard",
        )
        assert result.status == delegation.STATUS_CRASHED
        assert "boom" in result.error
        rt = result.runtime
        assert rt is not None
        assert rt.status is runtime_contract.RuntimeStatus.FAILED
        assert rt.failure_class is runtime_contract.RuntimeFailureClass.EXECUTION
        assert rt.failure_stage is runtime_contract.RuntimeFailureStage.EXECUTION

    @pytest.mark.asyncio
    async def test_t12_hard_crashed_report_stays_execution(self):
        from trimum_core import runtime_contract

        async def fake_spawn(p):
            return delegation.ChildReport(status="crashed", error="segfault")

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=None,
            default_enforcement="hard",
        )
        # 自报非 completed 一律归 failed（分类顺序先判先赢），失败归类仍 EXECUTION
        assert result.status == delegation.STATUS_FAILED
        rt = result.runtime
        assert rt is not None
        assert rt.status is runtime_contract.RuntimeStatus.FAILED
        assert rt.failure_class is runtime_contract.RuntimeFailureClass.EXECUTION
        assert rt.failure_stage is runtime_contract.RuntimeFailureStage.EXECUTION


# ---------- R1-11c 第 2 片：delegation 侧接同一套 ResourcePolicy（只追加） ----------


class TestResourcePolicyWiring:
    """spawn=None 时 default_spawn 拿准入侧 policy；注入 spawn 不解析不覆盖；
    ChildReport 读回值 → DelegationResult.runtime.resource。"""

    @pytest.mark.asyncio
    async def test_spawn_none_passes_admission_policy(self, monkeypatch):
        from trimum_core import runtime_adapter

        captured: dict = {}
        used_admissions: list = []
        real_prepare = delegation.prepare_delegation

        def spy_prepare(*args, **kwargs):
            admission = real_prepare(*args, **kwargs)
            used_admissions.append(admission)
            return admission

        monkeypatch.setattr(delegation, "prepare_delegation", spy_prepare)

        def spy_default_spawn(**kwargs):
            captured.update(kwargs)

            async def _spawn(plan):
                return delegation.ChildReport()

            return _spawn

        monkeypatch.setattr(delegation, "default_spawn", spy_default_spawn)

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), bus=None, default_enforcement="soft"
        )
        assert result.status == delegation.STATUS_COMPLETED
        # 只在 admission 之后调一次 default_spawn，且原样收到 admission.resource_policy
        # （同一对象、不另建：prepare_delegation 解析出的 policy 直达 run_agent）
        assert len(used_admissions) == 1, "delegate 必须恰好走一次 prepare_delegation 准入"
        assert set(captured.keys()) == {"resource_policy"}
        assert captured["resource_policy"] is not None
        assert captured["resource_policy"] is used_admissions[-1].resource_policy
        expected_admission = runtime_adapter.prepare_delegation(
            delegation.plan_delegation(parent_caps(["*"]), task("x")),
            default_enforcement="soft",
        )
        assert captured["resource_policy"] == expected_admission.resource_policy

    @pytest.mark.asyncio
    async def test_injected_spawn_not_touched(self, monkeypatch):
        """注入 spawn 时：不许解析 policy、不许覆盖（default_spawn 一次都不调）。"""
        touched = []

        def spy_default_spawn(**kwargs):
            touched.append(kwargs)
            raise AssertionError("注入 spawn 时 default_spawn 不该被调用")

        monkeypatch.setattr(delegation, "default_spawn", spy_default_spawn)

        async def injected(plan):
            return delegation.ChildReport()

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=injected, bus=None
        )
        assert result.status == delegation.STATUS_COMPLETED
        assert touched == []

    @pytest.mark.asyncio
    async def test_child_report_readback_into_runtime_resource(self):
        async def fake_spawn(plan):
            return delegation.ChildReport(
                status="completed",
                limits_state="systemd",
                unit="trimum-agent-t.service",
                cpu_max="800000",
                memory_max="536870912",
            )

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=None
        )
        assert result.status == delegation.STATUS_COMPLETED
        rt = result.runtime
        assert rt is not None
        assert rt.resource.cpu_max == "800000"
        assert rt.resource.memory_max == "536870912"

    @pytest.mark.asyncio
    async def test_old_child_report_defaults_empty_readback(self):
        """旧 ChildReport 不传新字段 ⇒ runtime.resource 对应字段是空串，不许伪造。"""
        async def fake_spawn(plan):
            return delegation.ChildReport(status="completed")

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=None
        )
        assert result.runtime.resource.cpu_max == ""
        assert result.runtime.resource.memory_max == ""

    @pytest.mark.asyncio
    async def test_default_spawn_passes_policy_and_keeps_old_evidence(self, monkeypatch):
        import trimum_core.agent_launcher as agent_launcher

        captured = []

        async def fake_run_agent(*args, **kwargs):
            captured.append(kwargs)
            return agent_launcher.AgentRun(
                launch=agent_launcher.LaunchResult(
                    pid=11,
                    sandbox="off",
                    log_path=Path("/tmp/r11c.log"),
                ),
                limits_state="systemd",
                unit="trimum-agent-r11c.service",
                cpu_max="800000",
                memory_max="536870912",
            )

        monkeypatch.setattr(agent_launcher, "run_agent", fake_run_agent)
        marker = object()
        plan = delegation.plan_delegation(parent_caps(["*"]), task("x"))

        report = await delegation.default_spawn(resource_policy=marker)(plan)
        assert captured[0]["policy"] is marker
        assert report.cpu_max == "800000"
        assert report.memory_max == "536870912"
        # 旧 evidence 键保留
        assert report.limits_state == "systemd"
        assert report.unit == "trimum-agent-r11c.service"
        assert report.sandbox == "off"
        assert report.resource_degraded is False

        report2 = await delegation.default_spawn()(plan)
        # 缺省 resource_policy ⇒ None（旧路径）
        assert captured[1]["policy"] is None
        assert report2.cpu_max == "800000"
        assert report2.memory_max == "536870912"


# ---------- #5 阻断项④：delegation 路径 resource.detail 补失败原因（只追加） ----------


class TestResourceFailureDetailFallback:
    """hard 未验证经 spawn 失败时，契约 resource.detail 不许为空。

    spawn 以 ``failure_stage="resource"`` 明确报告资源失败（第 1 张新语义）
    但 ``resource_detail`` 为空时，delegate 回退为 spawn 给出的 error/reason
    （含资源原因）；其余路径 detail 语义不变（见 t7/t8 既有断言）。
    """

    @pytest.mark.asyncio
    async def test_t13_hard_resource_failure_detail_from_spawn_error(self):
        from trimum_core import runtime_contract

        spawn_error = (
            "resource enforcement required but not verified: "
            "cgroup assignment could not be verified"
        )

        async def fake_spawn(p):
            return delegation.ChildReport(
                status="failed",
                error=spawn_error,
                failure_stage="resource",
            )

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=None,
            default_enforcement="hard",
        )
        assert result.status == delegation.STATUS_FAILED
        rt = result.runtime
        assert rt is not None
        assert rt.failure_class is runtime_contract.RuntimeFailureClass.RESOURCE
        assert rt.failure_stage is runtime_contract.RuntimeFailureStage.RESOURCE
        # detail 非空，且含 spawn 给出的资源原因
        assert rt.resource.detail
        assert "cgroup assignment could not be verified" in rt.resource.detail
        assert rt.resource.detail == spawn_error

    @pytest.mark.asyncio
    async def test_t14_resource_detail_kept_when_reported(self):
        """resource_detail 非空时不回退：detail 语义不变（原样透传）。"""
        from trimum_core import runtime_contract

        async def fake_spawn(p):
            return delegation.ChildReport(
                status="failed",
                error="some other error",
                resource_detail="limits_state=systemd; unit=trm-agent-t14",
                failure_stage="resource",
            )

        result = await delegation.delegate(
            parent_caps(["*"]), task("x"), spawn=fake_spawn, bus=None,
            default_enforcement="hard",
        )
        rt = result.runtime
        assert rt is not None
        assert rt.failure_stage is runtime_contract.RuntimeFailureStage.RESOURCE
        assert rt.resource.detail == "limits_state=systemd; unit=trm-agent-t14"
