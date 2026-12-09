# RuntimeKernel 公共契约（R1-10a）

## 状态

- **R1-10a：契约冻结** —— 本文件冻结 `RuntimeKernel` 最小请求/结果的**公共字段**（数据形状 + 构造期不变式）。
- **不是“已实现统一 RuntimeKernel”**：本轮只新增纯数据模块 `src/trimum_core/runtime_contract.py` 与本契约文档，
  **不改任何调用链**、不接 Tool Gateway、不改 sandbox / policy / audit 语义。
- 旧 schema 仍是各入口的**执行实现**；**R1-10b / R1-10c 才做适配**（把六入口的读写侧收敛到本契约）。

## Schema 与来源模块

- schema：`trimum.runtime/v1`（常量 `RUNTIME_CONTRACT_SCHEMA`）。
- 模块：`src/trimum_core/runtime_contract.py`（纯数据：只 import `dataclasses` / `enum` / `typing`；
  不 import `runtime_process` / `tool_gateway` / `agent_manager` / `delegation` / `workflow_runtime`，
  不读写文件 / 环境变量 / 网络 / 进程）。
- 类：`RuntimeRequestContract` / `RuntimeResultContract` + 子证据 `PolicyDecision` / `SandboxState` / `ResourceDecision`。
- 新类与执行模块并存：`runtime_process.RuntimeRequest` 仍是 WorkflowRuntime 内部实现，本契约不覆盖、不 import 它。

## 枚举（值逐字冻结）

- `RuntimeEntry`：`ask` / `exec` / `http.execute` / `agent_manager.spawn` / `delegation.run_agent` / `workflow.runtime`。
- `PolicyOutcome`：`allow` / `confirm` / `deny` / `not_applicable` / `unknown`。
- `RuntimeStatus`：`unknown` / `running` / `succeeded` / `failed` / `denied` / `cancelled`。
- `RuntimeFailureClass`：`none` / `execution` / `observability` / `security_audit`。
- `RuntimeFailureStage`：`none` / `request` / `policy` / `sandbox` / `resource` / `execution` / `observation` / `audit`。

## 字段（名称 / 顺序 / 默认值）

`RuntimeRequestContract`：`entry`, `request_id`, `source`, `source_type="unknown"`, `argv=()`, `cwd=None`,
`environment={}`, `limits={}`, `run_id=None`, `agent_id=None`, `workflow_id=None`, `tool_call_id=None`, `payload={}`。

`RuntimeResultContract`：`entry`, `request_id`, `status=unknown`, `run_id=None`, `agent_id=None`, `workflow_id=None`,
`tool_call_id=None`, `policy=PolicyDecision()`, `sandbox=SandboxState()`, `resource=ResourceDecision()`,
`failure_class=none`, `failure_stage=none`, `exit_code=None`, `error=""`, `payload={}`。

`PolicyDecision`：`outcome=unknown`, `risk=""`, `action=""`, `reason=""`, `source=""`。

`SandboxState`：`sandbox=""`, `seccomp=""`, `enforcing=None`, `detail=""`。

`ResourceDecision`：`enforcement="unknown"`, `requested=None`, `cpu_max=""`, `memory_max=""`, `verified=None`, `degraded=False`, `detail=""`。

## 构造期不变式

- `entry` / `PolicyDecision.outcome` / `status` / `failure_class` / `failure_stage` 允许传枚举成员或其字符串值，
  统一归一化为枚举（frozen dataclass 用 `object.__setattr__`）；非法值抛 `ValueError`。
- `request_id`（请求与结果）与请求侧 `source` 必须非空、非纯空白；违反抛 `ValueError`。
- `argv` 传 list 时归一化为 tuple。
- `ResourceDecision.enforcement` 仅 `hard` / `soft` / `unknown`（大小写归一化）；其他值抛 `ValueError`。
- `enforcement="hard"` 且 `degraded=True` ⇒ 抛 `ValueError`；`soft` 允许 `degraded=True`。
- `ResourceDecision.requires_refusal`：当且仅当 `enforcement == "hard"` 且 `verified is not True` 时为 True
  （`verified=None` 与 `False` 都拒绝，不把“未知”当成功）。
- `failure_class` 与 `failure_stage` 必须同时 `NONE` 或同时非 `NONE`；一真一假抛 `ValueError`。
- `status == SUCCEEDED` 时，`failure_class` 不得是 `EXECUTION` / `SECURITY_AUDIT`，违反抛 `ValueError`；
  `OBSERVABILITY` 可出现在成功结果上，不得阻断成功。
- `RuntimeResultContract.blocks_success`：仅 `EXECUTION` / `SECURITY_AUDIT` 返回 True；`NONE` / `OBSERVABILITY` 返回 False。

## 六入口兼容矩阵

| 入口 | 现有执行 schema（仍是实现真源） | 契约映射 |
|---|---|---|
| `trm ask`（`ask`） | `AgentLoop` 消息 envelope；工具仍走 `ToolGateway` | entry=`ask`，请求/结果字段收敛到公共契约 |
| `trm exec`（`exec`） | `ExecuteRequest` / `ExecuteResponse` | entry=`exec` |
| HTTP `/api/execute`（`http.execute`） | 同一 `ExecuteRequest` / `ExecuteResponse` schema | entry=`http.execute` |
| `AgentManager.spawn`（`agent_manager.spawn`） | `SpawnRequest` / `SpawnResponse`；资源策略从 config 读回 | entry=`agent_manager.spawn`，`resource` 证据回填 |
| `delegation.run_agent`（`delegation.run_agent`） | `DelegationRequest` / `DelegationResult` | entry=`delegation.run_agent` |
| `WorkflowRuntime`（`workflow.runtime`） | 现有 `runtime_process.RuntimeRequest` 的 request_id / sandbox / seccomp / resource 证据 | entry=`workflow.runtime` |

> 旧 schema 仍是各入口的**执行实现**；R1-10b / R1-10c 才把六入口适配到本契约的读写侧。
> 本轮**不引入绕过 Tool Gateway 的通道**：所有工具调用仍经由既有 `ToolGateway` 审批通道。

## 失败语义

- **执行 / 安全审计失败阻断业务**：`failure_class ∈ {execution, security_audit}` ⇒ `blocks_success = True`，结果不得为成功。
- **观测失败只标注，不把业务判失败**：`failure_class = observability` 只记录 `failure_stage`，`blocks_success = False`，`status` 仍可为 `succeeded`。
- **hard 资源未知读回必须拒绝**：`enforcement = hard` 且 `verified is not True`（含未知 `None`）⇒ `requires_refusal = True`，必须拒绝执行。

## 边界（本轮红线）

- 本轮**不绕过 Tool Gateway**：本契约是纯数据形状，不新增任何执行 / 旁路入口。
- 不接入任何调用方；不改 sandbox / policy / audit 语义；不做顺手优化或跨模块重构。
