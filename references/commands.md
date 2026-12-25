## 入口速查

| CLI 子命令 | MCP 工具 |
|---|---|
| `baseline scan` / `baseline reconcile` | `task_takeover` 传 scan 或 reconcile，详见[接管流程](takeover.md) |
| `migrate plan` / `migrate apply` | `task_takeover` 传 plan 或 apply |
| `init --project <项目> --participants Cursor` | `task_init` |
| `status --human` | `task_status` 传 `human=true`，给用户看的阶段结论 |
| `status --batch --actor <本人>` | `task_status` 传 `batch=true`，默认最多 5 条 |
| `status --actor <本人> --watch` | `task_status` 传 `watch=true` 和 `actor`，返回 `continue`、`waiting` 或 `blocked`。编排者无续做时 `ready` 含 `add_batch`。未合入的待审研发/QA 给出 `merge` |
| `wait --actor <本人> --for <ID> --until settled` | `task_wait` |
| `wait --actor <本人> --clear` | `task_wait` 传 `clear=true`，用户决定后清除等待 |
| `add-batch --actor <编排者> --file <任务数组.json>` | `task_add_batch` |
| `claim-next --actor <本人> [--limit 5]` | `task_claim_next`，默认最多 5 项 |
| `status --summary` | `task_status` 传 `summary=true` |
| `list --milestone M1 --pool dev` | `task_list` 可传 `milestone_id`、`pool`、`limit`、`offset`、`include_done`。默认 20 条 |
| `show <ID> [--brief]` / `tree <ID>` | `task_show` 传 `task_id`，可选 `brief=true`；`task_tree` 传 `task_id` |
| `status --milestone M1` | `task_status` |
| `status --verify-project` | `task_status` 传 `verify_project=true` |
| `status --next --actor <本人> --pool dev` | `task_status` 传 `recommend=true`，可选 `actor`、`pool`、`limit`。默认 5 条，只返回建议 |
| `status --actor <本人>` / `status --pool dev` | 未加 `--watch` 的 `--actor` 或 `--pool` 走推荐页，默认 5 条 |
| `team` | `task_team`（只读，回显实际分工 JSON） |
| `split <ID> --actor <成员> --file <子任务数组.json>` | `task_split` 传 `children` 数组 |
| `add --actor <成员> --file <任务.json>` | `task_add` |
| `triage <ID> --actor <成员> --depends-on DES-002` | `task_triage` |
| `approve --actor <复核人> --notes <结论>` | `task_approve`，仅处理遗留的 `proposed` 任务 |
| `claim <ID> --actor <成员>` | `task_claim` |
| `renew <ID> --actor <成员>` | `task_renew` |
| `release <ID> --actor <成员>` | `task_release` |
| `reclaim --actor <评审人>` | `task_reclaim_expired` |
| `block <ID> --actor <成员> --reason <原因>` | `task_block` |
| `unblock <ID> --actor <成员> --note <处理结果>` | `task_unblock` |
| `submit <ID> --actor <成员> --evidence .lan-collab/evidence/<ID>.json` | `task_submit` |
| `done <ID> --actor <复核人> --notes <结论>` | `task_done` |
| `reject <ID> --actor <复核人> --reason <原因>` | `task_reject` |

MCP 应传入 repo_path，非默认工作树可使用 worktree_dir。CLI 的全局 `--repo` 放在子命令之前，自定义工作树在 `submit` 后指定 `--worktree`。配置、版本和迁移见 [设计文档](../docs/design/design.md)。
