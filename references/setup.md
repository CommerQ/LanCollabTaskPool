## 初始化前先确认

1. 查看当前工作区、主工作树、已有 `docs/tasks/tasks.json` 及项目测试入口。已初始化的项目先执行 `status --summary`，避免重复初始化。
2. 首次初始化由用户配置真实参与者。优先使用用户指定的名单，未指定时读取 `~/.config/lan-collab-task-pool/participants.json`。未配置或为 `null` 时询问“这个项目有哪些实际参与的 IDE 或代理？可填一个或多个名字。多人时由谁复核？PM 自动保留。”只询问未知项，不要求使用特定品牌。不把示例当成实际名单，不为同一代理创建多个身份。每个客户端始终使用自己的登记名。
3. 从仓库与用户意图判断模式、分工和验证命令，只询问无法确认的必要项。核查真实技能可用性，缺少外部技能时与用户确定可验证的 `skill_fallbacks`，不虚报执行。参照[配置示例](../templates/init.example.json)，用实际值执行 `python $pool init --project <项目名> --mode <模式> --config <配置文件>`，或调用 `task_init`。`needs_participants` 时请求选择。已初始化的项目读取 `status --summary`，禁止各代理另建任务池或覆盖名单。
4. 单工具承担设计、研发与开发自检，PM 手动批准。独立 QA 需另一成员。多工具可通过 `reviewer` 指定复核人，默认优先 Codex，否则使用名单首位。两工具分担研发和独立 QA 时，PM 批准 QA。若 `reviewers` 仅有 PM，展示证据，等待用户亲自批准，禁止代理冒用 PM。
5. 返回种子任务 ID，用 `team` 查看项目实际分工（角色成员、各池审批人、派单偏好、合入负责人），按授权范围安排架构师领取。新项目先完成 WBS，创建 M1 设计任务和契约草案。存量项目遵循 [摸底指南](brownfield-migration-guide.md)。
