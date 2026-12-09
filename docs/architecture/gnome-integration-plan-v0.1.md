# Trimum × GNOME 深度集成实施计划 v0.1

日期：2026-12-09
状态：实施计划。G0 真机调查已完成（只读实测）；待维护者批准后开工。
基线：`server@64e068fbc705a7c341c36ee26fe567f3b980c05d`；统一复用计划 `docs/architecture/unified-reuse-plan.md`；提案 `docs/architecture/gnome-integration-proposal-v0.1.md`。
原则：**Personal Workstation First / GNOME First**（2026-12-09 调整，取代“通用性优先”）。

## 1. 原则变更与轨道定位

- **Personal Workstation First**：以维护者自己的真实电脑（天逸）与日常工作流为首要验收环境，不再追求没有实际需求的通用性和跨平台兼容。
- **GNOME First**：直接复用 GIO、GObject、GJS、GTK 4、Libadwaita、D-Bus、Tracker、Portal 等平台能力；不追求跨桌面 UI 抽象。
- **轨道关系**：GNOME 集成为独立开发轨道（G0–G7），与 U0–U10 统一复用计划协调推进，**不阻塞 R1/R2 与 U0–U10**。G1 真实执行等待 U1/U2 边界验收；Provider 相关场景受 U5 约束；资源智能联动受 U7–U10 约束。
- **不重复建设**：不另建 Agent Runtime，不修改 GNOME Shell/Mutter 源码，不引入 Electron。Bridge 只拥有桌面交互职责，不取得 Runtime 主控权。

## 2. G0 真机环境调查结果（2026-12-09，只读实测）

调查方式：SSH 只读命令，未修改系统配置、未修改业务代码。以下为实测结果，不是文档推断。

| 组件 | 实测结果 | 对计划的影响 |
|---|---|---|
| 操作系统 | Ubuntu 24.04.5 LTS | GNOME 46 世代，Tracker 3 而非 LocalSearch |
| Linux 内核 | 7.0.0-31-generic | 与统一复用计划基线一致；Landlock ABI 8；sched_ext disabled；活动 LSM 无 bpf；vmlinux BTF 无 `memcg_bpf_ops`（见 unified-reuse-plan.md §1） |
| GNOME Shell | 46.0，Wayland 会话（`XDG_SESSION_TYPE=wayland`，`XDG_CURRENT_DESKTOP=ubuntu:GNOME`） | Wayland 安全约束全程有效；不绕过 |
| Nautilus | 46.4 | G4 目标版本 |
| 文件索引 | Tracker 3.7.1（`org.freedesktop.Tracker3.Miner.Files` 运行中）；**`org.freedesktop.LocalSearch3` 不可用**（ServiceUnknown） | G4 改走 Tracker3 SPARQL，见 §3.2 |
| Portal | `org.freedesktop.portal.Desktop` 在位；FileChooser、OpenURI、Notification、Screenshot、ScreenCast、RemoteDesktop、Inhibit、Background 等接口齐全；**GlobalShortcuts 不可用**（接口列表中无此项） | P0 快捷键改走 Shell 扩展，见 §3.1 |
| D-Bus 会话服务 | `org.gnome.Shell`、`org.freedesktop.Notifications`、`org.freedesktop.secrets`、`org.freedesktop.impl.portal.desktop.gnome/gtk` 均在位 | 通知、凭据、GNOME 后端可用 |
| Python / GI | PyGObject 3.48.2；Gtk 4 可用；Libadwaita 可用 | GTK4/Libadwaita 客户端可用系统 Python，不用 pip 编译 |
| nautilus-python | **未安装**（无 `/usr/lib/nautilus/extensions-4/`，dpkg 无此包） | G4 前置：维护者 sudo 安装 `python3-nautilus`，见 §3.3 |
| Shell 扩展 | 17 个已启用，含 3 个自写 GJS 扩展（`circlegauges`、`puretextclock`、`vinylwidget`） | 写 GJS 扩展是已有能力，G2 有现成经验 |
| 硬件 | 8 vCPU；15 Gi 内存（调查时已用 6.2 Gi、可用 9.0 Gi） | 桌面集成性能基线以本机为准 |
| 仓库状态 | 分支 `server`，HEAD `64e068f`，工作树干净；`docs/architecture/unified-reuse-plan.md` 已在位（76 行） | 提案尚未落入仓库，见 §8 |
| 回归基线 | 2534 通过 / 4 跳过（server@b8b6e09）；CLI 命令面顶层 25 / 总数 87；trmd 约 50.1 MiB、helper 约 35.5 MiB | G0 性能基线沿用，不编造新数字 |

## 3. 调查强制的修正与替代方案

以下四项是 G0 实测后必须改的，不是可选项。每一项都给了替代方案与依据。

### 3.1 全局快捷键：不用 GlobalShortcuts Portal，改走 Shell 扩展

- **现状**：`org.freedesktop.portal.GlobalShortcuts` 在本机不可用。Ubuntu 24.04 的 `xdg-desktop-portal-gnome` 未提供该接口（接口列表已逐项核对，只有 FileChooser 等，无 GlobalShortcuts）。
- **替代**：Shell 扩展内用 `Meta.keybindings`（GJS `Main.wm.addKeybinding`）注册可配置快捷键，GSettings 存用户偏好。这是提案 §5.1 已写的路径，也是用户已有 3 个自写 GJS 扩展的现成能力。
- **依据**：G0 Portal 接口实测；提案 §8 亦写明 Portal 接口“实际后端支持时”才用——本机后端不支持，故改道。
- **后续**：Portal GlobalShortcuts 待系统升级后再评估，不阻塞 P0。

### 3.2 文件检索：不用 LocalSearch3，改走 Tracker 3.7.1 SPARQL

- **现状**：`org.freedesktop.LocalSearch3` 在会话总线上不存在（ServiceUnknown）。本机运行的是 Tracker 3.7.1（`org.freedesktop.Tracker3.Miner.Files`，`tracker3 --version` = 3.7.1）。
- **替代**：G4 的只读查询走 Tracker3 SPARQL 端点（`tracker3 sparql` 或 D-Bus `org.freedesktop.Tracker3.Miner.Files`），查询模板只读、参数化、限定根目录、限制结果数与超时；对返回 URI 再执行 Core 授权。
- **依据**：LocalSearch 是 Tracker 3.8+/GNOME 47+ 的改名，本机 GNOME 46 + Tracker 3.7.1 尚未改名。待系统升级后再评估 LocalSearch3 端点。
- **注意**：未索引、索引未覆盖或未更新的结果必须明确标记，不能声称搜索了全部文件。

### 3.3 Nautilus 菜单：先装 python3-nautilus

- **现状**：nautilus-python 未安装（扩展目录不存在，dpkg 无此包）。
- **方案**：G4 前置条件为维护者 sudo 安装 `python3-nautilus`（apt）。不修改 Nautilus 本身；菜单回调只提交 URI 和动作意图，不在 Nautilus 内执行模型或阻塞 IO。
- **依据**：G0 dpkg 与目录实测。

### 3.4 Newelle 复用评估：仅作设计参考，不可引入代码

Newelle（`github.com/qwersyk/Newelle`，Python + GTK4/Libadwaita，Flathub `io.github.qwersyk.Newelle`，最新 1.6.1，2026-11 仍活跃）评估结论：

| 维度 | 结论 | 依据 |
|---|---|---|
| 设计参考（C 档） | 可对照：GTK4/Libadwaita 界面结构、Mini Window + 快捷键流程、Provider 抽象、本地模型接入（Ollama/Llama.cpp）、扩展/MCP/技能机制 | Newelle README 与 Flathub 介绍；提案 §13 已列为考察对象 |
| 代码复用（A 档） | **否决**。Newelle 是 **GPL-3.0**，trimum 是 **GPL-2.0-only**，GPLv3 代码不能并入 GPLv2-only 项目 | Newelle 公开标注 GPL-3.0；trimum 许可证裁决见 `docs/architecture/code-reuse.md`（GPL-2.0-only） |
| 服务接入（B 档） | **否决**。Newelle 是聊天客户端，不是运行时；其命令执行“无 documented audit trail”，与 trimum 审计优先冲突；Flatpak 沙箱下跑命令需额外权限 | 第三方评测（hysenlabs）指出无审计记录；Newelle 为 Flatpak 分发 |
| 结论 | **仅作设计参考（C）**，不引入代码，不引入服务。GTK 界面模式可对照，Bridge/审批/审计仍走 trimum 自有链 | 提案 §13 原文亦写明“未审计这些项目的代码、许可证或维护状态，不能据此判定可直接 vendor”——本轮已补审计结论 |

GNOME AI Search Provider：提案提到，待 G3 时核查，本轮未审计。

## 4. Desktop Bridge 最小接口与安全边界

### 4.1 部署形态

- Bridge 是桌面用户会话内的 Python + PyGObject/GIO 进程，D-Bus 激活或按需 user service（G1 实测后决定）。
- D-Bus 名：`io.github.guzhujushi.Trimum`（已确认，2026-12-09）。
- Bridge 激活方式：按需 D-Bus 激活 + 空闲超时退出（见 §4.4）；通知由 Core（trmd）直接经 `org.freedesktop.Notifications` 发送，不经过 Bridge。G1 须验证 trmd 能否访问会话总线；若不能，Bridge 改为常驻 user service（仅在有活跃运行或待审批时保持运行，空闲且无待办时退出）。
- Core 仍是最终授权者；Bridge 只做桌面交互，不取得 Runtime 主控权；不将 GLib 事件循环强行植入 Core 的 asyncio 循环。

### 4.2 逻辑接口（拟议，G1 冻结）

| 逻辑接口 | 调用方 | 语义 |
|---|---|---|
| `GetCapabilities` / `GetStatus` | UI | 返回版本、可用能力、连接状态及脱敏状态 |
| `SubmitTask` | 用户入口 | 结构化任务、明确用户上下文引用；返回 request_id/run_id |
| `CancelRun` | UI | 指定运行实例，交 Core 校验归属、执行取消 |
| `GetRunSnapshot` | UI | 断线重连后查询权威状态 |
| `OpenApproval` | UI | 打开指定审批；不代表同意 |
| `ResolveApproval` | 可信审批通道 | 仅处理待决请求的显式授权；Core 验证挑战及绑定信息 |
| `InvokeDesktopAction` | Core 受控通道 | 仅执行已登记且授权的有限动作 |
| `StatusChanged` / `RunChanged` / `ApprovalPending` | Bridge 事件投影 | 传递有限、脱敏信息；支持序号/重连，不等同可信日志 |

上述是逻辑接口，不是现有 D-Bus API。G0/G1 决定签名、错误码、超时及实际 IPC 映射，复用已有模型而非重新发明任务 schema。

### 4.3 安全不变量（必须守住的）

- Session bus 上同 UID 程序通常能调用公开服务。D-Bus 名称、UID、PID、通知点击或应用 ID 均不能单独证明“真人授权”。必须威胁建模，并验证受沙箱约束的 Agent 无法直接访问审批通道、宿主 user bus、可信 UI 的秘密/套接字或借第三方服务代为执行。
- 对 Agent 默认不暴露任意 D-Bus、Secret Service、桌面录屏或输入注入能力。单纯移除 `DBUS_SESSION_BUS_ADDRESS` 不足以证明隔离；检查可发现的 socket、继承 FD、文件访问及其他 IPC。优先使用受控代理、可验证的隔离机制和最小白名单。
- 若同 UID 非沙箱进程被纳入攻击者模型，则普通桌面窗口和会话内凭据不足以充当不可伪造的安全审批。不能证明可信授权时，高风险桌面操作保持禁用，沿用已验证的独立人工审批通道。
- Core 仍是最终授权者；桌面动作的参数、目标、能力范围、过期时间及一次性审批必须与原请求绑定。禁止将用户同意 A 操作用于 B 操作；拒绝重放、过期或篡改请求。
- Portal 用户授权、Trimum 任务审批、Polkit 系统授权、Linux 内核强制约束是不同层，不能互相替代。不得让 Bridge 执行任意 shell、任意 D-Bus 方法、任意 root 操作或把 Core 的能力转授给不可信应用。
- 文件 URI、符号链接、远程挂载、工作区切换需要验证实际目标；高风险写入和不可逆操作要处理检查与使用间的竞态。GIO 启动的桌面应用可能不属于 Agent cgroup，不可声称已覆盖其全部后代资源。
- 桌面上下文按需采集并最小化；通知不显示密钥、完整提示词、敏感文件内容。用户锁屏、注销、切换会话时撤销或暂停桌面专属能力；无法验证会话状态则拒绝敏感操作。
- 高风险必要审计写入失败时不执行；普通状态展示或遥测失败只降低可见性，不降低安全边界。
- **G0/G1 后必须由维护者审核安全契约**；新权限、生产内核改动、远程配对、付费模型实验、正式协议或架构变更另行批准。

### 4.4 Bridge 激活方式（已确认，2026-12-09）

**建议：按需 D-Bus 激活 + 空闲超时退出；通知由 Core 直接发送。**

- **Bridge 按需激活**：通过 D-Bus `.service` 文件激活；无交互时空闲超时（如 60 秒）后退出。Shell 扩展与控制中心通过 D-Bus 调用透明激活 Bridge；首次激活延迟（Python + PyGObject 启动，约数百毫秒）由用户输入动作掩盖——输入面板在 Shell 扩展内立即出现，Bridge 在后台激活。
- **通知由 Core 直发**：trmd 本就是常驻 daemon，且是审批事件的源头；待审批/任务完成通知由 trmd 直接经 `org.freedesktop.Notifications` 发送，不经过 Bridge。点击通知打开详情时再激活 Bridge（拉取权威状态）。这样 Bridge 退出后通知仍然可靠，不需要为“等通知”常驻一个进程。
- **为什么不用常驻 Bridge**：常驻约 30–50 MiB（Python + PyGObject），本机 15 Gi 内存下不算大，但“GUI 关闭后不保留无用进程”是提案已定原则；通知有 Core 兜底后，常驻 Bridge 没有不可替代的职责。D-Bus 激活是标准 GNOME 模式。
- **待 G1 验证**：trmd 能否访问会话总线（`DBUS_SESSION_BUS_ADDRESS`）。若不能，Bridge 改为常驻 user service，但只在有活跃运行或待审批时保持运行，空闲且无待办时退出（仍满足“无用进程不保留”）。
- **Quick Settings 状态**：扩展打开面板时查询 Bridge（按需激活，首次略有延迟，可接受）；或显示上次已知状态后刷新。G2 定细节。

### 4.5 威胁模型（采用 XDG Desktop Portal 安全模型，2026-12-09）

**结论：不用自创威胁模型。采用 XDG Desktop Portal 安全模型为主模型，辅以 Polkit 授权模式与 Wayland 隔离机制。**

#### 采用的模型

| 模型 | 来源 | 在 trimum 中的对应 |
|---|---|---|
| XDG Desktop Portal 安全模型（主模型） | https://flatpak.github.io/xdg-desktop-portal/docs/security-model.html | 桌面会话（portal、后端、合成器、Core、Bridge）可信；沙箱内 Agent 不可信；portal 前端是信任边界，负责校验输入、执行权限、隔离应用 |
| Polkit 授权模式 | polkit(8) 手册 | Core（机制）将 Agent（主体）视为不可信；授权决策交给可信方（Core 策略引擎 + 可信审批 UI）；认证代理由用户图形会话（GNOME Shell）提供 |
| Wayland 隔离 | Wayland 架构 | 合成器是唯一可信中介；应用只能收到发往自己窗口的输入、只能访问自己的帧缓冲；跨应用窥探、注入、截屏须经 Portal 且须用户确认 |
| 授权 vs 认证区分 | 《Security Architecture of Authorisation and Authentication UIs on the Linux Desktop》 | trimum 审批是授权（authorization），不是认证（authentication）；伪造授权 UI 的代价为低-中，因为能力由权威方（Core）强制执行，不是由对话框授予 |

#### 信任边界与攻击者模型

- **可信**：用户桌面会话（xdg-desktop-portal、后端、合成器 Mutter、Core、Bridge、GNOME Shell）。
- **不可信**：沙箱内的 Agent（bwrap + Landlock + seccomp + cgroup 约束下）。恶意 Agent 可发送任意 D-Bus 消息、提供恶意 FD、利用时序/并发、通过错误消息探测信息（Portal 模型原文）。
- **Level 1（在范围内）**：沙箱内 Agent 试图逃逸、直接调用审批 IPC、伪造审批、冒用 request ID。防御：沙箱隔离（Agent 到不了会话总线/Bridge socket）+ 可信组件渲染审批 UI + Core 验证审批挑战绑定。
- **Level 2（明确不在范围内）**：同 UID 非沙箱进程（如被攻破的用户应用）。标准模型（Portal/Polkit/Wayland）均不防御同 UID 进程——同 UID 进程可调会话总线、可读用户文件。若将 Level 2 纳入攻击者模型，普通桌面窗口和会话内凭据不足以充当不可伪造的安全审批；此时高风险桌面动作保持禁用，沿用已验证的独立人工审批通道（CLI/HTTP admin token）。这是提案 §4.2 已有的结论，本模型不改变它。

#### 由模型导出的设计规则

1. 审批对话框必须由可信组件在沙箱外渲染（GNOME Shell 扩展的模态对话框，或 Bridge 的 GTK 应用窗口——Wayland 隔离保证沙箱内 Agent 看不到也注入不了）；不由 Agent 或其 UI 渲染。
2. 审批操作必须是交互式、可取消的（Portal 模式）；用户在对话框意外出现时可以关闭而不产生副作用。
3. 来自 Agent 侧的所有输入均视为不可信，必须校验；不用 Agent 提供的路径（传打开的 FD 或文档 ID）；不用 Agent 提供的 PID（可伪造）。
4. Core 不只信 UI 的“用户点了批准”：审批必须绑定原请求（challenge + 授权范围 + 过期时间），Core 验证绑定后才执行；拒绝重放、过期、篡改。
5. Fail-safe：错误拒绝访问，不授予；错误消息不泄露内部路径、系统信息、后端细节。
6. 授权与认证分开：trimum 审批是授权决策（允许某进程行使某能力），不涉及密码/凭据；不要把审批对话框当作身份认证。
7. G1 验证：沙箱不向 Agent 暴露 Wayland socket 与会话总线；否则 Wayland 隔离不成立，上述防御失效。

#### 来源

- XDG Desktop Portal 安全模型：https://flatpak.github.io/xdg-desktop-portal/docs/security-model.html
- Polkit 手册：https://man.archlinux.org/man/polkit.8.en.txt
- 授权与认证 UI 安全架构：https://ibrahimsql.tr/en/posts/linux-auth-ui-en
- Wayland 合成器安全架构：https://ibrahimsql.tr/en/posts/wayland-compositor-en
- Flatpak 安全模型（Portal 安全原理）：https://blogs.gnome.org/alexl/2017/01/24/the-flatpak-security-model-part-3-the-long-game/

## 5. 文件与符号级复用矩阵

### 5.1 复用现有模块（不改语义）

| 现有模块 | GNOME 轨道中的角色 | 复用方式 |
|---|---|---|
| `src/trimum_core/ipc_handler.py`、`trimum_client.py` | Bridge↔Core 的 IPC 与客户端 | 优先复用现有 IPC；新增桌面 RPC 方法，接口以当前代码为准 |
| `tool_gateway.py`（`ToolGateway.execute`） | 唯一授权入口；桌面动作经 Gateway | 复用；不新增绕过 Gateway 的执行通道 |
| `policy_engine.py` | 安全策略 allow/confirm/deny | 复用，安全授权真源 |
| `approvals.py` | 审批真源；原生审批 UI 调用它 | 复用 |
| `audit_store.py` | 可信审计；通知不是审计 | 复用 |
| `agent_launcher.py`（`launch_agent`/`run_agent`/`terminate_process`） | Agent 进程受控执行 | 复用 |
| `sandbox_exec.py`（`plan_for`/`apply_current`/`spawn_exec`）、`seccomp_exec.py` | 沙箱施加 | 复用；外部调用必须纳入约束 |
| `resource_controller.py`（`CgroupV2Controller.prepare_cgroup`/`apply_cgroup`） | 资源治理 | 复用；AgentCgroup 接入仍按 U4 |
| `workflow_runtime.py`、`workflow_engine.py` | 任务与 Workflow 生命周期 | 复用；一个 Workflow 只有一个权威调度者 |
| `event_bus.py`、`event_index.py` | 事件订阅与状态投影 | 复用；**注意**：现有回放只有内存 100 条，未持久化（R1-06 待做），Bridge 不能假定断线后状态可回放 |
| `system_monitor.py`、`bpf_audit.py` | 观测输入 | 复用；遥测不直接解释为权限裁决 |
| `mcp_bridge.py`、`mcp_registry.py` | 可选应用工具接入 | 仅在需要时复用；不为简单 GIO 调用额外启动 MCP 服务 |
| `codex_launcher.py`（`resolve_codex_argv`） | Codex 受控启动 | 复用；P0 场景 A 的执行方 |

### 5.2 新增组件（desktop/，独立安装）

| 新增 | 技术 | 说明 |
|---|---|---|
| `desktop/bridge/` | Python + PyGObject/GIO + 现有 IPC | Desktop Bridge 本体 |
| `desktop/gnome-shell/` | GJS 扩展 | 快捷键、Quick Settings、Search Provider |
| `desktop/app/` | GTK 4 + Libadwaita + PyGObject | 控制中心（任务列表、详情、审批、设置） |
| `desktop/nautilus/` | nautilus-python（可选） | 文件管理器右键菜单；需先装 `python3-nautilus` |
| `desktop/data/` | .desktop、D-Bus service、GSettings schema | 桌面集成元数据 |
| `tests/test_desktop_bridge.py` | 契约测试 | Bridge 接口、D-Bus 方法、事件投影 |
| `tests/test_desktop_security.py` | 安全负测 | 见 §9 |

目录仅示意：先看现有打包和测试布局再决定，不拆成多个独立仓库、不新增重复的 SDK。Desktop 包须能独立安装/卸载、禁用扩展后 Core 仍正常工作；不修改既有 CLI 命令面（顶层 25 / 总数 87）。

## 6. 工单 G0–G7

G 编号独立于 U/R 工单。G0/G1 可以与核心复用规划并行；真实执行必须等待相应 U1/U2/U4 的边界验收，Provider 相关场景受 U5 约束，资源智能联动受 U7–U10 约束。每项先完成小范围真实闭环再扩展；按模块保留回退。

### G0 环境与安全基线（P0）——调查部分已完成

- **目标**：只读采集 GNOME/Wayland、Core 位置、user bus、GI、Portal、Tracker、Nautilus 版本；固定主机 profile、性能基线与威胁模型。
- **状态**：调查部分已于 2026-12-09 完成，结果见 §2。剩余：固定主机 profile 文档、性能基线冻结、威胁模型文档。
- **验收**：能力清单 + 缺失项 + 需决策项已写入本计划；不默认改系统。
- **回退**：不适用（只读调查）。

### G1 Bridge 最小闭环（P0）

- **依赖**：G0；真实执行依赖 U1/U2 边界验收。
- **交付**：版本化 D-Bus/IPC，状态查询、任务提交、取消、重连；已有 Core 真用例。
- **步骤**：① 确认 D-Bus 名与签名、错误码、超时；② Bridge 进程形态实测（D-Bus 激活 vs 按需 user service）；③ 接入现有 IPC（`ipc_handler.py`），复用 request_id/run_id/workflow_id 回执机制；④ 状态投影（有限、脱敏、带序号/重连）；⑤ 安全负测（见 §9）。
- **验收**：伪造请求、断线、重复 ID、未授权用户、沙箱 Agent 无法调用受保护接口；CLI 原有链路不受影响；Bridge 停用后 Core 与 CLI 恢复原状。
- **回退**：停用 Bridge/D-Bus 激活，Core 与 CLI 恢复原状；不清理核心审计与任务历史。

### G2 Shell 与原生审批（P0）

- **依赖**：G1。
- **交付**：可配置快捷键（Shell 扩展，`Meta.keybindings`）、状态与任务入口、GTK 任务详情、原生通知、可信审批。
- **步骤**：① GJS 扩展骨架（复用用户已有自写扩展模式）；② 快捷键注册与注销（disable 时清理）；③ Quick Settings（运行数、待审批数、连接状态、打开管理中心、取消指定任务）；④ GTK 控制中心（任务列表、详情、审批页、设置）；⑤ 通知只提示及打开详情，不在通知按钮上直接批准高风险操作。
- **验收**：Shell disable/enable 无泄漏；拒绝/过期/重放无副作用；未完成可信审批时高风险功能保持禁用。
- **回退**：禁用扩展，移除应用，Core 不受影响。

### G3 Desktop Context / Activities（P1）

- **依赖**：G1。
- **交付**：最小前台上下文、预览确认、SearchProvider2。
- **步骤**：① 上下文字段（source、captured_at、expires_at、scope、trust_level、consent、活动应用 ID、工作空间、文件 URI、项目根）；② 用户预览与清除；③ SearchProvider2 注册（检索 Skill、Workflow、会话、任务、结果）。
- **验收**：空闲搜索不触发 LLM；缺失字段明确 unknown；锁屏/注销限制采集；不默认收集窗口标题、文件正文、剪贴板。
- **回退**：关闭 SearchProvider，上下文采集停用。

### G4 文件与知识工具（P1）

- **依赖**：G1/G3。**前置：维护者 sudo 安装 `python3-nautilus`。**
- **交付**：Nautilus 菜单（“使用 Trimum”：解释选定文件、审查代码、创建任务、预填整理工作流）、Tracker 3.7.1 只读适配（SPARQL 模板）、GIO 打开文件。
- **步骤**：① 安装 python3-nautilus；② MenuProvider（回调只提交 URI 和动作意图）；③ Tracker3 SPARQL 只读模板（参数化、限定根目录、限制结果数与超时）；④ 返回 URI 再执行 Core 授权。
- **验收**：限制根目录/URI/权限；未索引、远程挂载、符号链接、敏感路径测试通过；无索引时不捏造。
- **回退**：卸载 nautilus-python 扩展，移除菜单。

### G5 Action Registry（P1）

- **依赖**：G1/G2；安全边界已验收。
- **交付**：3–5 项有限桌面动作（`desktop.open_uri`、`desktop.open_application`、`desktop.reveal_file`、`desktop.search_files`），类型化参数、权限、审计、结果语义。
- **步骤**：① 白名单映射（复用 Tool Gateway / ToolRegistry schema 与审批）；② 每项定义 schema、目标应用/服务、读写范围、风险、超时、返回类型、所需权限；③ 结果语义（应用启动成功 ≠ 任务成功，标 submitted/unknown）。
- **验收**：未知动作拒绝；无任意 D-Bus 转发；不得由 LLM 动态将 D-Bus 自省结果注册成可执行工具。
- **回退**：清空 Registry，动作全部拒绝。

### G6 Portal/AT-SPI/视觉操作（P2）

- **依赖**：G5。
- **交付**：逐项能力探测、授权、撤销、限时及紧急停止。
- **步骤**：按 L0 应用结构化 API → L1 GIO/Portal → L2 AT-SPI → L3 ScreenCast/RemoteDesktop 逐级验证；每级独立授权，不因上一级失败自动扩大权限。
- **验收**：不支持则保持禁用，不绕过 Wayland；视觉操作须用户显式开启、限时、可见、可停；拒绝/关闭/注销/连接丢失后释放 Portal 会话及 FD。
- **回退**：禁用相关 Portal 会话，能力保持关闭。

### G7 系统智能联动（P2）

- **依赖**：G3 + 对应 U7–U10。
- **交付**：同一真实工作负载的观测关联、规则分类、策略建议、经批准的受控资源调整。
- **步骤**：① GNOME 前台活动作为分类证据之一，与 cgroup、PSI、eBPF、SystemMonitor 数据结合；② 规则分类与策略建议；③ 经批准后在已验证的 Agent cgroup 中调资源。
- **验收**：性能无收益或退化则撤回；不降低前台桌面响应性；不改变整个桌面调度器或电源配置；CPU/内存/IO 改善须有同机对照实验。
- **回退**：撤回策略建议，恢复原有资源配置。

## 7. 与 U0–U10 的协调

| 关系 | 说明 |
|---|---|
| 独立轨道 | GNOME 轨道不阻塞 R1/R2 与 U0–U10；反之亦然 |
| G0/G1 并行 | 可与 U0/U3 并行调查；U2 统一执行边界确认后，G1 接入真实执行 |
| 执行依赖 | G1 真实执行等 U1/U2；Provider 场景等 U5；资源智能等 U7–U10 |
| 共享原则 | 一个 Workflow 只有一个权威调度者；Trimum 拥有授权、执行身份、资源、审计；Bridge 只拥有桌面交互状态 |
| 安全红线 | 统一复用计划的安全不变量（§9）与 TODO §9 红线同时适用；安全执行失败不得以 fallback 改成无限制执行 |

## 8. 端到端闭环（P0 垂直切片，优先实现）

全局快捷键 → 输入任务 → 确认当前上下文 → 现有 Runtime 执行 → 原生审批 → 进度/结果通知。

| 场景 | 用户操作与完成标准 |
|---|---|
| A 编程 | 快捷键提交测试/代码审查工单 → 确认实际工作区 → 既有 Codex/已验收 Provider 受控执行 → GNOME 通知 → 查看结果 |
| B 文件知识 | Nautilus 选择课程资料/项目文档 → 授权读取 → 本地索引/结构化检索 → 结果与来源清晰；无索引时不捏造 |
| C 任务与审批 | 后台任务产生待审批事件 → 打开原生详情 → 拒绝/批准指定请求 → Core 产生可核对审计 |
| D 资源治理 | 前台工作与后台 Agent 同时运行 → 观测实际竞争 → 提供建议 → 经批准调整 Agent 资源 → 比较前台响应与任务耗时 |
| E 故障恢复 | 扩展禁用、Bridge 崩溃、Core 重启、网络断开、注销 → 不重复执行、不遗留不受控进程，重新连接后显示真实状态 |

验收：从按键到通知全程走真实 Core，不用 Mock 冒充；审批拒绝/批准均产生可核对审计。

## 9. 测试与验收策略

- **契约测试**（`tests/test_desktop_bridge.py`）：Bridge 接口、D-Bus 方法、事件投影、重连与序号。
- **安全负测**（`tests/test_desktop_security.py`）：沙箱 Agent 直接调用 session bus/Bridge/审批 IPC、冒用 request ID、错误文件范围、越权动作、敏感信息泄露、锁屏、Portal 撤销、重复回执、未决高风险请求自动重发。
- **性能基线**：G0 冻结（trmd 约 50.1 MiB、helper 约 35.5 MiB；空闲/单任务/双任务/注销退出场景；PSS/RSS、cgroup memory.current/peak、CPU、Shell 主线程响应）。记录同机无 Trimum/仅 Core/启用桌面集成三种场景；UI 状态事件合并与限频，重型工作不在 Shell/Nautilus 回调内执行。
- **Mock 不算生产验收**；测试夹具与真实 Provider/真机结果分开记录。
- **测试在沙箱外跑**；`--basetemp` 用 `/tmp/...`（TODO §8 已有红线）。

## 10. 决策记录（2026-12-09）

已确认：
1. D-Bus 名 `io.github.guzhujushi.Trimum`——已确认。
2. Bridge 激活方式——按需 D-Bus 激活 + 空闲超时退出，通知由 Core 直发（见 §4.4）——已确认。
3. `python3-nautilus`——已批准安装（G4 前置，需维护者 sudo：`sudo apt update && sudo apt install -y python3-nautilus`）。
4. G1 真实执行等 U1/U2 边界验收——已确认。
5. Newelle 仅作设计参考（GPL-3.0 不可 vendor，见 §3.4）——已确认。
6. 默认快捷键——`Super+Alt+Space`（可配置，GSettings；避开 Super+Space 输入法与 Ctrl+Alt+T 终端；G2 核对无冲突）。
7. 个人工作负载——交互式 VS Code 编程、后台 Coding Agent、模型训练、浏览器/课程资料、空闲/电池模式。
8. 主机性能阈值——Bridge 空闲 RSS ≤ 60 MiB；Shell 主线程永不阻塞（异步调用）；快捷键 → 输入面板 ≤ 300ms。
9. 任务上下文分享范围——默认仅活动应用 ID、工作空间；文件内容、剪贴板、窗口标题默认不采集，每次任务由用户在“确认当前上下文”步骤显式确认后才分享。
10. 威胁模型——XDG Desktop Portal 安全模型（主模型）+ Polkit 授权模式 + Wayland 隔离（见 §4.5）——已确认。

仍待裁决：
- 可信原生审批通道按 §4.5 威胁模型实现；G1 安全契约审核时验证 Level 1 防御（沙箱隔离 + 可信 UI + 挑战绑定）是否成立。

## 11. 来源与限制

- 提案：`docs/architecture/gnome-integration-proposal-v0.1.md`（ChatGPT 生成，2026-12-09；状态为研究提案，待维护者裁决）。
- 统一复用计划：`docs/architecture/unified-reuse-plan.md`；统一复用报告：`docs/trimum-unified-reuse-report-v0.2.md`。
- 架构：`docs/ARCH.md`、`docs/ROADMAP.md`、`docs/architecture/{agent-runtime,system-intelligence,code-reuse}.md`。
- 本地 TODO/STATUS：`TODO.md`（2026-12-09，389 行）、`STATUS.md`（5507 行）；TODO §9 红线、§10 模型分工同时适用。
- 真机调查：2026-12-09 只读 SSH，命令与输出见 §2；未修改系统配置、未修改业务代码。
- Newelle：`github.com/qwersyk/Newelle`（GPL-3.0）、Flathub `io.github.qwersyk.Newelle`；许可证结论基于公开标注，未做逐文件审计。
- **限制**：未运行测试、未验证 Bridge 接口签名（G1 定）、未核查 GNOME AI Search Provider、未验证 Portal GlobalShortcuts 之外的后端差异；本计划不替代 Codex Plan Mode 的源码级规划输出。

## 12. 开工顺序（2026-12-09）

原则：先确立基线，再收敛 R1/R2（U1/U2），G1 设计可并行、真实接线等 U1/U2 验收；一次只做一件事。

| 步骤 | 内容 | 依赖 | 谁 | 验收 |
|---|---|---|---|---|
| 0 | 复跑全量，确立基线 | 无 | qwen 跑，ds 验 | 全量通过，对上 2534/4 基线；工作树现已干净（server@7de52f5），复跑是确认基线 |
| 1 | R1-10a RuntimeKernel 契约冻结（+ R1-15 失败分类） | 步骤 0 | qwen，ds 验 | 字段覆盖 trm ask/exec、HTTP、AgentManager、delegation、WorkflowRuntime 的现有差异；不绕过 Gateway |
| 2 | G1 D-Bus 契约冻结 + Bridge 骨架（Mock Core，不接 live Runtime） | 步骤 0；可与步骤 1 并行 | qwen，ds 验 | D-Bus 接口文档冻结；Bridge 能激活、能返回状态、能拒绝非法调用；不碰 live Runtime；到 RuntimeRequest 的映射待步骤 6 对齐 |
| 3 | R1-10b AgentManager/delegation 接入统一入口 | 步骤 1 | qwen，ds 验 | 两条路径对同一请求给出等价的 policy/sandbox/resource 决策；旧调用方兼容 |
| 4 | R1-10c CLI/HTTP/Workflow 接入 + R1-11 统一 Resource Manager + R1-16 真实安全验收测试集 | 步骤 3 | qwen，ds 验 | 同一请求经 CLI/HTTP 等价决策；HTTP 关时 CLI 全链路可用；hard 失败拒绝启动并返回 FAILED；R1-12 HTTP 收敛与 R2-10/11 指标可并行 |
| 5 | U1/U2 边界验收（G1 的放行点） | 步骤 1–4 | ds 验，本人裁决 | U1/U2 边界验收通过 |
| 6 | G1 真实接线（Bridge ↔ live Runtime） | 步骤 5 | qwen，ds 验 | 一个真实 Codex 工单从提交到结果全程走 Bridge；负测（伪造请求、断线、重复 ID、未授权用户、沙箱 Agent 调审批）全过；CLI 原链路不受影响 |
| 7 | G2 Shell 与原生审批 | 步骤 6 | qwen，ds 验 | Shell disable/enable 无泄漏；拒绝/过期/重放无副作用；未完成可信审批时高风险功能保持禁用 |
| 8 | P0 垂直切片端到端验收（场景 A 编程） | 步骤 7 | qwen，ds 验；本人确认 | 快捷键 → 提交 → 确认工作区 → Codex 执行 → 通知 → 查看结果，全程真实 Core；审批拒绝/批准均产生可核对审计 |
| 9 | G3 → G4 → G5（P1） | 步骤 6/7 | qwen，ds 验 | 各按 §6；python3-nautilus 已装好，G4 前置已满足 |
| 10 | G6 → G7（P2） | 步骤 9；G7 另需 U7–U10 | qwen，ds 验 | 各按 §6 |

不做的（现在）：R3–R6 继续冻结（只出设计，不写实现）；不改 GNOME/Mutter 源码；不引入 Electron；不另建 Runtime。
