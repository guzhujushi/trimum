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

## 11. live 接线与残余风险（G1 第二片，2026-12-12 追加）

> 本节为追加记录；§1–§10 为 G1 第一片冻结内容，不改写。

### 11.1 live 接线方式

- **只复用现有 IPC，不另建执行通道**：`desktop/bridge/live.py` 的 `LiveCore` 与
  `MockCore` 同接口（capabilities / status / submit_task / cancel_run / run_snapshot /
  open_approval / resolve_approval / invoke_desktop_action），但每个动作只经
  `RpcClient.call` 调 Core 已有 RPC，白名单方法为
  `health` / `agents.spawn` / `agents.get` / `agents.stop` / `agents.list` /
  `events.history` / `approvals.list` / `approvals.open` / `approvals.resolve`。
  `desktop/` 下不得出现 `subprocess` / `os.system` / `shell=True`（`tests/test_desktop_security.py`
  有源码级断言）。`submit_task` 只发 `agents.spawn`（`config.env` 恰好三键
  `TRIMUM_TASK` / `TRIMUM_WORKSPACE` / `TRIMUM_CLIENT_REQUEST_ID`），
  **run_id = Core 返回的 agent_id**；Bridge 本地不起任何进程。
- **backend 选择（默认仍 mock）**：`contract.resolve_backend(explicit)`，优先级
  显式参数 > env `TRIMUM_BRIDGE_BACKEND` > Config `desktop.bridge.backend` > `"mock"`；
  只接受 `mock` / `live`（大小写不敏感），其它 / 缺失 / 配置坏 ⇒ 静默 `"mock"`。
  `service.create_service(backend=None, *, core=None)` 装配：显式 `core=` 永远优先；
  `main()` 的 `--backend {mock,live}` 默认 None = `resolve_backend()`。
- **审批链路（§8 的 live 前提落地）**：Core 侧新增 `ApprovalChallenges`
  （`token_urlsafe(32)`、同 id 覆盖、`verify_and_consume` 一次性 + TTL + 常数时间比较、
  线程安全；TTL 读 `desktop.bridge.approval_challenge_ttl_seconds`，缺失/坏值静默 120.0）
  与 `approvals.list` / `approvals.open` / `approvals.resolve` 三条 IPC 路由
  （`register_approval_routes`；resolve 必须经 `ApprovalStore`，成功记录
  `decided_by="desktop-bridge"`）。Core 侧 approvals.* 另先过调用方身份校验
  （fail-closed，与 Bridge 侧 `contract.authorize_caller` 同路：SO_PEERCRED
  pid/uid + `/proc/<pid>/cgroup` delegated marker 检查，marker 默认
  `trimum-agent`、env `TRIMUM_DELEGATED_CGROUP_ROOT` 可覆盖）：未授权一律返回
  `{"ok": false, "error": "forbidden"}`，open 不签发挑战、resolve 不消费挑战、
  不碰 `store.decide` —— 沙箱内 Agent（delegated cgroup）不可自批。
  Bridge 侧 `open_approval` 拿到的 challenge
  **只留 Bridge 进程内**（wire schema 无该字段，冻结）：`ResolveApproval` 的
  空 challenge 由本进程回填最近一次 open 的挑战，最终由 Core 校验裁决；
  challenge 错 / 已用 / 过期 ⇒ `Forbidden`，非 pending ⇒ `Conflict`，
  不存在 ⇒ `NotFound`。至此 §8「live 接线前 challenge 不得视为可信授权」的限制解除——
  但 Core 仍是最终授权方（§7 不变）。
- **信号轮询**：LiveCore 新增 `poll_once()`，拉一次 `events.history(limit=50)`，
  只产出冻结的 `RunChanged` / `ApprovalPending` 两类待发信号，进程内按
  (信号, id) 去重，无变化返回 `[]`；任何失败静默返回 `[]`（只记日志），
  绝不拖垮 D-Bus 方法。`sequence` 仍是 Bridge 侧唯一单调计数器。
- **失败语义**：连接异常 / `RpcError` ⇒ 固定脱敏串 `Unavailable`（绝不内嵌异常
  文本 / 路径 / 参数）；单次方法调用最多一次连接尝试，不内部重试；
  `status` 断线时不抛，返回 `core_connected=false, degraded=true`。
- **调用者闸门**：Gio 壳在 `handle` 之前先跑 `contract.authorize_caller`
  （uid 对齐 + `/proc/<pid>/cgroup` marker 检查，读不到 cgroup 即拒），
  拒绝时任何 core RPC 都不会发生（0 次调用可取证）。

### 11.2 残余风险（live 切片未覆盖的部分）

1. **真实 daemon 端到端未验证**：全部 live 测试用 fake rpc（不起真实
   daemon / socket / D-Bus 总线）；真实 `RpcClient` + 真实 `ApprovalStore` +
   真实 `EventBus` 的端到端路径仍需真机冒烟（`desktop/bridge/smoke_dbus.py`
   只覆盖第一片骨架面）。
2. **真实 codex agent 链路未验证**：`agents.spawn` → AgentManager → Tool Gateway →
   codex 运行时的整链（含 env 三键注入 agent 进程）未在真实 agent 上跑过；
   `codex_command` 参数仅预留，本片不构造、不执行任何命令。
3. **会话总线激活未验证**：D-Bus 激活 / 会话总线在真实 GNOME 会话中的
   自启、`_peer_caller` 的 uid/pid 解析、idle 超时退出行为未实测。
4. **exit_code 口径**：Core `AgentInfo` 无真实退出码字段 ⇒ `completed` 记 0、
   其余（含 `failed`）记 `null`，不编造；真实退出码需 Core 侧扩展（超出本片）。
5. **同 UID 仍不是真人**（§6）：delegated cgroup marker 只能挡「已知被代理的
   agent」，挡不住同 uid 的任意伪装进程；最终授权永远在 Core。
6. **challenge 生命周期是进程级**：Bridge 在 open 之后、resolve 之前被杀，
   进程内缓存的挑战丢失，调用方需重新 `OpenApproval` 取新挑战；
   Core 侧挑战 TTL（默认 120s）到期同样需要重开。
7. **信号窗口**：`poll_once` 去重是进程级的，Bridge 重启后会从
   `events.history` 现有窗口（内存 100 条，§10）重新发出未去重信号；
   重连方必须以 `GetStatus` / `GetRunSnapshot` 的权威态为准。

## 12. G2 Shell 第一片：GNOME Shell 扩展（2026-12-12 追加）

**交付**：`desktop/gnome-shell/`（GNOME 46 ESM，uuid `trimum@guzhujushi.github.io`）：
`extension.js` / `metadata.json` / `prefs.js`（Adw 偏好页）/
gschema 源码在 `desktop/data/io.github.guzhujushi.Trimum.gschema.xml`
（`glib-compile-schemas --strict --dry-run` 过）。静态契约测试：
`tests/test_desktop_shell.py`（不依赖真机 Shell / 会话总线）。

**能力面（Shell 侧只读，不写任何 D-Bus 方法）**：
- 快捷键：`Main.wm.addKeybinding`（键名 `toggle-trimum`，
  `Shell.ActionMode.NORMAL`），绑定来自 GSettings
  `io.github.guzhujushi.Trimum` 键 `toggle-trimum`（type `as`），默认
  `['<Super><Alt>space']`
  （决策 6，可配置；不走 GlobalShortcuts Portal，§3.1）。触发时按 desktop id
  `io.github.guzhujushi.Trimum.desktop` 用 `Gio.AppInfo` 找到控制中心应用并
  启动；找不到应用只在菜单状态行提示「未找到控制中心应用」，不抛错、不阻塞
  Shell 主线程（扫描推迟到 idle）。
- Quick Settings：网格条目（实时摘要：运行 / 待审批 / 降级）+ 面板状态
  指示器（●/○）。菜单只有三行：状态行（Bridge 连接 / Core 连接 / 运行数 /
  待审批数 / degraded 标记）、「打开控制中心」、「刷新状态」。
- 状态数据：全异步 `GetStatus`（`Gio.DBusProxy.new_for_bus` 八参 + `new_for_bus_finish` / `call_finish` 全异步回调，
  无任何同步 D-Bus 调用，决策 8）；菜单打开时刷新一次；订阅
  `StatusChanged`（直接更新）与 `ApprovalPending`（触发一次只读 GetStatus 取
  权威计数）。Bridge 不可达显示「未连接」，不崩溃、**不自动批准任何事**。

**边界（同 §7，不放宽）**：Shell 内无审批 / 提交 / 取消 / 调用桌面动作类
D-Bus 方法（`ResolveApproval` / `SubmitTask` / `CancelRun` /
`OpenApproval` / `InvokeDesktopAction` 在扩展源码中零出现）——审批与提交只在
GTK 控制中心（G2 第二片）；UI 不渲染 detail 原文与任何敏感字段
（command / cwd / prompt / env / token / secret）；错误信息不泄露内部路径 /
后端细节（§4.5 设计规则 5，fail-safe）。

**清理契约**：`disable()` 对称——`removeKeybinding`、断开全部信号
（`_connectSignal` 追踪 / `_disconnectSignals` 清理）、关闭并 destroy
菜单 / 指示器 / QS 条目、全部引用置空；异步回调带 `settings === null`
哨兵，enable/disable 可重复无泄漏（静态契约已测，真机验证为人工项）。

**安装 / 启用 / 禁用 / 回退**（GNOME 46，Wayland）：
1. 安装：把 `desktop/gnome-shell/` 整目录拷到
   `~/.local/share/gnome-shell/extensions/trimum@guzhujushi.github.io/`；
   再把 `desktop/data/io.github.guzhujushi.Trimum.gschema.xml` 复制到
   `<扩展目录>/schemas/` 并 `glib-compile-schemas <扩展目录>/schemas`。
2. 启用：设置 → 扩展 页面启用（无桌面会话环境下无 gnome-extensions CLI；
   可用 `gsettings get org.gnome.shell enabled-extensions` 校验）。
3. 禁用：扩展页关闭（走 `disable()`），或删目录后注销。
4. 回退：**禁用扩展即回退**——快捷键、QS 条目、面板指示器全部消失，
   Core / Bridge 完全不受影响；GTK 控制中心独立于扩展，仍可直接使用。

**已知限制**：
- 真机 enable/disable / 快捷键触发 / 菜单刷新**未自动验证**（开发环境无
  GNOME 46 会话），需人工确认：disable→enable 无泄漏、快捷键 ≤ 300ms 到
  面板、Bridge 离线不崩溃且显示「未连接」。
- 决策 6 的快捷键冲突核对（`Super+Alt+Space` 真机实测不占输入法 / 终端）
  为人工项。
- QS 条目为 Shell 46 原生写法：`QuickSettings.SystemIndicator` +
  `QuickSettings.QuickToggle` 子类，经
  `Main.panel.statusArea.quickSettings.addExternalIndicator` 注册。
- 状态刷新是「菜单打开 + 信号驱动」，无定时轮询（决策 8：Shell 主线程
  永不阻塞、最小空闲开销）。

## GTK 控制中心（g2-gtk-control-center）

- 运行：在仓库根目录执行 `python3 -m desktop.app.main`（需 PyGObject +
  Gtk 4 + Adw 1 与桌面会话；无 gi 时 client 逻辑仍可由测试覆盖）。
- .desktop 安装：把 `desktop/data/io.github.guzhujushi.Trimum.desktop`
  拷到 `~/.local/share/applications/`，并把其中 Exec 改为
  `env PYTHONPATH=<仓库路径> python3 -m desktop.app.main`
  （仓库内的 .desktop 保持相对入口，不硬编码个人绝对路径）。
- 回退：删除该 .desktop / 停用应用即回退，不影响 Core / Bridge /
  Shell 扩展。
- 审批流程：先打开审批详情后批准/拒绝按钮才可用；challenge 只存
  Bridge 进程内、不上线、不落盘不打日志，client 未 open 或已过期时不
  发送 ResolveApproval，open 后以空 challenge 发送，由 Bridge 回填最近
  一次 open 的挑战、最终由 Core 校验裁决（见 §11.1）；resolve 失败不
  自动重试；取消不产生副作用。
- 限制：无 ListRuns/ListApprovals，按 ID 查询；全部 D-Bus 调用异步，
  Bridge 离线时显示错误态不崩溃；真机 GTK 交互未自动验证，为人工项。

## Core 原生通知（g2-core-notifications）

- 行为：Core 在待审批请求落 ApprovalStore 成功后，经会话总线直发
`org.freedesktop.Notifications.Notify`（app_name=Trimum，不经 Bridge）；
通知只提示与打开详情（actions 只有 default），不在通知按钮上直接
批准/拒绝高风险操作，批准仍走控制中心先 open 后 resolve 的流程。
- 内容：正文只含 tool 与 risk 的脱敏文本（各只保留首个白名单 token
`[A-Za-z0-9][A-Za-z0-9_.-]*` 且不含 secret/token/password 等子串，其余一律
`unknown`），绝不含 command / cwd / reason 原文 / agent_id / 密钥类内容。
- 开关：默认开；环境变量 `TRIMUM_DESKTOP_NOTIFICATIONS=0` 关闭（坏值按
开处理，只读一次）。
- 消隐时长：默认 10000ms、有界；最高优先级已出现的候选决定结果，
已出现的 0 / 坏值 / 非整数直接回退默认 10000ms、不落下一级，只有候选缺失
才落下一级；可用环境变量 `TRIMUM_DESKTOP_NOTIFICATION_EXPIRE_MS` 或配置键
`desktop.notifications.expire_ms` 覆盖（显式参数 > env > 配置 > 默认）。
- 失败语义（fail-safe）：无会话总线 / 发送失败一律静默返回 False、绝不
抛错，不改变审批返回值与决策——通知失败只降可见性，不降安全边界，
也不把 confirm 变 allow/deny。
- 依赖：`trmd` 运行时需可 `import gi`（PyGObject）；`gi` 不可用
（如部署 venv 未装）时通知静默不发送、返回 False，不影响审批与决策；
本片不含打包 / 部署改动，部署时需自行保证运行环境有 PyGObject。
- 回退：关开关（`=0`）即回退，不影响 Core / Bridge / Shell 扩展 /
GTK 控制中心。
- 限制：点击通知打开详情依赖桌面环境对 default action 的处理，未真机
验证前不声称已通；通知本身不承载批准能力。

## G3 最小前台上下文（desktop/context.py，2026-12-13 追加）

- 定位：G3 步骤①「最小前台上下文契约 + 采集」。依赖 G1 已 PASS。
**纯 Python 契约层，不新增任何 Bridge D-Bus 方法与错误名**；仿
`desktop/bridge/contract.py` 纪律——模块顶层禁止 `import gi`/`Gtk`，
桌面包仍可无显示 / 无 Core 直接 `import`。
- 公开 API（exactly，`__all__` 钉死）：`UNKNOWN`、`ContextSnapshot`、
`capture_context`、`snapshot_to_dict`、`is_expired`。
- `ContextSnapshot`（`frozen` dataclass）十字段定序：
`source / captured_at / expires_at / scope / trust_level / consent /
app_id / workspace / file_uri / project_root`；**无**
`window_title` / `clipboard` / `content` 字段（结构上不存在）。
- 采集口径：provider 是零参 callable，返回 dict 或 None；只认
`app_id / workspace / file_uri / project_root / source` 五个键，其余键
（尤其 `window_title` / `clipboard` / `file_content`）一律丢弃不进快照。
- 固定契约字段：`scope` 恒 `foreground`、`trust_level` 恒 `untrusted`、
`consent` 恒 `pending`（非 provider 数据，传了也忽略，provider 不得伪造）。
缺失 / 空 / 非 str 的采集字段一律 `UNKNOWN`。
- 锁定（`session_locked=True`）：不采集——`app_id / workspace / file_uri /
project_root` 全 `UNKNOWN`、`source="locked"`、`consent="denied"`
（`scope` / `trust_level` 不随锁变，仍走默认）。
- TTL：`ttl_seconds` 非正 / 非有限 / 非数值一律回退 300；
`expires_at = captured_at + ttl`；provider 抛异常 / 返回非 dict 时
全 `UNKNOWN` 且不抛。
- 字段校验（对齐 contract `metadata.workspace` 口径）：`app_id` 只收
`[A-Za-z0-9._-]` 且 ≤128 字符；`file_uri` 只收 `file://` 前缀；
`workspace` / `project_root` 只收不带 `..` 的绝对路径；不满足即 `UNKNOWN`。
- `snapshot_to_dict`：十字段全出、绝不省略键，缺失 / 空串归一为
`UNKNOWN`，两个 float 字段原样透传。`is_expired`：`now >= expires_at`
（边界语义与 Bridge 现有到期判断一致）。
- 默认最小：只活动应用 ID + 工作空间；文件内容 / 剪贴板 / 窗口标题
**默认不采集**，每次需显式确认才分享（留待后续片，本片不做）。
- 测试：`tests/test_desktop_context.py`（纯 stdlib + pytest，无 `gi`、
无 D-Bus / 显示，不 `importorskip`；42 passed）。

## G3 SearchProvider2（desktop/search_provider.py，2026-12-13 追加）

- 定位：G3 步骤③「GNOME Shell SearchProvider2 注册与检索」。用的是 GNOME
Shell 标准 `org.gnome.Shell.SearchProvider2` 接口，**不是新增 Bridge 方法**；
§3 冻结契约（方法 / 信号 / 6 错误名 / 超时）不变，challenge 只留在 Bridge
进程内，Shell 侧不做审批 / 提交 / 取消，通知只提示不批准。
- 公开 API（exactly）：`SearchEntry(entry_id, kind, title, subtitle)`
（`frozen` dataclass，`kind` 只认 `skill/workflow/session/task/result`，
非法 kind 构造时抛 `ValueError`）；`SearchIndex(entries=())` /
`add(entry)` / `search(query, *, limit=10)`；`SearchProviderLogic`
（`get_initial_result_set` / `get_subsearch_result_set` /
`get_result_metas` / `activate_result`）；`register_search_provider(index,
*, bus=None)`。
- 检索口径：纯本地目录检索（title / subtitle / entry_id，大小写不敏感
子串）；空 / 空白 query 恒返回 `[]`；`limit` 非正回退 10、上限 50；结果按
kind 顺序 `skill < workflow < session < task < result` 再按 title（同题按
entry_id）确定性排序。`terms` 非 `list[str]` 时按空处理不抛；metas 的
缺失 id 跳过、不捏造（`description` 取 subtitle）；`activate_result` 只回
entry_id 供上层打开，**不执行、不审批、不提交**。
- 空闲 / 不触发口径：空闲搜索（`LaunchSearch`）是 no-op；模块无网络 / 模型
/ 其他 provider 依赖（顶层禁止 `import gi`，仅 `register_search_provider`
内 lazy import，gi 不可用时 `RuntimeError("gi unavailable")`）——空 / 空白
query 与空闲调用不触发任何后台检索，grep 可证。
- 注册：`desktop/data/io.github.guzhujushi.Trimum.search-provider.ini`
（`DesktopId=io.github.guzhujushi.Trimum.desktop` /
`BusName=io.github.guzhujushi.Trimum.SearchProvider` /
`ObjectPath=/io/github/guzhujushi/Trimum/SearchProvider` / `Version=2`）；
`register_search_provider` 先 `RequestName` 上述 BusName（已被其他实例持有
则继续导出），再在会话总线导出接口 5 方法，返回注册句柄（`unregister()`
摘除、幂等）。
- 回退口径：**删除该 ini 即关闭 SearchProvider**（Shell 不再发现 provider），
不影响 Core / Bridge / Shell 扩展；上下文采集的停用开关在 context 层（见上
G3 最小前台上下文节），与本模块无关。
- 测试：`tests/test_desktop_search_provider.py`（纯 stdlib + pytest；注册
测试只注入 stub 总线、从不连真 D-Bus，无 gi 的主机自动跳过 stub 分支并
验证 fail-closed）。

## G4 Tracker 只读检索（desktop/tracker_search.py，2026-12-13 追加）

- 定位：G4 步骤①「Tracker 3.7.1 只读适配（SPARQL 模板）」。本机无 LocalSearch3，
只走 Tracker3；纯 Python 契约层 + 注入 runner，**不新增任何 Bridge D-Bus
方法与错误名**，§3 冻结契约（方法 / 信号 / 6 错误名 / 超时）不变，challenge
只留在 Bridge 进程内，Shell 不做审批 / 提交 / 取消，通知只提示不批准。顶层
禁止 `import gi`/`subprocess`/网络模块；桌面包无显示 / 无 Core 可直接
`import`（纪律同 `desktop/search_provider.py`）。
- 公开 API（exactly，`__all__` 钉死）：`TrackerHit`（`frozen`，`uri` /
`title=""`）；`TrackerSearchResult`（`frozen`，`hits: tuple[TrackerHit,
...]=()` / `status="unavailable"` / `coverage="tracker_index_only"`；
`status` 只认 `ok/unavailable/timeout/invalid_query`、`coverage` 恒为
`tracker_index_only`，非法构造抛 `ValueError`）；`build_sparql(query, roots,
*, limit=20) -> str|None`；`TrackerSearcher(runner, roots, *, timeout=5.0)`。
- SPARQL 口径：单条只读 SELECT（模板骨架无 INSERT/DELETE/UPDATE 等写动词，
grep 可证），含 `LIMIT <n>`（limit 非正 / 非 int / bool 回退 20、上限 50）；
query 与每个 root 的 `file://` URI 以双引号字符串字面量内嵌并转义反斜杠 /
双引号 / 换行 / 回车 / 制表（query 无法闭合字面量注入）；本体用 Tracker3
v3（前缀 `http://tracker.api.gnome.org/ontology/v3/nie#` / `.../nfo#`，类
`nfo:FileDataObject`，属性 `nie:url` / `nfo:fileName` / `nie:title`；旧
NEPOMUK semantika 前缀一律不保留），该模板已对本机真实 Tracker 3.7.1 索引
只读验证（2026-12-13，探针在 /tmp、不写索引：无 Unknown property / class
错误、真实命中返回；root 的 STRSTARTS / 等于过滤、多 root `||`、
COALESCE 匹配、LIMIT 口径均按真实执行核实）；root 过滤用
`STRSTARTS(STR(?url), "file://<root>/")` 或等于 `"file://<root>"`，多 root
用 `||` 连接；文件名 / 标题匹配用
`CONTAINS(LCASE(COALESCE(STR(?x), "")), LCASE("<query>"))`——OPTIONAL 的
`?filename` / `?title` 未绑定时 COALESCE 到空串，FILTER 不误杀、不报错。
query 非 str / 空白、roots 空 / 含非绝对路径 / 含 NUL → 返回 `None`。
- `roots` 必须由调用方显式给出，**无默认宽根**（fail-closed）；无索引 / 无
runner 时 hits 为空且 `status` 明说（`unavailable`），不捏造结果。
- 结果二次过滤（不信任 runner 返回）：只收 `file://` 且 host 为空 /
localhost、无 userinfo 的 URI，解码后路径含 NUL 丢弃；URL 解码后的路径先做
字符串 normpath 规范化（折叠 `.` / `..` / 重复斜杠），规范化后落所有 root
外即丢弃——覆盖 `..` 路径遍历及其 `%2e%2e` / `%2f` 等编码形式，不存在的路径
也按规范化字符串判断、不因不存在而放行遍历；再判是否必须在某个 root 内
（root 本身或 `root/` 前缀，防 `/root2` 被 `/root` 误判）；路径任一段为
`.ssh`/`.gnupg`/`.aws`、basename 以 `.env` 开头、或为 `id_rsa`/`id_ed25519`
丢弃；符号链接判断对**原始路径（normpath 之前）与规范化路径分别
resolve**，任一解析结果落所有 root 外即丢弃（中间目录链接指到 root 外
即逃逸，悬空链接同样按解析后位置判断；root 本身同口径 resolve，root 经
符号链接时不误杀 root 内真实文件）——normpath 的词汇折叠会把
`root/dirlink/../x` 变成 `root/x`、链接组件消失，只查规范化路径会漏掉
「符号链接 + `..`」组合逃逸，故必须双查；原始路径的 within-roots /
敏感段口径不因此放宽（纯遍历、敏感段仍按规范化路径丢弃）；去重保序（key
为规范化路径）、按 limit 截断；title 非 str 归 `""`。
- status 语义：`ok`（含「合法但过滤后 0 命中」）；`unavailable`（runner 为
None 或抛非 TimeoutError 异常）；`timeout`（runner 抛 TimeoutError，调用或
迭代中抛出均算）；`invalid_query`（`build_sparql` 返回 None，此时不调用
runner）。`timeout` 非正 / 非数 / bool 回退 5.0、上限 30.0。
- **coverage=tracker_index_only 的含义**：结果只覆盖 Tracker 已索引的文件；
未索引 / 索引未覆盖可能 0 命中，不能据此推断「文件不存在」，上层必须按此
语义提示，**不得声称搜了全部文件**。
- 回退口径：**停用本适配即无文件检索**（不调 `TrackerSearcher` / 不注入
runner），Core / CLI / Bridge 均不受影响；真实 tracker3 调用接线（runner
实现）**未在本片验证**，本片只以注入 stub runner 验证 SPARQL 模板与过滤
契约。
- 测试：`tests/test_desktop_tracker_search.py`（纯 stdlib + pytest，无 gi、
无 D-Bus / 网络、不连真 Tracker；67 passed）。含：v3 本体断言（v3 前缀 /
`nfo:FileDataObject` / `nfo:fileName`、无 semantika 旧前缀）、`..` 遍历
（含编码形式）丢弃、NUL 路径丢弃、中间目录符号链接逃逸丢弃、符号链接 +
`..` 组合逃逸丢弃（原始/规范化路径双 resolve 回归，tmp 建真链接并实证
realpath 落 root 外且可读）、符号链接 root 不误杀。
