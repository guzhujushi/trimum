# Trimum 全栈开源复用与架构演进报告 v0.2

日期：2026-12-09

状态：Codex 规划输入；候选架构及验证计划，非实施批准

基线：`guzhujushi/trimum` 默认分支 `server`，commit `b8b6e09ca64a42d939adb4575fe2e9551f763a70`。

本报告整合仓库 2026-11-11 的内核复用裁决与《Trimum 开源组件复用与架构演进报告 v0.1》。建议存入 `docs/research/trimum-unified-reuse-report-v0.2.md`，先进行源码级规划，不直接替换架构真源。

## 1. 执行摘要

目标不是再造 Agent IDE，也不是拼装多个完整的 Agent OS，而是在现有 Trimum 基础上，最大限度复用应用层 Agent 控制与操作系统级治理的成熟实现，形成轻量、通用、安全、可观测的 Linux Agent Runtime × System Intelligence。

两个方向必须统一规划：

- 上层：Orca / T3 Code 的 Provider、会话、协作、编排、工作空间、远程交互和持久化机制。
- 底层：AgentCgroup 的细粒度资源治理、SchedCP 的调度与性能验证工具、AgentSight 的系统级观测、ActPlane 的安全策略设计，以及 Linux 原生基础设施。

**关键结论：当前 Trimum 已有 Python Runtime、Tool Gateway、DAG、Landlock、seccomp、cgroup v2 及 eBPF 观测基础。上述外部项目是尚待验证或接入的复用候选，并非当前依赖。不能把已经存在的自有机制当成已复用的上游代码，也不能把已有源码等同于生产环境验收通过。**

推荐优先以当前 Python Core 为可信执行与系统治理主体，借助按需启动的外部 Agent 服务或小范围源码复用增加能力。允许比较将 Orca 或 T3 Code 作为主要通用 Agent 控制平面的方案，但不预设 Rust 重写、TypeScript 全面迁移或双 Node 服务常驻。

## 2. 证据与当前仓库基线

本轮直接读取 GitHub 默认分支元数据、完整递归文件树、架构文档、资源与安全相关源码。未运行代码、未读取用户本地未提交修改，也未读取公开仓库之外的 `STATUS.md` / `TODO.md`（ROADMAP 指明其为本地私有交接件）。以下状态是静态证据，不是运行验收。

| 能力 | 当前证据（相对仓库根目录） | 判断与后续 |
|---|---|---|
| 运行时与打包 | `pyproject.toml`：0.5.0、Python >=3.12、GPL-2.0-only；入口 `trmd`、`trm`、`trimum-client` | 当前不是 Rust Core；保留 Python 基线及既有 CLI |
| Agent 生命周期 | `src/trimum_core/agent_launcher.py`：`launch_agent`、`run_agent`、`terminate_process`；`agent_manager.py`、`agent_runtime.py`、`agent_registry.py` | 已有实现，进一步核查实际接线、回收和恢复 |
| 受控执行 | `tool_gateway.py`：`ToolGateway.execute`，cwd jail、全局策略、Agent 权限、安全规则、威胁检查、JIT 审批 | 保留唯一授权入口；新增外部服务不得绕过 |
| 沙箱施加 | `sandbox_exec.py`：`plan_for`、`apply_current`、`spawn_exec`、`spawn_shell`；`seccomp_exec.py` | 已有 Landlock/seccomp 代码；外部 SDK 必须纳入约束；评估 preexec_fn 的多线程风险 |
| cgroup v2 | `resource_controller.py`：`CgroupV2Controller.prepare_cgroup`、`apply_cgroup`、`preexec_hook`、`kill_cgroup`，有 cpu.max/memory.max 与 PID 读回 | 已有基础，不整体换掉；复用缺失的层级、hint、反馈、动态治理 |
| systemd 子 Agent 资源限额 | `sandbox_limits.py` 生成 `systemd-run --user` argv；`agent_launcher.py` 有 systemd 执行包装 | 已有路径，不能把 P1 当作零起点；审查 unsupported 时资源约束是否真的满足调用策略 |
| eBPF | `bpf/bpf_guard.bpf.c`、`bpf/exec_guard.bpf.c`、`bpf_loader.py`、`bpf_helper*.py`、`bpf_audit.py` | 已有观测链路；架构文档称曾真机跑通，本轮未复测。不是 BPF LSM 强制执行 |
| 最小权限 helper | `deploy/trimum-bpf-helper.service`：CAP_BPF + CAP_PERFMON；独立 RuntimeDirectory、AF_UNIX、NoNewPrivileges | 已有服务边界；不可扩成任意命令或任意 BPF 加载器 |
| 通用工作流 | `workflow_engine.py`：`WorkflowEngine.validate_dag`、`topological_sort`、`run`、节点状态机与条件边；`workflow_runtime.py` 等 | 已有 DAG；Orca 必须证明减少重复维护，而非仅凭有 DAG 就替换 |
| 事件系统 | `event_bus.py`：异步 pub/sub、内存回放、task/event 命名空间；`event_index.py`、`audit_store.py` | 已有业务事件与审计；持久化恢复语义需进一步核查，不能把 WAL 规划写成实现 |
| Coding Agent | `codex_launcher.py`：`resolve_codex_argv`；默认 codex exec workspace-write；`coding_agent.py`、相关测试 | 已有启动器与自有编码能力；上游 Provider 是补强/替代候选 |
| 系统分析 | `system_monitor.py`；`docs/architecture/system-intelligence.md` | 阈值告警已存在；统一工作负载分类、策略库、系统策略选择与验证回滚尚待建设 |
| sched_ext / memcg BPF / BPF LSM | `docs/architecture/code-reuse.md`、`system-intelligence.md`、`ROADMAP.md` | 计划与能力评估，不是已接入。Linux 7.0.0-31 为文档记载真机基线，本轮未读取真实内核 |

注意：`policy_engine.py` 是现有安全策略引擎（allow/confirm/deny），并非未来的 System Intelligence 系统优化策略引擎。两者必须保持语义和授权边界清晰。

## 3. 原有决策与此次需重新评估的冲突

`docs/architecture/code-reuse.md` 是现有复用与许可证真源。以下旧裁决应默认保留：

- GPL-2.0-only；历史 MIT 发布按原授权；新增第三方依赖逐项审计。
- AgentCgroup 第一优先，小范围复用，不整体引入 agentcgroupd。
- SchedCP / AgentSight 可选外部工具；ActPlane 仅设计参考；AIOS / Cerebrum 已放弃接入，不重新排期。
- 核心保持 Python、不引入不必要的构建工具链与第二个常驻控制面。
- RuntimeKernel 薄门面，既有模块不为架构美观而拆改。
- 资源硬约束失败关闭；token/成本超限走 pending 审批；高风险不能由模型自行授权。
- helper 不增加 CAP_SYS_ADMIN；无任意命令、网络、任意 BPF 路径；不为 PoC 放宽生产权限。
- R1/R2 优先；System Intelligence 规则/阈值优先、Git 版本化 YAML 策略库、AI 提议 + 人审 + 强制验证；反馈闭环待基础稳定。

新增 Orca/T3 Code 调研意味着原文「默认不引入 Node」可能需要**范围受限的例外**：仅在用户安装并启用某个外部 Agent 适配器时启动独立服务，不改变 Python Core 的默认安装路径。若 Codex 认为完整 TypeScript 控制平面更优，应列出资源、迁移、维护与权限证据，作为维护者批准的架构决策（ADR），不得自行覆盖既定约束。

另有必须消除的历史语义差异：`sandbox_limits.py` 的 unsupported 路径会返回原 argv；`sandbox_exec.py` 文档存在显式 off 机制。Codex 必须追踪调用者是否在要求强制资源/安全边界时阻断执行；不得把报告中的 fail-closed 目标误认为所有现有路径均已满足。显式本地开发模式与受治理生产任务应清楚区分。

## 4. 统一复用对象与候选方式

复用优先级：稳定外部接口/已有成熟依赖 → 小范围适配或 vendor → 最小上游补丁 → 设计参考 → 自研。原仓库 A/B/C/D 档位保留：A 小范围代码复用，B 可选外部工具，C 设计参考，D 不采用。上层独立服务接入属于 B 的扩展候选；若改变主要控制面，必须另行 ADR。

| 项目 | 技术栈与许可（待锁定版本核对） | 首选复用方式 | 复用价值 / 非目标 |
|---|---|---|---|
| AgentCgroup | Python、bash、C/eBPF，GPL-2.0 | A，最高优先级 | session/tool-call cgroup、memory.high、OOM 反馈、资源 hint、JSONL 指标；不复制完整 daemon |
| SchedCP | Rust 控制面及 Python Agent/实验代码，原仓库记录 MIT | B | 调度器枚举、负载分析、基准、验证与策略选择接口；不授权模型任意调度器加载 |
| AgentSight | Rust/eBPF，原仓库记录 MIT | B | 系统行为与会话关联、深度诊断；默认观测仍走现有 BPF/helper/SystemMonitor |
| ActPlane | Rust/eBPF LSM，原仓库记录 MIT | C | 信息流策略、进程血缘、拒绝原因回灌；权限冲突解决前不接入运行时 |
| Orca | TypeScript/Node/Electron 客户端，v0.1 记录 MIT | B 首验，A 视模块边界 | orcad、Task/Run/Dispatch/Worker、消息与决策门、工作区、终端；不默认安装 Electron |
| T3 Code | TypeScript/Node/Bun 生态、Effect/Electron 客户端，v0.1 记录 MIT | B 首验，A 视包可复用性 | Provider、RPC 契约、会话、持久化命令/副作用机制；不全量迁移现有 Workflow |
| systemd / cgroup v2 / Landlock / seccomp / libbpf | Linux 原生机制与各自用户态工具 | 保留现有接入 | 确定性强制与资源治理的基线，不由应用层工作区机制替代 |
| AIOS / Cerebrum | Python 应用层 Agent OS | D | 保留历史研究；不列入接入候选 |

本轮补充查询确认 AgentCgroup 上游公开说明包含 tool-call 临时 cgroup、sched_ext 与 memcg_bpf_ops，以及 cgroup v2 fallback；SchedCP、AgentSight、ActPlane 的公开仓库也存在。上层结论来自 v0.1 调研，未重新执行上游构建和测试。全部上游需在 Codex 规划阶段固定 commit、核实 LICENSE 与依赖闭包，再决定具体实施。

## 5. 上层：Orca / T3 Code 的复用边界

### 5.1 T3 Code

优先验证 `apps/server`、`packages/contracts`、`packages/client-runtime`、`packages/provider-core`/`provider-*` 等 v0.1 记录的候选入口。以锁定版本为准，不能假设私有 monorepo 包等于公共 SDK。

- 优先复用 Codex、Muse 等 Provider 的结构化消息、流式事件、取消、认证及会话恢复，逐项确认真实支持与授权流程。
- 研究 Effect 的 Scope、结构化并发、类型化错误和资源生命周期。不是为了引入框架而引入框架。
- 复用命令、持久化状态与异步副作用分离的机制时，必须明确 outbox、幂等、重启恢复和事件留存窗口；不能把业务事件当成安全审计。
- 核查运行时是否必须安装 Node/Bun、原生 PTY 模块、完整 monorepo 构建工具；优先发布物或稳定协议。

### 5.2 Orca

v0.1 调研记录其有独立 Linux `orcad` server-only 发布物（下载约 60 MB，为公开说明，不是安装体积或 RSS 实测）；需要核实结构化会话和编排功能在指定 server-only 版本上是否完整可用。

- 优先尝试无头 CLI/RPC：创建 Run/Task、Dispatch Worker、消息、依赖、取消、失败恢复。
- 对照现有 `WorkflowEngine` 和 `workflow_runtime.py`，比较通用性、条件边、审批、预算、恢复、外部工具支持；不自动废弃 TARL 或非编程工作流。
- 核查 `@orca/process-host` 等候选模块、PTY 与 SDK 的真实派生路径，研究最小启动委派补丁。
- systemd scope 等已有资源限制可复用，但不能把「限制失败仍启动」作为 Trimum 生产默认。

### 5.3 按模块映射

| 现有 Trimum | 候选上游 | 建议 |
|---|---|---|
| `codex_launcher.py`、`coding_agent.py`、`llm_router.py` | T3 Code Provider / Orca Provider | 优先复用交互协议与会话；LLM Router 的通用模型能力保留，避免混为 Coding Provider |
| `agent_manager.py`、`agent_registry.py`、`agent_runtime.py` | 两者的会话和 Worker 管理 | Trimum 拥有本地执行身份和生命周期；上游可以拥有其应用会话，不做双向状态主控 |
| `workflow_engine.py`、`workflow_runtime.py`、`delegation.py` | Orca orchestration | 第一阶段以一个节点/一个子任务委派，不替换全局 DAG；验证后才考虑收敛 |
| `event_bus.py`、`event_index.py` | T3 Code 持久化机制 / Orca messages | 建立事件桥和明确的状态归属；按需引入 outbox/replay，不双写两套权威状态 |
| `ipc_handler.py`、`agent_socket.py`、`trimum_client.py` | T3 Code RPC / Orca CLI | 优先已有 IPC 上做薄适配；保留身份、审批和版本协商 |
| `mcp_bridge.py`、`mcp_client.py`、`tool_gateway.py` | 上游工具/MCP 适配 | 只复用协议与工具声明；受保护工具仍由现有 Gateway 授权执行 |
| `approvals.py`、`audit_store.py`、`security_rule.py` | 上游审批或决策门 | 可复用交互展示，安全授权与审计仍归 Trimum |

## 6. 底层：AgentCgroup 资源治理接入

### 6.1 原有 P1 计划改成增量接入

现有 `CgroupV2Controller` 和 `sandbox_limits` 已覆盖部分基础 cgroup/systemd 能力。应先验证其真实约束、委派及回收，再从 AgentCgroup 提取差异，而不是重新写一遍控制器。

| 上游候选 | 现有落点 | 增量能力 / 验收 |
|---|---|---|
| `agentcg/agentcgroupd.py`（路径以锁定树为准） | `resource_controller.py`、`agent_launcher.py` | session/workflow/agent/tool 层级、父预算与清理；父子配额不可被绕过 |
| bash wrapper | `sandbox_exec.spawn_exec/spawn_shell`、`tool_dispatchers.py` | 复用临时 cgroup 生命周期思想与适用代码；验证 shell、PTY、SDK、MCP 不漏管；不把 bash wrapper 当唯一安全入口 |
| `memcg_controller.py` | `CgroupV2Controller` | memory.high、memory.max、swap、OOM 事件和回收的统一接口；保留稳定 cgroup v2 fallback |
| `AGENT_RESOURCE_HINT` | Plan schema / `delegation.py` / RuntimeKernel | 仅是请求或建议，不是权限；对上限取交集并审计 |
| OOM stderr 反馈 | `agent_launcher.py`、Tool 返回、EventBus | 结构化 RESOURCE_EXHAUSTED/原因/证据，供 Agent 调整；禁止由 Agent 自动提升配额 |
| JSONL metrics | `system_monitor.py`、`event_bus.py`、`bpf_audit.py` | 关联 run_id、agent_id、tool_call_id、cgroup 标识，去敏、采样、背压 |
| sched_ext / scx_flatcg | System Intelligence 可选策略 | 仅实验环境验证加载、卸载、故障回退、系统级影响；不进入默认启动链 |
| memcg_bpf_ops | 可选 Memory Backend | 独立确认真实内核接口和权限；不可用时停留 cgroup v2，不补丁升级生产内核来满足测试 |

### 6.2 统一执行生命周期

建议以已存在的 Python 启动路径为基础设计最小接口，不强制创建新 daemon：

1. 接收结构化执行请求（主体、run、argv、workspace、能力、资源需求）。
2. 经现有 Gateway/Runtime 判定，计算用户、任务、Agent 与上限交集；高风险进入现有审批。
3. 创建受委派的资源单元，验证资源属性；受治理任务在强制边界不可用时拒绝。
4. 在实际 exec 前落实 cgroup 归属和沙箱；避免先运行不受控代码再事后迁入。
5. 管理流式 I/O 或 PTY、取消、退出、进程树与回收；采集资源指标。
6. 回传状态与结构化失败原因；清理临时 cgroup，保留安全审计和必要证据。

候选资源树（仅概念，实际 systemd delegation / cgroup v2 internal-process 约束需实测）：

```text
user delegated subtree
  └── trimum session/run
      ├── control-plane (按需、非特权)
      └── agent/workflow groups
          ├── agent process group
          └── tool-call groups (短生命周期)
```

必须特别验证：长驻 Provider 自己派生子进程时是否继承合适边界；工具调用是否有可可信识别的边界；不能仅依靠 Agent 自报 tool-call ID 做强制控制。无法精确区分时，先落实整棵 Agent 进程树的可靠限额，不假称 tool-call 级隔离。

## 7. 底层：SchedCP / AgentSight / ActPlane 与系统智能闭环

### 7.1 SchedCP

保留可选外部工具定位。优先复用负载 profiling、调度器选择、基准与历史记录接口，不默认允许其运行调度器。区分查询能力和控制能力：查询可以受限接入；全局调度器加载、替换、卸载需要独立审批、验证和明确回滚。对生产默认无需安装 Rust 工具链。

### 7.2 AgentSight

以显式启用的深度诊断模式接入可执行文件，验证可观测性与现有 eBPF 事件的互补性。优先抽取会话、模型、工具、文件、网络之间的关联 schema；避免重复采集、重复特权服务和敏感数据泄露。模型请求正文、凭据、文件内容默认不进入跨服务日志。观测不可用不应降低安全控制。

### 7.3 ActPlane

维持只作设计参考的裁决：借鉴信息流/标签策略、进程血缘与可解释的拒绝反馈。原仓库记录其权限要求与当前 helper 红线冲突；即使上游后续改善，也必须先单独核查实际 capability、BPF LSM 激活、规则覆盖及故障行为，再提交 ADR，不默许生产接入。

### 7.4 Linux 7.0 能力验证矩阵

| 项 | 最小验证 | 不可用时 |
|---|---|---|
| cgroup v2/systemd | delegated subtree、cpu/memory/pids/swap 控制读回、后代归属、清理 | 强制资源任务拒绝；只读 psutil 仅标记观测 |
| Landlock/seccomp | ABI/配置与拒绝用例；真实启动器下生效，验证网络/UDS/FD 边界 | 不满足任务要求就拒绝；不得自动 off |
| eBPF observation | BTF、tracepoint、helper 白名单与权限、事件回灌 | 标明 unavailable，只降观测 |
| sched_ext | 内核配置、实际启用与最小加载/卸载；在隔离测试机验证回退 | 使用原有调度器，实验功能禁用 |
| memcg BPF | 真实 struct_ops 支持、加载要求、fallback | 继续 cgroup v2 标准机制 |
| BPF LSM | LSM 激活、实际 attach 能力、拒绝与回滚测试 | 保持当前沙箱与 Gateway；不宣称 BPF LSM 生效 |

内核版本、CONFIG=y、BTF 存在只代表候选前提，不能替代运行测试。当前 helper 保持 CAP_BPF/CAP_PERFMON 与原白名单；不能为了接入上游而直接增加 CAP_SYS_ADMIN。sched_ext 可能影响全机，实验必须与日常开发机隔离，先获得明确批准。

### 7.5 最终系统智能闭环（沿用 R3–R6）

```text
Agent Runtime / 外部 Provider
         │ run、阶段、预算、失败
         ▼
现有 cgroup + BPF observation + 可选 AgentSight
         │ 结构化指标与证据
         ▼
Workload Analysis（规则优先、unknown 保留）
         ▼
Policy Repository（Git YAML）→ System Policy Engine
         │ 候选策略、适用条件、证据
         ▼
人工审批 + Execution Verifier + 隔离基准
         ▼
有限受控执行（既有 cgroup；可选经验证策略）
         │ 结果、异常、回滚证据
         └──→ 后续任务的资源建议（R6，暂缓自动闭环）
```

业务任务、内核观测和策略执行属于不同权威来源。LLM 只能提出策略，不能自行发放权限、加载任意 BPF 或提升资源上限；内核 verifier 也不等同于业务正确性或性能安全证明。

## 8. 三种主要架构与选择标准

### 8.1 C：现有 Python Trimum 主体（推荐第一阶段）

```text
trm / 既有 API / 可选客户端
          |
Python RuntimeKernel + Workflow + EventBus
          |                         |
Tool Gateway / 审批             按需 Agent adapter
          |                         | Orca 或 T3 Code
          +------ 受控执行请求 ------+
          |
Python AgentLauncher / Sandbox / ResourceController
          |
Linux cgroup / systemd / Landlock / seccomp
          |
现有 BPF helper / System Intelligence / 可选外部观测与调度工具
```

优点：保留通用任务、TARL、工具与安全能力；迁移小；兼容当前单控制面裁决。缺点：可能仍维护部分重复的业务编排；需设计外部会话委派和执行接管。优先做单 Provider 端到端验证。

### 8.2 A：T3 Code 为主要通用 Agent 控制平面

保留 Python Trimum 可信执行/系统治理层，并明确哪些通用 Agent 会话与任务状态迁移给 T3 Code。Orca 仅补充真正独有的协作能力。优势：可能减少 Provider 和会话维护；风险：Node 运行成本、Effect/协议依赖、现有通用 Workflow 迁移、安全入口改动。

### 8.3 B：orcad 为主要通用 Agent 控制平面

保留 Python Trimum 的安全与资源治理，复用 Orca 无头编排、会话、工作区等；T3 Code 只补齐明确缺失的 Provider。优势：可能复用更广；风险：server-only 功能覆盖、协议稳定性、内部进程路径、现有 Workflow 和 TARL 迁移。

### 8.4 比较与晋级门槛

| 判据 | 必须提交的证据 |
|---|---|
| 可信边界 | 所有真实进程/PTY/SDK/工具执行路径及越权负测；不能绕过本地授权与隔离 |
| 复用收益 | 可删除或停止维护的现有模块、上游直接复用模块、最小补丁范围，避免以 LOC 盲目衡量 |
| 通用性 | 编程之外的 shell/MCP/workflow、审批、TARL 与现有 CLI 功能不回归 |
| 生命周期 | 启动、取消、重连、崩溃恢复、孤儿清理、按需退出 |
| 资源 | 基线与候选的冷启动、PSS/RSS、cgroup memory.current、峰值、磁盘、CPU；2 vCPU/2 GiB 类环境验证 |
| 维护 | 上游升级演练、依赖锁定、许可证、测试和回滚；不默认双控制面常驻 |

任何安全关键项失败则不晋级。其余项目以实测差异和维护成本比较，不凭 stars 或项目功能列表决定。无证据证明 A/B 整体迁移净收益时，选择 C。

## 9. 跨层接口与安全不变量

候选 `ExecutionBackend` 不预设为新 UDS 服务：可以是现有 Python 调用、现有 IPC 扩展或上游受控启动器。最小能力：spawn、PTY、stream、signal/cancel、wait、resource events；必要时再扩展 resize 与恢复。请求采用结构化参数，传入可信主体引用、工作区、资源预算、能力和请求 ID，不能把上游传来的权限、用户 ID、PID 等字段直接当成可信事实。

状态权威：Trimum 拥有授权、执行身份、资源分配、隔离和可信审计；选定的 Provider/控制面拥有其会话和内部任务状态；每个工作流实例只能有一个权威调度者。跨层事件包含关联 ID、来源、序号与错误语义；重复消息不得重复启动高风险命令。

必须进行以下防绕过验证：

- SDK 内部 child_process、node-pty、shell、Git hooks、MCP 子进程、文件写入及 SSH 等实际路径。
- 继承文件描述符、可写 cgroup 控制文件、user bus、宿主 RPC socket、凭据目录、上游网络监听和远程执行。
- 审批只能绑定具体授权范围和参数；不能因为上游用户点击允许或 Agent 自报安全而跳过 Trimum 策略。
- 本地沙箱不自动覆盖远程 SSH 主机；远端执行要么接独立受治理端点，要么明确禁用/不纳入安全保证。
- 同 UID 的 UDS peer credential 不能单独当作任务级权限；需验证实际身份、能力、连接范围和敏感 IPC 的隔离。
- 现有 Python preexec_fn 多线程风险需验证；如必要评估小型独立 launcher 或成熟库，但不得默认重写全 Core。
- 安全执行失败不得以 fallback 改成无限制执行。观测日志丢失可降观测，但审批/授权或强制边界失效须拒绝受保护任务。

## 10. 分阶段工单（供 Codex 细化）

阶段不是完成承诺；每项须产生真实验收证据。允许两个调查轨道并行，但集成依赖统一执行边界。

| 工单 | 对应旧路线 | 工作内容 | 验收 / 回退 |
|---|---|---|---|
| U0 基线盘点 | R1/R2、P0 | 固定源码与上游 commit，读取本地 TODO/STATUS/AGENTS；调用图、现有测试、配置和性能基线；列已实现/部分/未实现/Mock | 可追溯证据表，现有测试结果，不修改业务 |
| U1 资源控制差异审计 | R1/P1 | 对照 AgentCgroup 与 `resource_controller`/`sandbox_limits`，核查已有 systemd 与 cgroup 生命周期 | 提交可复用符号和重复代码清单；确定安全失败语义 |
| U2 执行边界收敛 | R1 | 检查 Tool Gateway、launcher、MCP、Codex、PTY 路径；最小扩展现有执行接口 | 一个真实执行覆盖审批、强制资源、沙箱、取消、审计；越权拒绝；关闭新适配器可回退 |
| U3 上层对比 PoC（可与 U1 并行调查） | R1 可选轨道 | Orca server-only 与 T3 Code server 分别运行，单 Provider 与多 Worker 场景；记录真实进程/依赖/内存 | 不默认安装全桌面；独立启动/停止；完整比较，选 A/B/C |
| U4 AgentCgroup 稳定接入 | R1/P1 | 小范围复用 session/tool-call 生命周期、memory.high、指标、hint/OOM；不带完整 daemon | 压测和限额读回，异常清理、预算交集；禁用新增策略仍保留原有强制边界 |
| U5 单上游真实集成 | R1 | 在 U2/U3/U4 验证基础上，按选定方案接一个真实 Provider 与受控工具调用 | 从 trm 请求到结构化结果；审批拒绝/断连/取消/重启；不新增不受控进程 |
| U6 编排与事件收敛 | R1/R2 | 对照 Orca DAG 和 Trimum 通用 Workflow；T3 Code 持久化机制差异；只消除经证明的重复 | 非编程工作流回归；幂等/恢复；单一权威状态；备份及迁移回退 |
| U7 观测与可选诊断 | R2/P2 | 统一 cgroup/现有 BPF 指标与关联 ID；AgentSight 可选深度诊断 | 有界开销、采样、去敏、失败明确；卸载可选工具不损核心 |
| U8 工作负载分析和策略库 | R3/R4 | 规则/阈值、unknown、证据链、Git YAML；参考 SchedCP 接口 | 可复现实验数据，策略可解释、版本化，不自动部署 |
| U9 内核高级能力 PoC | P3/R5 | 独立实验环境验证 sched_ext / memcg BPF / BPF LSM，SchedCP 可选工具，ActPlane 仍只参考 | 最小能力测试、权限报告、基准、回滚；不通过不进入默认生产路径 |
| U10 系统验证与反馈 | R5/R6 | 人审、验证器、受控执行、熔断、回滚；基础稳定后才设计反馈 | 实验前后指标、异常演练、失败不扩大权限；自动反馈另行批准 |

建议 U0 后分两条支线：U1/U2（执行与资源）和 U3（上游复用验证）。在共同接口确认后再合流；U7 可与上层接入并行。原 R1/R2 主线不因高级内核实验失败而停摆。

## 11. 测试、性能与验收策略

- 保留并运行现有 `tests/test_resource_controller.py`、`test_sandbox_exec.py`、`test_sandbox_limits.py`、`test_seccomp_exec.py`、`test_agent_launcher_run.py`、`test_gateway_approval.py`、`test_workflow_runtime.py`、`test_workflow_codex_node.py`、`test_event_bus.py`、`test_bpf_helper*.py` 等；检查 `scripts/accept_s4.py` 等是否适用于真实 Linux 环境。
- 单元测试不能替代内核验收：临时 cgroup 权限、真实后代进程、内存与 swap、PID/CPU 配额、拒绝路径、无孤儿进程需在隔离 Linux 环境验证。
- 上游 PoC 至少包含真实 Provider 的启动、流式输出、工具执行、取消、失败、恢复；模型额度或登录若无法获得，标为阻塞而非用 Mock 伪造验收。允许先使用无模型的确定性进程夹具验证执行边界。
- 性能记录至少包含：默认安装、空闲、单 Agent、并行任务、退出后五种场景；分开记录 OS 基线、服务进程与 Agent 进程的资源成本，使用统一测试负载和采样方法。
- 旧目标是整机/运行环境空闲内存低于 2 GiB；2 GiB 类主机测试时必须同时报告 OS 基线与 Trimum 额外开销，不将 2 GiB 等同于新服务可独占预算。具体启动时延、磁盘、内存预算由 U0 实测后冻结，不编造性能结论。
- 记录准确的 tested/partial/mock/blocked/not implemented 状态；每项写测试命令、环境、结果、日志、限制。高权限系统测试必须明确授权。

## 12. 许可证、供应链与维护

当前 Trimum 为 GPL-2.0-only。MIT 代码通常可以在保留版权和许可声明的条件下纳入 GPLv2 项目，但不可用仓库根许可证替代对每个复制文件及依赖的审计。AgentCgroup 必须检查精确 SPDX、每个源文件、submodule、scheduler 及 eBPF 代码许可。Apache-2.0 等与 GPL-2.0-only 的组合兼容性应单独评估；不能假设所有 npm 依赖均可直接 vendor。独立进程通信也不是当然免除分发义务的法律结论。

采用 `third_party/<project>/` 来源记录或同等机制：上游 URL、固定 commit/tag、许可证、复制路径、修改、测试、补丁、更新策略。优先稳定发行物/协议和可上游合并的最小补丁；新依赖默认关闭，分别隔离运行环境，不污染现有 Python venv。安装、认证、网络监听、升级和卸载都需明确边界。

## 13. Codex 规划模式输入

以下提示词可直接用于 Codex Plan Mode：

> 阅读本报告、仓库 AGENTS.md（若存在）、本地 TODO.md/STATUS.md、docs/ARCH.md、docs/ROADMAP.md、docs/architecture/{agent-runtime,system-intelligence,code-reuse}.md，以及实际源码、配置和测试。以本地最新 commit 为准，记录与本报告基线的差异。完整评估 AgentCgroup、SchedCP、AgentSight、ActPlane、Orca、T3 Code 的锁定版本源码和依赖；AIOS 不重新排期。目标是最大化真正代码/服务复用，并同时推进 Agent Runtime 与 System Intelligence，不重复开发现有正确能力。
>
> 先建立当前架构和执行路径证据图，尤其审查 Tool Gateway、沙箱、cgroup、systemd、BPF helper、工作流、事件、Codex、MCP 的调用关系。精确区分已有功能、缺失功能、已接入第三方代码与仅有设计。对上游建立文件/符号级复用矩阵，给出依赖闭包、许可证、权限、补丁面及维护成本。对 A/B/C 三种架构进行安全与资源比较；不预设语言重写或控制面替换。制定内核能力自检、上游 headless PoC、统一执行边界、AgentCgroup 增量接入、单上游集成、观测及策略闭环的依赖计划。
>
> 最终输出架构证据、候选 ADR、精确模块映射、每个工单的文件级修改范围、前置依赖、真实验收测试、回退方案、资源与许可证风险、待维护者决策及未验证假设。根据本地真实情况调整 U0–U10 和 R1–R6/P0–P3 的映射，不新建重复路线图。若需改变核心语言、协议、安全边界、权限、许可证、付费额度或执行不可逆操作，明确列为待批准项。当前只读研究和规划，不修改业务代码，不擅自安装或加载内核程序。普通证据缺口记为阻塞，继续其他调查；禁止占位验收或把 README 当作完整证据。

规划输出建议：一份总 ADR/实施计划、一份源码级复用矩阵、一份最小验证工单清单；经维护者批准后再同步架构真源与本地 TODO。不要默认以 v0.2 报告覆盖现有文档。

## 14. 资料与证据范围

Trimum 固定基线：<https://github.com/guzhujushi/trimum/tree/b8b6e09ca64a42d939adb4575fe2e9551f763a70>。

- 现有复用决策：<https://github.com/guzhujushi/trimum/blob/b8b6e09ca64a42d939adb4575fe2e9551f763a70/docs/architecture/code-reuse.md>
- 系统智能：<https://github.com/guzhujushi/trimum/blob/b8b6e09ca64a42d939adb4575fe2e9551f763a70/docs/architecture/system-intelligence.md>
- Agent Runtime：<https://github.com/guzhujushi/trimum/blob/b8b6e09ca64a42d939adb4575fe2e9551f763a70/docs/architecture/agent-runtime.md>
- ROADMAP：<https://github.com/guzhujushi/trimum/blob/b8b6e09ca64a42d939adb4575fe2e9551f763a70/docs/ROADMAP.md>
- 源码：上述固定基线的 `src/trimum_core/`、`deploy/`、`bpf/`、`pyproject.toml`，具体符号见第 2 节。
- AgentCgroup：<https://github.com/eunomia-bpf/agentcgroup>；组件说明：<https://github.com/eunomia-bpf/agentcgroup/blob/main/agentcg/README.md>；研究边界：<https://eunomia.dev/blog/2026/02/17/agentcgroup-what-happens-when-ai-coding-agents-meet-os-resources/>
- SchedCP：<https://github.com/eunomia-bpf/schedcp>
- AgentSight：<https://github.com/eunomia-bpf/agentsight>
- ActPlane：<https://github.com/eunomia-bpf/ActPlane>
- Orca：<https://github.com/stablyai/orca>
- T3 Code：<https://github.com/pingdotgg/t3code>
- 上层服务调查继承此前生成的 `trimum-open-source-reuse-report-v0.1.md`，其中描述 orcad、T3 Code Effect/Provider 与相关公开资料。此处未重新进行上游全量源码审计，具体包名、发行物、协议、许可和依赖应由 U0/U3 重新固定验证。

**本报告的限制：** 本轮静态阅读了当前默认分支的完整文件树、选定文件与关键文档，并补充公开上游资料查询；未运行测试、未测真实资源、未核查所有调用路径、未验证每个第三方许可证。没有修改 GitHub 仓库。架构 C 是建议的低风险起点而非已批准的终局；A/B 与高级内核特性仍有待验证。
