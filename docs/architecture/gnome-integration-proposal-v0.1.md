# Trimum × GNOME 深度集成提案 v0.1

> 日期：2026-12-09  
> 状态：研究提案，待维护者裁决；不是已实现功能，也不是对现行工单的直接修改。  
> 架构基线：`server@64e068fbc705a7c341c36ee26fe567f3b980c05d` 的 `docs/architecture/unified-reuse-plan.md`。  
> 推荐仓库落点：`docs/architecture/gnome-integration-proposal-v0.1.md`。  
> 核心定位：Personal Workstation First / GNOME First。

## 0. 摘要与建议裁决

Trimum 首先为维护者自己的 Linux 工作站服务。GNOME 是人的原生交互平台，Trimum 是 Agent 的受控执行与系统智能平台。本提案以 GNOME 已有桌面服务为基础，将自然语言指令、桌面上下文、应用能力、文件知识、安全审批和资源治理连接成一条统一执行链，而不是构建另一套桌面环境或独立 AI IDE。

建议采用 **GNOME 原生客户端 + 用户会话 Desktop Bridge + 现有 Python Core**。沿用现行统一复用计划的方案 C：Python Runtime 主控、Provider 按需启动、一份 Workflow 只有一个权威调度者。新增组件仅拥有桌面交互职责，不取得 Runtime 主控权，不复制 Orca/T3 Code 的会话系统，也不要求改写 Core。

第一版先完成一条真正能每天使用的闭环：全局快捷键 → 输入任务 → 确认当前上下文 → 现有 Runtime 执行 → 原生审批 → 进度/结果通知。之后再扩展文件检索、应用 Action、系统智能和受控 Computer Use。

## 1. 项目原则与非目标

### 1.1 设计原则

- Personal Workstation First：以实际使用的 GNOME 版本、Linux 内核、硬件、应用和个人工作习惯作为首要验收环境，不为尚不存在的用户增加复杂性。
- GNOME First：直接复用 GIO、GObject、GJS、GTK 4、Libadwaita、D-Bus、LocalSearch、Portal 等平台能力；不追求跨桌面 UI 抽象。
- 确定性接口优先：结构化应用 API > GIO/Portal > AT-SPI > 视觉模型及输入模拟；无可用接口应显式失败或请求用户选择，不自动升级权限。
- 复用优先、最小改动：已有 Python Core、Tool Gateway、Workflow、EventBus、审批、审计及资源治理继续复用；有依据才替换已有模块。
- 安全优先：桌面集成不能成为 Agent 逃逸沙箱、滥用用户会话权限或伪造审批的通道。
- 按需启动：Shell 扩展不运行模型和业务逻辑；GUI 关闭后不保留无用进程。Bridge 优先按需激活，只有确有事件订阅需求时才维持轻量用户服务。

### 1.2 非目标

- 不开发新的桌面环境、合成器、发行版、文件管理器、全文索引器或通用应用自动化框架。
- 不修改 GNOME Shell/Mutter 源码作为第一版前提，不关闭 Wayland 安全约束或扩展版本检查。
- 不将 Electron、Node、向量数据库作为 GNOME 基础功能的必要依赖。
- 不追求 KDE、Hyprland、Windows、macOS 兼容；保留无桌面 Core 只是为了模块解耦和服务器测试。
- 不实现持续监控剪贴板、键盘、屏幕、应用私有内容；不默认向模型上传桌面数据。
- 不把 GNOME 集成设为 R1/R2 或 U0–U10 核心复用工单的阻塞项。

## 2. 现有架构与约束

现行 `unified-reuse-plan.md` 选择方案 C。Trimum 拥有授权、执行身份、资源配额、通用 Workflow 和可信审计；外部 Provider 管理其内部会话和 Worker。其计划已覆盖统一执行契约、整树治理、资源限额、持久回执、观测及高级内核能力。新桌面轨道应消费这些成果，不建立平行执行链。

| 现有文件/模块 | GNOME 集成中的角色 |
|---|---|
| `src/trimum_core/ipc_handler.py`、`trimum_client.py` | 优先复用现有 IPC 与客户端；具体 RPC 接口以当前代码为准 |
| `tool_gateway.py`、`policy_engine.py`、`approvals.py` | 安全策略、授权及审批真源 |
| `agent_launcher.py`、`sandbox_exec.py`、`resource_controller.py` | Agent 进程、沙箱和资源控制 |
| `workflow_runtime.py`、`workflow_engine.py` | 任务与 Workflow 生命周期 |
| `event_bus.py`、`event_index.py` | 事件订阅与状态投影；不能假定现有回放已经持久化 |
| `audit_store.py` | 可信审计；不以桌面通知代替 |
| `system_monitor.py`、`bpf_audit.py` | 观测输入，不将遥测直接解释为权限裁决 |
| `mcp_bridge.py`、`mcp_registry.py` | 可选应用工具接入；不为了简单 GIO 调用额外启动 MCP 服务 |

目前这些路径为前次仓库审查时已存在的模块；本提案没有重新运行源码或确认本地未提交改动。真实 GNOME 版本、用户会话与 Core 的部署位置待 G0 探测。计划中记录的 Linux 7.0.0-31 是已有测试环境基线，不等同于桌面机当前配置。原计划的 hard/soft 区分、helper capability 红线、高风险操作失败拒绝、未决回执不自动重发均保持不变。

## 3. 总体架构

```mermaid
flowchart TB
    H[GNOME Shell: 快捷键 / Quick Settings] --> B[Desktop Bridge: 用户会话]
    A[GTK4 + Libadwaita 客户端] --> B
    N[Nautilus / Search Provider / VS Code Adapter] --> B
    B <-->|现有受认证 IPC| R[Trimum Python Runtime]
    R --> W[Workflow / Provider Adapter]
    R --> G[Tool Gateway / Approval / Audit]
    G -->|已授权的类型化桌面请求| B
    B --> D[GIO / GAction / LocalSearch / Portal]
    G --> E[受控进程启动与资源治理]
    E --> K[Linux Kernel]
    K --> S[System Intelligence]
    S --> R
    R -->|受限状态与事件| B
```

Desktop Bridge 是桌面用户会话内的受限代理，不是 root daemon，不加载内核策略。Shell 扩展仅作为交互入口；独立 GTK 应用承担审批、任务管理和较复杂 UI。若 Core 位于另一台服务器，Desktop Bridge 留在本地 GNOME 会话；默认只开放本地连接，远程模式须单独设计配对、身份及断线行为，不直接暴露 session bus 或 Core 的 UDS。

### 3.1 组件和技术选型

| 组件 | 技术 | 生命周期 |
|---|---|---|
| Core | 现有 Python 3.12+ / asyncio | 保持原方案 |
| Desktop Bridge | Python + PyGObject / GIO | D-Bus 激活或按需 user service；实测后决定 |
| Shell Extension | GJS（不是 Node.js） | 登录会话内轻量加载 |
| 原生应用 | GTK 4 + Libadwaita + PyGObject | 按需激活，退出释放资源 |
| 文件管理器扩展 | nautilus-python | Nautilus 进程内轻量菜单插件 |
| 搜索 | LocalSearch / TinySPARQL | 复用已安装索引；没有则显式不可用 |
| 配置 | 现有 Core 配置 + GSettings UI 偏好 + 主机配置 | 避免多个配置真源 |
| 凭据 | Secret Service/libsecret | 在用户会话按需读取，不向 Shell/模型返回原文 |

不将 GLib 事件循环强行植入 Core 的 asyncio 循环。Bridge 与 UI 通过 GLib/GIO 运行，通过异步 IPC 和有限状态投影连接 Core。先评估发行版自带 GI 绑定与当前 Python 环境的兼容性，不默认用 pip 编译 GTK/GI。

## 4. 桌面桥接契约与信任边界

### 4.1 接口设计（拟议，尚未冻结）

建议使用项目自有 reverse-DNS D-Bus name（例如 `io.github.guzhujushi.Trimum`，待确认）。使用有类型的方法及版本字段，优先复用现有 Core 的 request_id、run_id、workflow_id、agent_id、tool_call_id 和回执机制。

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

### 4.2 必须解决的桌面安全问题

- Session bus 上普通同 UID 程序通常能调用公开服务。D-Bus 名称、UID、PID、通知点击或应用 ID 均不能单独证明「真人授权」。必须威胁建模，并验证受沙箱约束的 Agent 无法直接访问审批通道、宿主 user bus、可信 UI 的秘密/套接字或借第三方服务代为执行。
- 对 Agent 默认不暴露任意 D-Bus、Secret Service、桌面录屏或输入注入能力。单纯移除 `DBUS_SESSION_BUS_ADDRESS` 不足以证明隔离；检查可发现的 socket、继承 FD、文件访问及其他 IPC。优先使用受控代理、可验证的隔离机制和最小白名单，必要时引入已有 D-Bus 过滤工具但先评估。
- 若同 UID 非沙箱进程被纳入攻击者模型，则普通桌面窗口和会话内凭据不足以充当不可伪造的安全审批。不能证明可信授权时，高风险桌面操作保持禁用，沿用已验证的独立人工审批通道，必要时另行设计用户确认机制。
- Core 仍是最终授权者；桌面动作的参数、目标、能力范围、过期时间及一次性审批必须与原请求绑定。禁止将用户同意 A 操作用于 B 操作；拒绝重放、过期或篡改请求。
- Portal 用户授权、Trimum 任务审批、Polkit 系统授权、Linux 内核强制约束是不同层，不能互相替代。不得让 Bridge 执行任意 shell、任意 D-Bus 方法、任意 root 操作或把 Core 的能力转授给不可信应用。
- 文件 URI、符号链接、远程挂载、工作区切换需要验证实际目标；高风险写入和不可逆操作要处理检查与使用间的竞态。GIO 启动的桌面应用可能不属于 Agent cgroup，不可声称已覆盖其全部后代资源。
- 桌面上下文按需采集并最小化；通知不显示密钥、完整提示词、敏感文件内容。用户锁屏、注销、切换会话时撤销或暂停桌面专属能力；无法验证会话状态则拒绝敏感操作。
- 高风险必要审计写入失败时不执行；普通状态展示或遥测失败只降低可见性，不降低安全边界。

## 5. GNOME 原生交互层

### 5.1 全局智能指令（P0）

Shell Extension 提供可配置快捷键（不默认占用 GNOME 已有输入法/系统快捷键），打开轻量输入面板。展示当前上下文摘要、目标 Provider/Workflow、提交按钮与运行状态；提交后将任务交 Bridge，Shell 不等待模型返回。GJS 扩展在 disable 时注销快捷键、断开 signals、取消异步操作并移除 UI。

### 5.2 Quick Settings（P0）

提供当前运行数、待审批数、连接状态、打开管理中心、停止/取消指定任务等明确动作。避免用一个开关含糊表达「关闭安全」「暂停全部」。暂停仅在 Runtime/Provider 支持且语义可验证时开放，否则显示取消；不能绕过 Core。

### 5.3 GTK/Libadwaita 控制中心（P0）

第一版只实现任务列表、详情、审批页面和必要设置。任务详情展示 Provider、Workspace、实际资源状态、事件、结果及审计引用。高风险审批显示实际操作对象、范围、原因、权限期限与批准/拒绝按钮。GNOME 通知只负责提示及打开详情，第一版不在通知按钮上直接批准高风险操作。

使用 `GApplication` / `GNotification` 和 D-Bus 激活；事件订阅优先复用 Core 状态。进程退出后用户仍能由通知打开应用，不能用常驻轮询实现所有 UI。

### 5.4 Activities Search Provider（P1）

优先使用应用注册的 `org.gnome.Shell.SearchProvider2`，检索已注册 Skill、Workflow、Agent 会话、任务和结果。搜索阶段只做本地、确定性、限时查询，不调用模型、不创建任务；激活结果时再打开详情或预填指令，真正执行须有明确用户意图。避免把文件正文和隐私查询直接暴露到 Shell 搜索结果。

## 6. Desktop Context：结构化理解用户工作环境

只建立必要字段，而非连续监视桌面。上下文建议包含 source、captured_at、expires_at、scope、trust_level、consent 和可选的活动应用 ID、工作空间、文件 URI、项目根目录、设备状态、当前任务引用。字段缺失使用 unknown，不靠窗口标题猜测绝对路径；用户确认后再授权模型访问文件。

| 数据源 | 允许获取 | 注意事项 |
|---|---|---|
| Shell/Mutter | 前台应用、工作空间等最小元数据 | Shell 内部 API 版本变化；不默认收集窗口标题 |
| Nautilus | 用户点击菜单时明确选择的文件 URI | 不监视每次选择，不任意递归上传 |
| VS Code | 可选扩展/命令主动传递 workspace、所选文件 | 不将活动窗口等同项目路径；先复用现有 CLI 或明确分享 |
| GIO AppInfo | 应用 ID、文件关联、启动能力 | 应用能力不代表获准执行 |
| UPower / power-profiles-daemon | 可用时读取电源与电源模式 | 首版只读；改变系统策略另行审批 |
| Core | Agent/Workflow 状态、系统观测 | 统一 ID、区分真实值与缺失值 |

项目上下文、文件正文、剪贴板等敏感信息默认不自动收集。用户应能预览、清除上下文；送给模型的最小数据与本地持有数据分离。

## 7. 应用能力生态与文件知识系统

### 7.1 Desktop Action Registry

采用小型白名单映射，复用 Tool Gateway / ToolRegistry 的既有 schema 与审批。第一版仅登记 `desktop.open_uri`、`desktop.open_application`、`desktop.reveal_file`、`desktop.search_files` 等低复杂度动作，每项定义 schema、目标应用/服务、读写范围、风险、超时、返回类型及所需权限。名称仅为提案，不是已存在的工具。

GIO 的 `GApplication` 可导出 Action；`GDBusActionGroup` 可访问已经导出的 Action Group，但不保证所有应用暴露所需业务功能，也不保证获得业务完成回执。应用启动成功与应用任务成功要区分；无确定回执应标为 submitted/unknown，而不是完成。

不得由 LLM 动态将 D-Bus 自省结果注册成可执行工具。文件删除、修改设置、邮件发送等动作待单独评审。

### 7.2 Nautilus（P1）

通过 `nautilus-python` 的 MenuProvider 添加「使用 Trimum」菜单：解释选定文件、审查代码、创建任务、预填整理工作流。菜单回调只提交 URI 和动作意图，不在 Nautilus 内执行模型或阻塞 IO。可选 InfoProvider 后置，用于呈现受限的任务来源或验证状态；不写入任意文件或修改文件管理器内核。

### 7.3 LocalSearch/TinySPARQL（P1）

通过 `org.freedesktop.LocalSearch3` 或实际安装版本的兼容端点，使用 TinySPARQL 查询已存在的文件索引。先实现只读、参数化、限定根目录、结果数量与超时的查询模板；对返回 URI 再执行 Core 授权，避免索引侧信道泄露未授权文件名和内容。未安装、索引未覆盖或未更新的结果必须明确标记，不能声称搜索了全部文件。

LocalSearch 负责全文和元数据检索，不是向量库。只有真实需求证明有必要时再接语义 Embedding/RAG，避免重复索引与重型常驻数据库。GVfs 远程 URI 不默认下载，单独提示网络和凭据需求。

## 8. Wayland 与受控 Computer Use（后置）

能力顺序：L0 应用结构化 API；L1 GIO/Portal；L2 AT-SPI；L3 ScreenCast/RemoteDesktop。每级独立授权，不因上一级失败自动扩大权限。

优先使用 XDG Desktop Portal 的 FileChooser、OpenURI、GlobalShortcuts（实际后端支持时）及后置的 ScreenCast、RemoteDesktop。通过 Portal 返回的会话和授权使用 PipeWire/EIS 等机制，不自行绕过 Wayland。AT-SPI 也属于敏感桌面能力，默认不向 Agent 开放整棵 UI 树。

视觉操作必须由用户显式开启、限时、可见、可紧急停止；只在会话授权范围内采集，不持久化原始屏幕。拒绝、关闭、注销或连接丢失后释放 Portal 会话及 FD。不得用后台键鼠注入、禁用安全检查或无限期授权代替可靠集成。Computer Use 不阻塞前六阶段。

## 9. Personal System Profile 与 System Intelligence

建议新增逻辑上的 `Personal System Profile`，先使用已有配置机制和小型探测缓存，而非新数据库或独立 Agent。区分：机器探测事实、个人偏好、策略与执行历史。硬件规格、GNOME 版本、安装包、IPC 地址、可用 Portal、资源预算均由 G0 读取真实环境；不在代码内硬编码用户名、路径、密钥或特定 GPU。

首版面向真实工作负载：交互式 VS Code 编程、后台 Coding Agent、模型训练、浏览器/课程资料及空闲/电池模式。GNOME 前台活动可以作为分类证据之一，与 cgroup、PSI、eBPF 和 SystemMonitor 数据结合；焦点事件本身不得触发任意内核策略变更。

System Intelligence 继续沿 U7–U10 / R2–R6 的观测→分析→候选策略→人工审批→验证→受控执行流程。先在已验证的 Agent cgroup 中调资源，避免改变整个桌面调度器或电源配置；CPU、内存、IO 改善必须有同机对照实验。不得降低前台桌面响应性或影响系统安全。

## 10. 开发目录建议

```text
trimum/
  src/trimum_core/                 # 继续使用现有 Core
  desktop/                         # 候选：独立安装的用户会话组件
    bridge/                        # PyGObject/GIO + Core IPC
    gnome-shell/                   # GJS extension
    app/                           # GTK4/Libadwaita
    nautilus/                      # 可选文件管理器扩展
    data/                          # .desktop、D-Bus service、GSettings schema
  tests/                           # 现有回归与 desktop 契约测试
  docs/architecture/               # 本提案及裁决
```

目录仅示意：先看现有打包和测试布局再决定，不拆成多个独立仓库、不新增重复的 SDK。Desktop 包须能独立安装/卸载、禁用扩展后 Core 仍正常工作；不修改既有 CLI 命令数量约束。主机私有配置及凭据不提交 Git。

## 11. 分阶段开发工单与依赖

G 编号独立于 U/R 工单。G0/G1 可以与核心复用规划并行；真实执行必须等待相应 U1/U2/U4 的边界验收，Provider 相关场景受 U5 约束，资源智能联动受 U7–U10 约束。

| 工单 | 优先级/依赖 | 交付与验收 |
|---|---|---|
| G0 环境与安全基线 | P0 / 无 | 只读采集 GNOME/Wayland、Core 位置、user bus、GI、Portal、LocalSearch、Nautilus 版本；固定主机 profile、性能基线与威胁模型。输出缺失能力及需决策项，不默认改系统。 |
| G1 Bridge 最小闭环 | P0 / G0；执行依赖 U1/U2 | 版本化 D-Bus/IPC，状态查询、任务提交、取消、重连；已有 Core 真用例。验证伪造请求、断线、重复 ID、未授权用户和沙箱 Agent 无法调用受保护接口。 |
| G2 Shell 与原生审批 | P0 / G1 | 可配置快捷键、状态与任务入口，GTK 任务详情、原生通知、可信审批。Shell disable/enable 无泄漏；拒绝/过期/重放不得产生副作用。未完成可信审批时保持高风险功能禁用。 |
| G3 Desktop Context / Activities | P1 / G1 | 最小前台上下文、预览确认、SearchProvider2。空闲搜索不触发 LLM，缺失字段明确 unknown，锁屏/注销限制采集。 |
| G4 文件与知识工具 | P1 / G1/G3 | Nautilus 菜单、LocalSearch 只读适配、GIO 打开文件。限制根目录/URI/权限；测试未索引、远程挂载、符号链接与敏感路径。 |
| G5 Action Registry | P1 / G1/G2；安全边界已验收 | 3–5 项有限桌面动作，类型化参数、权限、审计和结果语义；未知动作拒绝，无任意 D-Bus 转发。 |
| G6 Portal/AT-SPI/视觉操作 | P2 / G5 | 逐项能力探测、授权、撤销、限时及紧急停止；不支持则保持禁用，不绕过 Wayland。 |
| G7 系统智能联动 | P2 / G3 + 对应 U7–U10 | 同一真实工作负载的观测关联、规则分类、策略建议与经批准的受控资源调整。性能无收益或退化则撤回。 |

每项先完成小范围真实闭环再扩展；按模块保留回退。G0/G1 后必须由维护者审核安全契约；新权限、生产内核改动、远程配对、付费模型实验、正式协议或架构变更另行批准。

## 12. 验收与个人日常使用场景

| 场景 | 用户操作与完成标准 |
|---|---|
| A 编程 | 快捷键提交测试/代码审查工单 → 确认实际工作区 → 既有 Codex/已验收 Provider 受控执行 → GNOME 通知 → 查看结果。 |
| B 文件知识 | Nautilus 选择课程资料/项目文档 → 授权读取 → 本地索引/结构化检索 → 结果与来源清晰；无索引时不捏造。 |
| C 任务与审批 | 后台任务产生待审批事件 → 打开原生详情 → 拒绝/批准指定请求 → Core 产生可核对审计。 |
| D 资源治理 | 前台工作与后台 Agent 同时运行 → 观测实际竞争 → 提供建议 → 经批准调整 Agent 资源 → 比较前台响应与任务耗时。 |
| E 故障恢复 | 扩展禁用、Bridge 崩溃、Core 重启、网络断开、注销 → 不重复执行、不遗留不受控进程，重新连接后显示真实状态。 |

性能验收以维护者实际电脑为主，保留现行 2 vCPU/2 GiB 环境作为轻量 Core 对照而不是 GNOME 整机硬门槛。记录同机无 Trimum/仅 Core/启用桌面集成空闲/单任务/双任务/注销退出等场景；测 PSS/RSS、cgroup memory.current/peak、CPU、磁盘、进程残留、Shell 主线程响应、冷启动与任务首事件。G0 先冻结基线和可接受阈值，不编造未测性能数字。建议 UI 状态事件合并与限频，重型工作不在 Shell/Nautilus 回调内执行。

安全负测覆盖：沙箱 Agent 直接调用 session bus/Bridge/审批 IPC、冒用 request ID、错误文件范围、越权动作、敏感信息泄露、锁屏、Portal 撤销、重复回执、未决高风险请求自动重发。测试夹具与真实 Provider/真机结果分开记录；仅 Mock 通过不算生产验收。

卸载/回退：禁用 Shell 扩展、取消 D-Bus 激活及 user service、移除原生应用/菜单/搜索注册，按用户选择保留或清理偏好；不更改核心权限策略、不清理核心审计与任务历史。回退后 CLI 及原有安全执行链应正常工作。

## 13. 上游复用调查清单

优先复用系统已安装 API，不复制 GNOME 大量源码。必要时考察 Newelle 的 GTK/Libadwaita 界面、模块边界与配置方式，以及现有 GNOME AI Search Provider；本提案未审计这些项目的代码、许可证或维护状态，不能据此判定可直接 vendor。任何代码引入遵守当前 GPL-2.0-only 兼容审查、逐文件许可证、版本锁定及来源记录；系统 API 调用和复制源码分别评估。不得为复用引入整套 AI 框架或额外长期运行服务。

已核对的官方参考（2026-12-09）：

- GJS 扩展开发及最佳实践：https://gjs.guide/extensions/ ；https://gjs.guide/extensions/review-guidelines/best-practices.html
- Quick Settings：https://gjs.guide/extensions/topics/quick-settings.html
- Search Provider：https://gjs.guide/extensions/topics/search-provider.html
- GApplication / GDBusActionGroup / GNotification：https://docs.gtk.org/gio/class.Application.html ；https://docs.gtk.org/gio/class.DBusActionGroup.html ；https://docs.gtk.org/gio/class.Notification.html
- Nautilus Python 扩展：https://gnome.pages.gitlab.gnome.org/nautilus-python/nautilus-python-overview.html
- LocalSearch 查询：https://gnome.pages.gitlab.gnome.org/localsearch/endpoint.html
- TinySPARQL 沙箱与 Portal：https://gnome.pages.gitlab.gnome.org/tinysparql/sandboxing.html
- XDG Desktop Portal：https://flatpak.github.io/xdg-desktop-portal/docs/ （具体接口及 GNOME 后端实测为准）
- Trimum 现行复用计划：https://github.com/guzhujushi/trimum/blob/64e068fbc705a7c341c36ee26fe567f3b980c05d/docs/architecture/unified-reuse-plan.md

## 14. 给 Codex 的规划任务

请在 Plan Mode 阅读本提案、当前 `docs/architecture/unified-reuse-plan.md`、`docs/ARCH.md`、安全规范、最新源码、测试及本地 TODO/STATUS。以个人工作站为目标，先做 G0 只读能力探测，并核对已有 IPC、审批、Workflow、EventBus 和资源模块的实际接口，寻找最小复用路径。

输出：① 真机能力清单及主机配置建议；② 文件/符号级接入矩阵；③ Desktop Bridge 最小接口、安全威胁模型与负测；④ G0–G7 的实际工单、依赖、验收及回退；⑤ 需要维护者裁决的事项。优先完成快捷键→任务→审批→通知的垂直切片，不预设新增常驻服务，不修改 GNOME/Mutter，不重写 Core，不引入未经验证的桌面权限。明确区分现有真实实现、部分实现、Mock、阻塞和待实现能力。当前仅调查和规划，不立即重构或更改系统设置。

## 15. 待维护者裁决

1. 实际 GNOME 版本与 Core 的本地/远程部署；以 G0 探测结果为准。
2. Bridge 按需激活与长期事件订阅之间的取舍；以通知可靠性和性能测试为准。
3. 是否存在能够抵抗目标威胁模型的可信原生审批通道；无法证明时不开放高风险桌面动作。
4. 默认快捷键、个人工作负载、主机性能阈值与任务上下文分享范围。
5. 是否需要后续 Computer Use；不作为首版默认能力。

**最终原则：先让 Trimum 成为维护者每天愿意使用、可以信任的 GNOME 智能基础设施，再决定是否将其中成熟部分扩展为更通用的开源能力。**
