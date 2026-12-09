# trimum 统一架构决策与开源复用实施计划

2026-12-09 · 研究基线 `server@b8b6e09ca64a42d939adb4575fe2e9551f763a70`。本计划记录第一阶段选型、工单依赖及验收条件。阶段定义见 [ROADMAP](../ROADMAP.md)，依赖与许可证政策见[代码复用裁决](code-reuse.md)，整体架构见 [ARCH](../ARCH.md)。

## 1. 架构决策

**第一阶段采用 C，保留 Python Runtime 主控。** trimum 持有授权、执行身份、资源配额、通用 Workflow 和可信审计。外部 Provider 按需启动，拥有自己的会话和内部 Worker。一个 Workflow 实例只有一个权威调度者。R1 和 R2 可以在外部 Provider 实验完成前交付。

| 候选 | 可直接复用或保留的能力 | 晋级条件 |
|---|---|---|
| C · Python 主控 | 保留既有 CLI、DAG、条件边、TARL、审批和 Linux 执行链。将一个受控节点委派给外部会话。 | 以现有 Codex 入口为对照，完成一次真实受保护工具调用、取消和恢复。优先试 T3 Codex。 |
| A · T3 Code 主控 | 多 Provider 会话、命令回执和内部副作用恢复。 | 列出可以退役的本地模块，证明同一资源预算内的净收益，通过非编程 Workflow、TARL、权限和恢复回归，再提交主控迁移 ADR。 |
| B · Orca 主控 | 多 Worker 分派、终端、工作区和协作状态。 | 验证 server-only 实际进程树、原生 PTY、Worker 恢复及资源成本；证明迁移现有调度状态有净收益，再提交 ADR。 |

默认安装继续使用 Python Core。实验一次只启用一个上游。核心语言、主控归属、helper 权限、生产内核、付费模型实验和自动策略执行的变更分别由维护者批准。AIOS/Cerebrum 保持历史归档。

### 本仓起点

- `AgentManager.spawn` 已有 hard 路径，`CgroupV2Controller.prepare_cgroup` 读回 CPU/内存限额，`preexec_hook` 在 exec 前入组，启动后再核对 PID。首选 `cgroup.kill`，其后备枚举只覆盖当前组；嵌套叶组需另测。
- `delegation → run_agent` 经 systemd 时，由 `_sandbox_wrapper_argv` 将 Landlock/seccomp 放在单元内。基础 `sandbox_limits.build_command` 与 `sandbox_exec` 的兼容分支允许 unsupported 状态运行。新入口必须显式区分 hard 与 soft。
- 基线的 Shell 工具已通过 Gateway 和 dispatcher；Workflow Codex 与 stdio MCP 当时直接派生并继承环境。保留前者的一次性审批和人工激活，分别检查 MCP 服务的启动和工具调用。
- `WorkflowRuntime._persist_run/load_runs` 提供历史记录；EventBus 支持内存回放；`BpfAlertPoller` 已接 daemon。持久回执、崩溃恢复和安全审计分别验收。既有 `policy_engine.py` 负责安全授权。
- 基线回归 2534 通过、4 跳过；CLI 命令面断言为顶层 25、总数 87。Linux 7.0.0-31 上实测 Landlock ABI 8、sched_ext 状态 disabled，活动 LSM 列表没有 bpf，vmlinux BTF 未发现上游内存程序要求的 `memcg_bpf_ops`。历史单次 MemoryCurrent 采样为 trmd 约 50.1 MiB、helper 约 35.5 MiB；候选比较需另测。

## 2. 文件与符号级复用矩阵

链接指向本次审查的固定提交。A 表示小范围代码复用，B 表示可选外部工具或服务，C 表示设计参考。

| 项目与源码 | 复用对象 | 接入点、依赖和限制 |
|---|---|---|
| AgentCgroup · A · [memcg_controller.py](https://github.com/eunomia-bpf/agentcgroup/blob/65442d21fa5980fba76c45e67e5dcf559b8264be/agentcg/memcg_controller.py) | `_read_memory_events` 只需文件读取和标准库；`_read_psi_total` 上游缺失时返回 0；`CgroupMemcgController.poll` 会主动调节。 | 在 `resource_controller.py` 接内核计数；PSI 缺失保留 unknown。逐文件授权核清后才复制实现。自动调节留给 R4/R5。 |
| AgentCgroup · [bash_wrapper.sh](https://github.com/eunomia-bpf/agentcgroup/blob/65442d21fa5980fba76c45e67e5dcf559b8264be/agentcg/bash_wrapper.sh) | `agentcgroupd.handle_event` 观察 EXEC；wrapper 自行迁移、清理并以 137 推断 OOM。高级程序为 `high_mcg_ops/low_mcg_ops` 和 `flatcg_ops`。 | 复用临时组生命周期测试与压力负载。可信启动器建组，结合叶组 oom_kill 增量与退出原因判定。区分人工 SIGKILL、压力和 OOM。仅导出允许字段。 |
| T3 Code · B · [CodexDriver](https://github.com/pingdotgg/t3code/blob/db982ed7f4ddab607432382cd5b49574cdb6d28d/apps/server/src/provider/Drivers/CodexDriver.ts) · [client.ts](https://github.com/pingdotgg/t3code/blob/db982ed7f4ddab607432382cd5b49574cdb6d28d/packages/effect-codex-app-server/src/client.ts) | `CodexDriver` 注入 Effect ChildProcessSpawner；`layerChildProcess` 接受现有 handle；`ProviderAdapterV2SessionRuntime` 描述事件和打断。Muse 有独立 driver 与 SDK。 | 从发布的 t3 server 接口验证认证、流式消息、取消、恢复。私有 workspace 包需要独立维护评估。必要时仅在 spawner 做可上游合并的小补丁。 |
| T3 Code · [EffectOutboxV2](https://github.com/pingdotgg/t3code/blob/db982ed7f4ddab607432382cd5b49574cdb6d28d/apps/server/src/orchestration-v2/EffectOutbox.ts) | `CommandReceiptStoreV2` 存命令回执，outbox 提供领取、租约、清理；turn.start 等副作用与进程绑定。已结算记录保留七天。 | 使用上游自身的会话恢复。trimum 持久化自身回执和会话引用；执行结果不确定的高风险请求转待核对。留存按本地审计与恢复需求确定。 |
| Orca · B · [dispatchTaskToWorker](https://github.com/stablyai/orca/blob/1e4bdf3d3858b5c82b897c7d127a4519555e083d/src/main/runtime/orchestration/coordinator/dispatch/coordinator-task-dispatch.ts) · [spawnProcess](https://github.com/stablyai/orca/blob/1e4bdf3d3858b5c82b897c7d127a4519555e083d/src/packages/process-host/src/spawn-process.ts) | CLI 的 `ORCHESTRATION_DISPATCH_HANDLER` 和 Worker 委派。默认 launcher 返回 null 可回到原生派生；PTY 另有 `spawnNativeDaemonPty`。 | 一个父节点对应一个封闭子任务。对 server、relay、writer、PTY 和 SDK 做实际派生清点；先验证整棵服务树。 |
| SchedCP · B · [SchedulerManager](https://github.com/eunomia-bpf/schedcp/blob/80ad1250daff7947be449d057c05430bbb515cce/mcp/src/scheduler_manager.rs) | `list_schedulers/get_scheduler` 可查询；构造器初始化 binary extractor；CLI Run 有 sudo 路径。`WorkloadStore.add_history/SystemMonitor.stop_monitoring` 可用于基准对照。 | R3/R4 优先离线导入固定清单、基准及历史。依赖 Tokio、rmcp、process_manager 和调度器资源。生成、加载与替换调度器限于 R5 隔离实验。 |
| AgentSight · B · [ProcessRunner](https://github.com/eunomia-bpf/agentsight/blob/23cb283e46260e5aef9f8dc1d197f4b23d8ca2ed/agentsight-capture/src/runners/process.rs) · [ContentRedactor](https://github.com/eunomia-bpf/agentsight/blob/23cb283e46260e5aef9f8dc1d197f4b23d8ca2ed/ext/analysis/src/analyzers/content_redactor.rs) | `with_seed_pids` 限定调查起点，Event 的 data 接受任意 JSON；`Event::from_json` 是测试 helper。默认 Preview 脱敏只覆盖已知类别。 | 先离线映射进程元数据到 BPF/EventBus 关联上下文，再试限源、限时诊断。持久化前排除正文、凭据和文件内容。原生采集涉及 Rust 1.87、libbpf/bpftool。 |
| ActPlane · C · [admit_delta](https://github.com/eunomia-bpf/ActPlane/blob/3f936985128696cfbcaed49a3c450fd5bdb222e7/bpf/src/capability.rs) · [format_payload](https://github.com/eunomia-bpf/ActPlane/blob/3f936985128696cfbcaed49a3c450fd5bdb222e7/crates/actplane-runtime/src/feedback.rs) | 来源权限、目标和范围检查，拒绝原因与 provenance；doctor 检查活动 LSM。process.bpf.c 涵盖文件、执行、网络和信号 hook。 | 借鉴 Gateway/audit 的可解释拒绝。LSM 单独实验。生产 helper 保持四个动词、程序枚举、加载前 SHA-256 校验、CAP_BPF 与 CAP_PERFMON。 |

**供应链。** trimum 为 GPL-2.0-only。AgentCgroup 根许可为 GPLv2 文本，选读 Python 文件缺少逐文件 SPDX；其余五个上游根许可为 MIT，ActPlane 的 process.bpf.c 单独标注 GPL-2.0 OR BSD-3-Clause。Claude Agent SDK、Cursor SDK 有独立条款。每个拟分发 Linux 产物记录源码和子模块 SHA、制品摘要、SBOM、NOTICE、复制路径、修改、测试和升级方式。逐项许可及产物来源未核清时暂缓分发。

Orca 根应用声明 Node 24 和 17 个直接运行依赖；T3 server 声明 Node ^22.16、^23.11 或 >=24.10 和 50 个直接运行依赖。固定锁文件的运行与可选依赖可达节点分别为 Orca 5 个 workspace importer / 203 个外部快照，T3 为 24 / 330。数字包含平台分支，Linux 安装体积和 RSS 另行测量。

## 3. 跨层契约

内部 RuntimeRequest/RuntimeResult 绑定可信主体、argv、workspace、预算、来源和请求 ID，返回实际授权、沙箱、资源状态、退出原因和关联记录。先覆盖 spawn、stream、cancel、wait；PTY 节点再增加 resize。关联键包括 request_id、run_id、workflow_id、agent_id、tool_call_id，以及上游会话引用、来源和序号。相同请求 ID 更改参数应拒绝；重复投递返回原回执；执行后回执缺失时停止自动重发。

CPU、内存等硬上限取用户、Workflow、Agent、节点和工具预算交集。强制边界不可用时在 exec 前拒绝；soft 标明实际降级。成本超限进入 pending。高风险操作的必要审计无法写入时停止派生，普通遥测失败仅标记观测缺失。上游审批、UID、PID、自报 tool ID 均不足以单独授权。

首个 Provider 的前置条件是可靠的整树治理。只有能由 trimum 可信识别、批准和单独启动的工具才宣称 tool-call 级治理。共享计数无法归因时标记不确定。sched_ext、memcg struct_ops、BPF LSM 各自验收和回退。

## 4. 实施工单

U 编号用于关联研究报告；排期、优先级以 R 编号为准。每次按模块交付。

| 工单与依赖 | 修改范围及交付 | 验收与回退 |
|---|---|---|
| U0 · P0 | 固定六个上游、清单和锁文件；核对 Linux 制品、摘要与许可。冻结 C 的资源基线。 | 能复现 CLI 25/87 和本仓测试；单个制品受阻只阻断该组件分发。 |
| U1 · R1-10a/11，依赖 U0 源码 | 从 resource_controller、agent_manager、sandbox_limits 冻结最小请求/结果、hard/soft、失败分类。与 R1-03/04/08 共享预算上下文。 | 逐字段回归旧调用方。契约可独立合入。 |
| U2 · R1-10b/10c/11/12/15/16，依赖 U1 | 先接 AgentManager、delegation、launcher，再接 Workflow Codex、stdio MCP、CLI/HTTP；沿用 ToolGateway 和单元内 launcher。 | exec 前限额、拒绝零派生、FD/env 白名单、真实后代回收、CLI/HTTP 决策等价，关闭 HTTP 后本地可用。逐入口回退，hard 继续拒绝缺失边界的调用。 |
| U3 · R1-09/P0，依赖 U0 版本与制品 | 隔离目录分别运行 t3 server、orcad，与本地 codex_launcher 对照。先单 Codex，再两个相依 Worker，记录监听、派生、状态、补丁和恢复。 | 分别启动、退出、卸载；真实 Provider 与性能门槛通过后晋级。制品、登录或额度受阻则记录 blocked 并关闭候选。 |
| U4 · R1-11/16、R2-10/11、P1，依赖 U1/U2 资源入口 | resource_controller、agent_launcher、tool_dispatchers 对接受委派 run/agent/tool 叶组、memory.high、swap/pids 和 OOM 差分。hint 只收紧。 | 内部节点与工作进程分离，读回限额，压测并发、取消、异常和重启清理。关闭细粒度后退回经验证的整树 hard。 |
| U5 · R1-09/10，依赖 U2/U3 和 U4 整树验收 | 既有 IPC、codex_launcher、workflow_runtime 只接一个候选。优先 T3；Orca 可按相同门槛晋级。 | 从 trm 验证流式会话、受控工具、批准/拒绝、断连、取消、重启。候选均未通过则保留现行 Codex；撤回时清理在途树、保留未决回执。 |
| U6 · R1-05/06、R2-03/04，依赖 U1；会话桥依赖 U5 | workflow_runtime、event_bus、event_index 对接父运行记录、持久回执和检索，上游会话只存引用。 | 重复、乱序、掉电、回执前崩溃、超出留存期均有确定结果。备份后迁移，验证旧记录可读和关闭事件桥后的恢复。 |
| U7 · R2-01～05/10/11、P2，依赖 U1；真实归属依赖 U2/U4 | system_monitor、bpf_audit、resource_controller 统一单位、时间、来源、缺失原因与关联键。AgentSight 先离线。 | 同一 run 可核对请求、实际限额与采样；验证背压、轮转、PID 重用、丢包、脱敏。移除诊断工具后业务继续。 |
| U8 · R3-01～05、R4-01～06，依赖 U7 | 工作负载分析、Git YAML 策略目录、SchedCP 离线基准。规则输出 class、phase、置信度与证据，低置信度为 unknown。 | 固定数据集可回放；策略记录版本、作者、前提和结果，允许无候选。回退至前一策略版本。 |
| U9 · R5-02/05/06、P3 | 静态检查可先行；加载需隔离机与批准。分别验证 scx_flatcg、memcg_priority、BPF LSM；扩展前完成 bpf_loader 绑定评估。 | 各记类型、激活、权限、最小 attach、负测、卸载；分别恢复原调度器、cgroup 属性和原沙箱。单项失败不阻塞 R1/R2。 |
| U10 · R5-01/03/07、R6-01～05，依赖 U8，内核后端另依赖对应 U9 | Git 策略版本经人工审批、独立验证、有限执行、熔断和效果记录。先走通普通 cgroup，R6 首版只返回建议。 | 演练过期审批、性能退化、执行失败、紧急停止，恢复旧值并读回。自动反馈待 R1/R2/R4 稳定后另行批准。 |

## 5. 统一验收

1. **可信执行**。先跑确定性进程夹具，再跑真实 Provider。覆盖 shell、Codex、stdio MCP、PTY、SDK、Git hooks；以标记文件证明拒绝发生在 exec 前。检查凭据目录、宿主 UDS、user bus、继承 FD、可写 cgroup 文件和 SSH。远程执行默认关闭。
2. **资源与恢复**。临时文件树验证解析，隔离 Linux 验证 cpu.max、memory.max/high、pids.max、swap、io.stat、真实后代及 cgroup.events 清空。直接 cgroup 和 systemd 分别测试真实 OOM、人工终止、读回不一致、重启与失联。
3. **性能**。在同一 2 vCPU/2 GiB 环境测 OS 基线、默认安装空闲、单 Agent、两个并行任务、退出后五种场景。统一输入、Provider、采样方法；分别统计 OS、trimum、上游服务、Agent 的冷启动、首事件、完成和取消时延、PSS/RSS、memory.current/peak、CPU、磁盘、残留进程和监听。先冻结 C 的预算再比较 A/B。
4. **发布与回退**。记录实际复用和退役的模块、升级补丁与重测成本。适配器默认关闭；配置遵循显式参数、环境、配置文件、默认值。升级须重放夹具、验证真实 Provider、演练上一制品和备份恢复；回退保留既有强制边界。
5. **证据分级**。源码审查、mock/临时文件树、真实受委派进程、真实 Provider、隔离内核 attach 分别登记。记录 tested、partial、blocked 或未实现，附环境、命令、限制与结果。执行进展保存在本地 TODO 和 STATUS。
