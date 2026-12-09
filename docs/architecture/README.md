# Architecture — 详细设计索引

> 本目录按 **Agent Runtime** 与 **System Intelligence** 两条主线组织详细设计。
> 总体架构与模块归属见 `docs/ARCH.md`；路线图见 `docs/ROADMAP.md`。

## 文档

| 文档 | 回答什么 |
|---|---|
| `agent-runtime.md` | Plan Agent、Runtime Kernel、执行模型、资源层次、安全治理、当前模块与 TBD。 |
| [RuntimeKernel 契约](runtime-kernel-contract.md) | R1-10a 冻结的请求/结果公共字段、六入口兼容矩阵与不变式。 |
| [统一资源策略](resource-policy.md) | R1-11 冻结的 `ResourcePolicy`、收紧规则、hard/soft 证据与 R1-11a/b/c 分片。 |
| `system-intelligence.md` | eBPF 观测/执行、工作负载分析、策略仓库、策略引擎、验证、受控控制器、当前实现边界。 |
| `code-reuse.md` | 外部项目复用矩阵、许可证边界、Linux 7.0 前置检查与分阶段落地。 |
| [统一实施计划](unified-reuse-plan.md) | 架构 C 的选型、六个固定上游的复用对象、U0–U10 依赖、验收与回退。 |

## 状态记号

- ✅ **已实现**：代码与测试存在，行为可用。
- 🟡 **部分实现 / 原型**：主体存在，但接口、覆盖或闭环不完整。
- ⚪ **未来设计（TBD）**：只有设计意图，没有可运行实现。
- 🚫 **已废弃 / 不再采用**：历史方案，明确不进入主线。

## 阅读顺序

1. `docs/ARCH.md`：先建立「两大核心 + 一个闭环」的全局认识。
2. `agent-runtime.md`：理解 Agent 如何被规划、调度、隔离、授权与审计。
3. `system-intelligence.md`：理解系统如何被观测、分析、验证与受控调整。
4. `code-reuse.md`：看哪些外部项目直接复用、哪些只作可选工具或设计参考。
5. `docs/ROADMAP.md`：看两条主线如何分阶段落地。

## 维护规则

- 架构裁决写进 `docs/ARCH.md`；实现细节写进对应专题文档。
- 外部代码复用、依赖与许可证边界写进 `code-reuse.md`；其他文档引用，不重复复制矩阵。
- 不把规划写成已实现能力；未定细节标 TBD，不擅自做技术决定。
- 同一事实只保留一个真源，其他文档引用而不是复制。
