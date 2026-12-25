<!-- BEGIN LANCOLLABTASKPOOL RULES -->
## LanCollabTaskPool 协作规范

- 开始任务后先用 `team` 确认本人角色，再用 `status --actor <本人> --watch` 看现在该继续、等待还是询问用户。取下一项时打开 `docs/queue/` 里对应说明，或执行 `claim-next`。查单项用 `show <ID> --brief`。账本在 `.lan-collab/`，不要手改。
- 编排者用 `add-batch` 连续入池，即使还有可领取任务也先补队列。执行者用 `claim-next` 连续领取。记录领取返回的 `lease_id`，做到一半可以 `renew`。用户决定后用 `wait --clear`。未合入的待审项先合入再 `done`。
- 架构师可直接把设计、研发和测试任务写入待领取队列。上游交审后研发下游即可执行；测试下游仍要等开发完成并合入。复核只拦合入和阶段关闭。写代码的人不能验收自己的改动。
- 研发和 QA 使用仓库内 `.worktrees/`。提交前保留工作树干净，测试缓存不阻止提交。由另一名有权限的成员复核，研发和 QA 在合入被审查提交后再 `done`。
<!-- END LANCOLLABTASKPOOL RULES -->
