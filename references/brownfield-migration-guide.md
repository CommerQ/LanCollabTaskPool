# 既有项目改造与存量重构指南（Brownfield Migration Guide）

当使用 `--mode brownfield` 初始化既有项目时，所有参与 Agent 必须遵循以下存量安全重构规范：

---

## 一、 强制存量摸底（`DES-AUDIT-001`）

1. **禁止未摸底直接改代码**：`init --mode brownfield` 会自动生成种子任务 `DES-AUDIT-001`。在它未完成并标记为 `Status: FROZEN` 前，严禁向 `dev` 池入池任何业务代码改动任务。
2. **使用 `codegraph` 建立基线**：
   * 领取 `DES-AUDIT-001` 后，使用 `codegraph` 扫描核心入口文件、数据库访问层、鉴权中间件与全局状态管理，导出高层依赖拓扑。
   * 将被 5 个以上模块引用的公共文件登记到 `docs/tasks/milestones/M0-存量架构摸底.md` 的**高危耦合文件清单**中。

---

3. **交接**：没有现成索引时采用已批准的替代方法并留痕，否则先阻塞。每个 DEV 任务的 depends_on 必须包含 DES-AUDIT-001 及对应的阶段设计任务。不得只引用已冻结的文件路径。

## 二、 绞杀者模式（Strangler Fig）渐进替换

1. **新增隔离、渐进切换**：重构旧模块时，优先新建独立模块（如 `v2/` 或独立服务类）并通过适配层兼容旧接口，避免直接在几千行的旧文件中做破坏性大手术。
2. **存量回归防线**：在 `tasks.json -> completeness_gate.verify_commands_by_preset` 中，将旧系统的核心冒烟测试或 Playwright 回归用例加入验证命令，确保新改动不破坏存量核心链路。
