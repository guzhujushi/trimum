"""R1-11c — Workflow Event Driver 资源策略透传。

验证 `_handle_start_agent` 把 `WorkflowDriverCommand.resource_limits /
resource_enforcement` 原样透传进 `SpawnRequest.config`（Driver 不解析，
解析统一由 AgentManager.spawn -> prepare_spawn 完成）；空值不污染 config。
全部使用 fake agent_manager，不派生任何进程。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trimum_core.event_bus import EventBus  # noqa: E402
from trimum_core.models import (  # noqa: E402
    AgentStatus,
    SpawnRequest,
    SpawnResponse,
    WorkflowDriverCommand,
)
from trimum_core.workflow_event_driver import WorkflowEventDriver  # noqa: E402


class FakeAgentManager:
    """记录 SpawnRequest，不派生进程。"""

    def __init__(self) -> None:
        self.requests: list[SpawnRequest] = []

    async def spawn(self, request: SpawnRequest) -> SpawnResponse:
        self.requests.append(request)
        return SpawnResponse(
            agent_id=request.agent_id or "fake-agent",
            status=AgentStatus.RUNNING,
        )

    async def stop(self, agent_id: str) -> bool:
        return True


def _make_driver(tmp_path: Path) -> tuple[WorkflowEventDriver, FakeAgentManager]:
    manager = FakeAgentManager()
    driver = WorkflowEventDriver(EventBus(), manager)
    driver._work_root = tmp_path
    return driver, manager


def _make_cmd(**overrides: Any) -> WorkflowDriverCommand:
    base: dict[str, Any] = {
        "cmd": "start_agent",
        "wf_id": "wf-1",
        "node_id": "n1",
        "agent_type": "codex",
    }
    base.update(overrides)
    return WorkflowDriverCommand.model_validate(base)


@pytest.mark.asyncio
async def test_start_agent_passes_resource_fields(tmp_path: Path) -> None:
    driver, manager = _make_driver(tmp_path)
    limits = {"memory_max_mb": 512, "cpu_quota_percent": 50}
    cmd = _make_cmd(resource_limits=limits, resource_enforcement="hard")
    await driver._handle_start_agent(cmd)

    assert len(manager.requests) == 1
    config = manager.requests[0].config
    assert config["resource_limits"] == limits
    assert config["resource_enforcement"] == "hard"
    # 原有 env 字段不受影响
    assert config["env"]["TRIMUM_WF_ID"] == "wf-1"
    assert config["env"]["TRIMUM_NODE_ID"] == "n1"


@pytest.mark.asyncio
async def test_start_agent_empty_values_do_not_pollute_config(tmp_path: Path) -> None:
    driver, manager = _make_driver(tmp_path)
    await driver._handle_start_agent(_make_cmd())

    assert len(manager.requests) == 1
    config = manager.requests[0].config
    assert "resource_limits" not in config
    assert "resource_enforcement" not in config


@pytest.mark.asyncio
async def test_start_agent_partial_values(tmp_path: Path) -> None:
    driver, manager = _make_driver(tmp_path)
    await driver._handle_start_agent(
        _make_cmd(resource_limits={"memory_max_mb": 256}, resource_enforcement="")
    )

    config = manager.requests[0].config
    assert config["resource_limits"] == {"memory_max_mb": 256}
    assert "resource_enforcement" not in config


def test_driver_command_defaults_empty() -> None:
    cmd = WorkflowDriverCommand(cmd="start_agent", wf_id="w", node_id="n")
    assert cmd.resource_limits == {}
    assert cmd.resource_enforcement == ""


def test_jsonrpc_start_agent_passes_resource_fields(tmp_path: Path) -> None:
    """JSON-RPC start_agent 参数透传（可选覆盖，经 _handle_request 全链路）。"""
    driver, manager = _make_driver(tmp_path)
    payload = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "start_agent",
        "params": {
            "cmd": "start_agent",
            "wf_id": "wf-2",
            "node_id": "n9",
            "agent_type": "codex",
            "resource_limits": {"pids_max": 32},
            "resource_enforcement": "soft",
        },
    }
    response = asyncio_run(driver._handle_request(payload))
    resp = json.loads(response)
    assert "error" not in resp
    assert resp["id"] == 7

    config = manager.requests[0].config
    assert config["resource_limits"] == {"pids_max": 32}
    assert config["resource_enforcement"] == "soft"


def asyncio_run(coro):
    import asyncio

    return asyncio.new_event_loop().run_until_complete(coro)
