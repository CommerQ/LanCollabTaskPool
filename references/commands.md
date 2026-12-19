## 入口速查

| CLI 子命令 | MCP 工具 |
|---|---|
| `baseline scan` / `baseline reconcile` | `task_takeover` 传 scan 或 reconcile，详见[接管流程](takeover.md) |
| `migrate plan` / `migrate apply` | `task_takeover` 传 plan 或 apply |
| `init --project <项目> --participants Cursor` | `task_init` |
| `status --summary` | `task_status` 传 `summary=true` |
| `list --milestone M1 --pool dev` | `task_list` 可传 `milestone_id`、`pool`、`limit`、`offset`、`include_done` |
| `show <ID>` / `tree <ID>` | `task_show` / `task_tree` 传 `task_id` |
| `status --milestone M1` | `task_status` |
| `status --verify-project` | `task_status` 传 `verify_project=true` |
| `status --next --actor <本人> --pool dev` | `task_status` 传 `recommend=true`，可选 `actor`、`pool`、`limit`（只返回建议，不执行验收） |
| `team` | `task_team`（只读，回显实际分工 JSON） |
| `split <ID> --actor <成员> --file <子任务数组.json>` | `task_split` 传 `children` 数组 |
| `add --actor <成员> --file <任务.json>` | `task_add` |
| `triage <ID> --actor <成员> --depends-on DES-002` | `task_triage` |
| `claim <ID> --actor <成员>` | `task_claim` |
| `release <ID> --actor <成员>` | `task_release` |
| `reclaim --actor <评审人>` | `task_reclaim_expired` |
| `block <ID> --actor <成员> --reason <原因>` | `task_block` |
| `unblock <ID> --actor <成员> --note <处理结果>` | `task_unblock` |
| `submit <ID> --actor <成员> --evidence docs/tasks/evidence/<ID>.json` | `task_submit` |
| `done <ID> --actor <复核人> --notes <结论>` | `task_done` |
| `reject <ID> --actor <复核人> --reason <原因>` | `task_reject` |

MCP 应传入 repo_path，非默认工作树可使用 worktree_dir。CLI 的全局 `--repo` 放在子命令之前，自定义工作树在 `submit` 后指定 `--worktree`。配置、版本和迁移见 [设计文档](../docs/design/design.md)。
