# Desktop Bridge — 冻结契约（G1 第一片）

> 真源：`docs/architecture/gnome-integration-plan-v0.1.md` §4.1–§4.5、§6 G1、§9、§12 步骤 2。
> 契约代码：`desktop/bridge/contract.py`（唯一事实源）；骨架：`desktop/bridge/service.py`；
> 激活文件：`desktop/data/io.github.guzhujushi.Trimum.{service,xml}`；
> 纯 Python 测试：`tests/test_desktop_bridge.py`；真 bus 冒烟：`desktop/bridge/smoke_dbus.py`。

## 1. 状态

- **G1 契约冻结 + Mock 骨架**：D-Bus 名/路径/接口、8 方法签名、3 信号、6 错误名、JSON schema、
  幂等与调用者认证规则已冻结；`MockCore` 覆盖全部 8 个方法，`BridgeService.handle` 为统一入口。
- **live 接线待 U1/U2 与 G1 第二片**：本片不接 live Runtime、不调用 Core IPC、不改 `src/trimum_core/`。
- `ResolveApproval` 在 live 接线前**不得声称可信**：Mock 的 challenge（`demo-challenge`）只是
  契约测试夹具，不是生产安全机制。

## 2. 身份 / 激活 / 通知

| 项 | 值 |
|---|---|
| D-Bus 名 | `io.github.guzhujushi.Trimum` |
| 对象路径 | `/io/github/guzhujushi/Trimum` |
| 接口 | `io.github.guzhujushi.Trimum.Bridge1` |
| 激活方式 | 按需 D-Bus 激活（`.service` 文件，`Exec` 指向 `-m desktop.bridge.service`）+ 空闲超时退出 |
| 空闲超时 | 默认 **60 秒**；解析顺序固定：显式参数 `--idle-timeout` > 环境变量 `TRIMUM_BRIDGE_IDLE_TIMEOUT` > 配置键 `desktop.bridge.idle_timeout_seconds` > 默认 60.0；缺失/坏值/非正数一律静默走默认（只保留 `contract.resolve_idle_timeout()` 一个入口，不散落） |
| 通知归属 | **通知由 Core 直发，不经 Bridge**；本接口只发 `StatusChanged` / `RunChanged` / `ApprovalPending` 三个信号 |

## 3. 方法 / 信号 / 错误 / 超时

| 方法 | D-Bus 签名 | 返回 | 语义 | 超时 |
|---|---|---|---|---|
| GetCapabilities | `()` | `s` JSON | 版本、能力列表、后端模式（`mock`/`live`）、只读 | 10s |
| GetStatus | `()` | `s` JSON | Core 连接状态 + 脱敏投影 + `sequence` | 10s |
| SubmitTask | `(s task_json)` | `s` JSON `{request_id, run_id}` | 结构化任务；本片 Mock 只登记 | **30s** |
| CancelRun | `(s run_id)` | `s` JSON `{cancelled: bool}` | 指定 run；未知 `NotFound`；已结束/重复 `Conflict` | 10s |
| GetRunSnapshot | `(s run_id)` | `s` JSON | 权威状态的脱敏投影 | 10s |
| OpenApproval | `(s approval_id)` | `s` JSON | 打开审批（**不代表同意**；本片只返回摘要） | 10s |
| ResolveApproval | `(s approval_id, b accepted, s challenge)` | `s` JSON | 仅处理待决请求的显式授权；校验 challenge 且一次性 | 10s |
| InvokeDesktopAction | `(s action_json)` | `s` JSON | 仅执行已登记动作枚举；未知动作 `InvalidArgument` | 10s |

信号（payload 同为单个 JSON 字符串）：`StatusChanged(s status_json)`、`RunChanged(s run_json)`、
`ApprovalPending(s approval_json)`。Mock 在 SubmitTask/CancelRun 后至少发一次 `RunChanged`，
在 ResolveApproval 后至少发一次 `ApprovalPending`，并在这些变更后附带 `StatusChanged`。

D-Bus 错误名（**只有这 6 个，不许自创**）：
`io.github.guzhujushi.Trimum.Error.{InvalidArgument, Forbidden, NotFound, Conflict, Unavailable, Internal}`。
未知异常一律映射 `Internal`，消息脱敏（不回显路径/堆栈）。

超时口径由 `contract.METHOD_TIMEOUTS` 冻结：**SubmitTask 30s，其余 10s，空闲退出 60s（可配置）**；
调用方必须按此设置 D-Bus 调用超时。

## 4. JSON schema

所有 payload 用 `ensure_ascii=False, separators=(",", ":")` 序列化；字段顺序无关；
严格校验结构、字段类型与长度，拒绝未知键、拒绝任意 dict 透传。

- **SubmitTask 入参**：`{"client_request_id": str(1..128, 仅 [A-Za-z0-9._:-]), "agent_type": str(1..64), "prompt": str(1..20000), "cwd": str(0..4096) | null, "metadata": {"workspace": str(0..256) | null}}`。
  拒绝未知顶层键；`cwd`/`workspace` 不许含 `..`；`workspace` 非 null 时必须是绝对路径；`metadata` 只允许 `workspace` 一个键。
- **RunSnapshot**：`{"run_id", "request_id", "status": queued|running|completed|failed|cancelled, "agent_type", "created_at": float, "updated_at": float, "exit_code": int|null, "detail": str(<=500), "sequence": int}`。
- **Status**：`{"version", "backend": mock|live, "core_connected": bool, "running_count": int, "pending_approvals": int, "degraded": bool, "detail": str(<=500), "sequence": int, "updated_at": float}`。
- **Approval**：`{"approval_id", "run_id", "agent_id", "tool", "risk", "reason": str(<=500), "created_at": float, "expires_at": float, "status": pending|accepted|rejected|expired}`。
  **不包含** command / cwd / 完整提示词 / 密钥 / 文件内容；challenge 是内部字段，不上线。
- **Capabilities**：`{"version", "backend": mock|live, "methods": [str], "signals": [str], "limits": {"max_prompt_bytes": int, "idle_timeout_seconds": float}}`。

## 5. 幂等

- `SubmitTask` 以 `client_request_id` 为幂等键，**进程内保留 10 分钟**（`IDEMPOTENCY_TTL_SECONDS=600`）。
- 同键同 payload ⇒ 返回首次的 `{request_id, run_id}`；同键不同 payload ⇒ `Conflict`。
- 键过期后同键视为新任务（进程级，重启即清空）。

## 6. 调用者认证（本片即实现，Mock 也测；defense-in-depth）

- `Caller(uid, pid)` 由 D-Bus peer 凭据解析：`org.freedesktop.DBus.GetConnectionUnixUser` +
  `GetConnectionUnixProcessID`（sender）；解析失败/匿名 sender ⇒ `Forbidden`。
- 规则（`contract.authorize_caller`，fail-closed）：
  1. `caller.uid == euid`（缺省 `os.geteuid()`），否则 `Forbidden`；
  2. `/proc/<pid>/cgroup` 文本命中任一 blocked marker ⇒ `Forbidden`。默认 markers 来自
     `TRIMUM_DELEGATED_CGROUP_ROOT` 环境变量 / 配置键 `desktop.bridge.delegated_cgroup_root`，
     为空时只用 `"trimum-agent"`；cgroup 读不到 ⇒ fail-safe 拒绝（绝不静默放行）。
- `proc_root` / `euid` 可注入，测试用假 `/proc`。
- **同 UID 仍不是「真人授权」；Core 才是最终授权者。** 本闸门只挡「被代理的 agent 进程」这类已知形态。

## 7. 安全不变量

1. **Core 最终授权**：Bridge 只是脱敏投影 + 显式授权通道；任何「同意」必须落在 Core 的审批裁决上。
2. **不执行任意 shell / 任意 D-Bus 调用**：`InvokeDesktopAction` 只接受已登记动作枚举
   （`open_run` / `open_approval`），且键集合精确匹配；D-Bus 侧只暴露冻结的 8 个方法。
3. **不暴露 secrets**：所有 payload 与错误消息均不含 command / cwd / 完整 prompt / token / 密钥；
   未知异常映射 `Internal` 且消息脱敏。
4. **Bridge 不拥有 Runtime**：Mock 只登记内存状态；live 接线下 Runtime 的所有权仍归 Core。

## 8. Mock 与 live 的边界

- **Mock（本片）**：内存 + 单个 `threading.RLock`；`queued → running` 用 `time.time()` 惰性推进
  （创建后 1 秒，`RUN_START_DELAY_SECONDS`，**不真起线程**）；`sequence` 每次状态变更单调 +1；
  预置 demo 审批（`approval-demo` / `demo-challenge`，1 小时过期）；`backend="mock"`、
  `core_connected` 恒为 `true`（不代表 live 可达性）。
- **live（G1 第二片 + U1/U2）**：替换 Core 实现（Core IPC / Runtime 接线），
  `BridgeService`、契约常量、introspection XML、测试入口全部不变；`backend` 变为 `live`。
- live 接线前，`ResolveApproval` 的 challenge 校验**不得**被描述为可信授权。

## 9. 回退

- 停用 D-Bus 激活（卸载/删除 `desktop/data/*.service`）或直接整体删除 `desktop/bridge`：
  **Core 与 CLI 完全不受影响** —— Bridge 与 Core/CLI 无共享进程、无共享端口、无 `src/trimum_core/` 依赖
  （`trimum_core.config` 是延迟 + 包裹的可选读，缺失/坏配置静默走默认）。

## 10. 已知限制

- 同 UID 不是真人授权（§6）：被代理的 agent 只能被 marker 挡住，不能被「认证」。
- 断线后状态可回放的前提：**现有 EventBus 仅内存 100 条** —— 超出窗口的变化无法补发；
  重连方必须主动 `GetStatus` / `GetRunSnapshot` 拉权威态，不得依赖信号补播。
- Mock 的 run 永不进入 `completed`/`failed`（无执行）；`exit_code` 恒为 `null` 直到 live 接线。
- 幂等表与全部状态都是进程级：进程随空闲超时退出即清零（契约允许，调用方重试需容忍）。
