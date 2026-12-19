# M1 - {{MILESTONE_TITLE}} 阶段设计文档

> Status: DRAFT
> Milestone_ID: M1
> Task_ID: DES-002
> Reviewer: Pending
> Frozen_At: Pending

---

## 1. 阶段业务目标与范围边界

* **In-Scope（本阶段必须交付）**：
  1. （核心功能点 1）
  2. （核心功能点 2）
* **Out-of-Scope（明确延后至下一阶段）**：
  1. （暂不实现的功能点）

---

## 2. 核心数据模型与接口契约冻结清单

* **数据表 / 状态 Schema 定义**：
  ```json
  {
    "example_field": "string"
  }
  ```
* **API 接口签名与错误码约定**：（明确请求路径、参数类型、返回体及异常状态码）

---

## 3. 阶段退出门禁（Exit Criteria）

1. 本阶段所有 `DES-*` 设计任务状态为 `FROZEN`。
2. 本阶段所有 `DEV-*` 开发任务通过四级完成度门禁并合入主干。
3. 本阶段所有自动派生的 `QA-*` 端到端回归测试全部通过，零 Console/Network 报错。

---

## 4. 拆解任务索引表（`S` / `M` 粒度）

| 任务 ID | 池 (`pool`) | 粒度 (`scope`) | 任务标题 | 依赖 (`depends_on`) | 对应 Spec 文档 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `DEV-001` | `dev` | `M` | （示例：实现核心数据接口） | `["DES-002"]` | `docs/tasks/specs/DEV-001-xxx.md` |
| `QA-001` | `qa` | `S` | （自动派生：核心接口 E2E 验收） | `["DEV-001"]` | `docs/tasks/specs/DEV-001-xxx.md` |
