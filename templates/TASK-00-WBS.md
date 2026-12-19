# 项目总体架构与 WBS 里程碑全景规划（`TASK-00-WBS`）

> **Project**: {{PROJECT_NAME}}  
> **Owner**: `设计负责人` / `PM`  
> Status: DRAFT
> Reviewer: Pending
> Frozen_At: Pending

---

## 1. 系统总体架构与技术栈约定

* **核心技术栈**：（在此填写前端、后端、数据库、测试框架约定）
* **目录与模块边界**：（在此绘制系统模块拓扑图或说明核心分层）

```mermaid
flowchart TD
    Client["前端交互层"] --> API["网关 / API 接口层"]
    API --> Domain["核心业务逻辑层"]
    Domain --> Storage["数据持久化层"]
```

---

## 2. 里程碑阶段规划表

| Milestone ID | 阶段名称 | 阶段设计文档 | 关联设计任务 (`DES-*`) | 核心退出门禁（Exit Criteria） | 状态 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `M0` | 存量架构摸底 *(仅改造项目)* | `docs/tasks/milestones/M0-存量架构摸底.md` | `DES-AUDIT-001` | 存量调用链与高危文件基线已冻结 | `DRAFT` |
| `M1` | 核心闭环 | `docs/tasks/milestones/M1-核心闭环.md` | `DES-002` | 核心主流程端到端跑通，Playwright 零报错 | `DRAFT` |
| `M2` | 多端联调与扩展 | `docs/tasks/milestones/M2-多端联调.md` | `DES-003` | 全量接口联调通过，异常边界覆盖率达标 | `DRAFT` |

---

## 3. 跨模块依赖与并行冲突预警矩阵

| 公共高危文件 / 模块 | 所属层级 | 冲突风险说明 | 协调规则 |
| :--- | :--- | :--- | :--- |
| `package.json` / `pyproject.toml` | 依赖配置 | 多分支增删依赖易触发锁文件冲突 | 仅由 `reviewer` 在串行合入阶段统一更新锁文件 |
| 全局路由 / 共享状态定义 | 核心骨架 | 并行修改易覆盖彼此注册项 | 拆解任务时在 `files_likely_touched` 显式声明预警 |
