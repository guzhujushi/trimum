# 统一资源策略（ResourcePolicy）契约 — R1-11

> 状态：**设计冻结（2026-12-09）**，实现按 R1-11a/b/c 三片落地。
> 本文是 R1-11 的真源；`docs/architecture/agent-runtime.md` §4.4 / §6 只保留摘要并引用本文。
> 约束来源：`TODO.md` R1-11 五条最高验收 + AGENTS.md「配置优先 / 不静默降级 / 观测失败不拖垮业务」。

## 1. 目标与非目标

目标：所有会派生进程的入口共用 **同一个** `ResourcePolicy` 解析与收紧逻辑；hard 在 exec 前生效、
读回内核实值、失败拒绝启动并清理整组；soft 允许运行但必须显式标注降级。

非目标（本片不做）：
- 不引入第三套资源控制（AgentCgroup 接入仍在本片之后）。
- 不改 Tool Gateway / 沙箱 / 审批语义；不把 cgroup 强加给无进程的工具调用。
- 不改 CLI 命令面计数（顶层 25 / 总数 87）。
- 不新增常驻服务 / root helper。

## 2. 现状清单（为什么要统一）

| 路径 | 策略构造点 | 执行器 | 当前缺口 |
|---|---|---|---|
| `AgentManager.spawn` | `resource_limits_from_config` + `resource_enforcement_from_config` | `CgroupV2Controller` + `agent_launcher.launch_agent` | 读回值只在 `detail` 字符串里，`runtime.resource.cpu_max/memory_max` 恒空 |
| `delegation.delegate` / `default_spawn` | `runtime_adapter` 准入 + `agent_launcher.run_agent` | `systemd-run --user`（`sandbox_limits`） | 准入 `verified=None` ⇒ hard 永远拒绝；unit 属性未读回，`limits_state` 只证明“可用” |
| `workflow_runtime` codex 节点 / `mcp_client` stdio | `runtime_process.spawn_local` 内读全局 `default_resource_enforcement()` | 叶子 cgroup（`TRIMUM_DELEGATED_CGROUP_ROOT`） | 策略不看调用方；不读回成员/限额；soft 状态只有一个字符串 |
| CLI `agent spawn` / HTTP `/api/agents/spawn` | 无，全走 manager 默认 | 同上 | 无 per-call 策略入口（可接受，但需与统一解析一致） |
| CLI exec / ask / HTTP `/api/execute` | `runtime_adapter` | ToolGateway（无子 cgroup） | hard 不可满足时 fail-closed（保持） |

## 3. 核心对象

在 `resource_controller.py` 增加（全部为**新增**，旧函数保留）：

```python
@dataclass(frozen=True)
class ResourcePolicy:
    enforcement: str = "soft"          # "hard" | "soft"
    limits: ResourceLimits = field(default_factory=ResourceLimits)
    source: str = "default"            # 最紧一层的来源标签，用于审计
    specified: frozenset[str] = frozenset()  # 本层显式收紧过的字段
```

解析函数（纯函数，不读环境以外的状态）：

```python
def resource_policy_from_config(
    config: Mapping[str, Any] | None,
    *,
    base: ResourcePolicy | None = None,
    source: str = "request",
    default_enforcement: str | None = None,
) -> ResourcePolicy: ...

def resolve_resource_policy(
    *,
    explicit: ResourcePolicy | None = None,
    request_config: Mapping[str, Any] | None = None,
    manager_config: Mapping[str, Any] | None = None,
    parent: ResourcePolicy | None = None,
    source: str = "runtime",
) -> ResourcePolicy: ...
```

- `ResourcePolicy` 是**只读**的；任何合并返回新对象。
- `parent` 是上一级（父 Agent / 父 workflow）策略，只能作为上限。
- `resource_limits_from_config()` 保留为兼容包装：`resolve_resource_policy(request_config=config).limits`，
  默认值行为必须与 2026-12-09 基线逐字段一致。

## 4. 收紧规则（取交集、只收紧不放宽）

按层从松到紧：`ResourceLimits()` 默认 → 全局配置（`agent_manager.resource_limits`）→
env（仅 `TRIMUM_RESOURCE_ENFORCEMENT`）→ 请求/节点配置 → 父策略 → 显式 `ResourcePolicy`。
后层只能收紧：

| 字段 | 收紧规则 | 说明 |
|---|---|---|
| `max_cpu_percent` / `max_memory_mb` / `max_file_writes_per_minute` / `max_network_requests_per_minute` | 非正值 = 无限制；`tighten(old,new)` = `0 if old<=0 and new<=0 else min(正数集合)`，已有限制时 `new<=0` 不得放宽 | `0` 是既有 sentinel，不能误当 0% |
| `memory_high_bytes` / `swap_max_bytes` / `pids_max` | `None` = 本层未指定；两者都有取 `min`；只有一层有则取该值 | 未指定 ≠ 无限制 |
| `enforcement` | 任一层 `hard` ⇒ `hard`；`soft` 不能覆盖 `hard` | 父 hard 子必 hard |
| `source` | 取最紧一层的来源标签（hard 优先，其次最后收紧层） | 只用于证据/审计 |

配置缺失、坏值、未知键 ⇒ 该层**静默跳过**（不抛异常）；`resource_enforcement` 非法值按 `soft`。

## 5. hard / soft 语义与证据

| 场景 | hard | soft |
|---|---|---|
| 控制器支持 `prepare_cgroup` + `preexec_hook` | 必须 `prepared=True`，否则**不启动** | 尽力准备；失败仍启动 |
| exec 前 | `preexec` 入组；限额文件已写入 | 同左（能准备就准备） |
| exec 后读回 | `cgroup.procs` 含 PID **且** `cpu.max` / `memory.max` 实值等于请求值 | 读回成功则 `verified=True`；失败不杀，标 `degraded` |
| 控制器不支持 / 平台不支持（`PsutilController`） | 拒绝启动，返回 `FAILED` + `failure_stage=RESOURCE` | 启动，结果 `degraded=True` + `detail` 写明无执行前保证 |
| 读回不一致 | 终止整组（`kill_cgroup` → 进程树兜底）后 `FAILED` | 继续运行，标 `degraded` + 实值证据 |
| 准入侧（`runtime_adapter`） | `verified is not True` ⇒ 不调用执行器，`DENIED`（保持 R1-10 语义） | `verified=None`，允许执行 |

**证据字段**：`CgroupApplyResult` 新增 `cpu_max: str = ""`、`memory_max: str = ""`（读回实值，
读不到也填实际读到的内容或空串）；`runtime_adapter` 的 `spawn_result_contract` /
`delegation_result_contract` / `execution_result_contract` 增加可选 `cpu_max` / `memory_max` 参数，
写入 `RuntimeResultContract.resource`。`degraded` 与 `detail` 必须能回答“哪一维没保证”。

## 6. 执行器映射

1. **cgroup 执行器**（`AgentManager` / `RuntimeProcess`）：
   `prepare_cgroup` → `preexec_hook` → spawn → `assigned_pids` + 限额读回 → 失败 `kill_cgroup`。
   每次 spawn 使用**独占叶子**（`reserve_run` / `agent_id`），停止时清理整棵子树。
2. **systemd-run 执行器**（`delegation` → `agent_launcher.run_agent`）：
   `sandbox_limits.Limits` 必须由同一 `ResourcePolicy` 派生（内存 MiB → bytes；CPU 百分比 → `CPUQuota`）；
   hard 时通过 `systemctl --user show -p MemoryMax -p CPUQuotaPerSecUSec` 读回，值不一致 ⇒ 停单元 + FAILED；
   `limits_state` 只能写 `systemd`（已读回）或 `unsupported`/`off`（降级），不得仅凭“二进制存在”宣称生效。
3. **无进程执行器**（ToolGateway）：hard 不可验证 ⇒ 准入拒绝（保持现有 fail-closed）；soft 正常执行，
   资源字段标 `verified=None`、`degraded=False`（工具调用本身没有 cgroup 限额可降级）。

## 7. 配置

| 键 | env | 默认 | 语义 |
|---|---|---|---|
| `agent_manager.resource_enforcement` | `TRIMUM_RESOURCE_ENFORCEMENT` | `soft` | 全局 hard/soft |
| `agent_manager.resource_limits.max_cpu_percent` | — | `80` | 单核百分比 |
| `agent_manager.resource_limits.max_memory_mb` | — | `512` | MiB |
| `agent_manager.resource_limits.max_file_writes_per_minute` | — | `60` | 次/分 |
| `agent_manager.resource_limits.max_network_requests_per_minute` | — | `30` | 次/分 |
| `agent_manager.resource_limits.memory_high_bytes` / `swap_max_bytes` / `pids_max` | — | 未设 | 可选 cgroup 上限 |
| `agent_manager.delegated_cgroup_root` | `TRIMUM_DELEGATED_CGROUP_ROOT` | 未设 | 叶子 cgroup 父目录 |

解析顺序：**显式参数 > 请求/节点配置 > env > 配置文件 > 默认**；缺失/坏值静默走默认。
per-node / per-MCP 可写 `resource_limits` 与 `resource_enforcement`（形状与 spawn config 相同）。

## 8. 实现分片（工单边界）

- **R1-11a 契约与准入统一（DS）**：`resource_controller.py`（`ResourcePolicy` / 解析 / 收紧 /
  `CgroupApplyResult` 读回字段）、`runtime_adapter.py`（证据透传）、`agent_manager.py`（改用统一解析）。
  测试：`tests/test_resource_controller.py`、`tests/test_agent_manager.py`、`tests/test_runtime_adapter.py`。
- **R1-11b 执行后端统一（DS）**：`runtime_process.py`（`RuntimeRequest` 带 policy；post-spawn 读回成员/限额；
  hard 失败 kill + 抛 `SandboxError`）、`workflow_runtime.py`（codex 节点透传节点策略）、
  `mcp_client.py`（MCP 定义策略）。测试：新增 `tests/test_runtime_process.py` + 追加
  `tests/test_workflow_codex_node.py` / `tests/test_mcp_client.py`。
- **R1-11c 委派 / 入口统一（DS）**：`delegation.py`（`default_spawn` 把 policy 传给 `run_agent`）、
  `agent_launcher.py` + `sandbox_limits.py`（`Limits` 由 policy 派生；systemd-unit 读回；
  失败停单元）、`workflow_event_driver.py`（节点策略透传 spawn）、`cli/commands/agent.py`（本地/远程
  spawn 读同一配置）。测试：`tests/test_delegation.py`、`tests/test_agent_launcher_run.py`、
  `tests/test_sandbox_limits.py`、`tests/test_workflow_event_driver.py`（若存在）、`tests/test_cli_agent.py`（若存在）。

每片独立可验收；默认 `soft` 下旧行为必须逐字段等价（旧测试零改动通过），新增能力只在显式 hard /
显式限额时生效。

## 9. 验收对照（TODO R1-11 五条）

1. hard exec 前生效：`prepare_cgroup` 在 `launch_agent` 之前；单测断言调用顺序与 hook 落点。
2. 读回实值：`CgroupApplyResult.cpu_max/memory_max` 与 `runtime.resource.cpu_max/memory_max` 非空且等于请求；
   读回不一致用例必须 FAIL。
3. 清理整组：stop / 超时 / hard 失败三条路径都断言 `kill_cgroup` 或进程树清理被调用，子进程不存活。
4. 平台不支持 / 准备失败 / 读回不一致：hard 一律 `FAILED`（或准入 `DENIED`），不允许启动。
5. soft 降级显式：结果 `degraded=True` + `detail` 含具体原因；silent 降级测试必须失败。

全量基线以当轮 `git archive` 纯净树为准；测试必须在沙箱外、清代理 env、`--basetemp /tmp/...` 下运行。
