# 角色权限扩展与自定义分池配置手册（Role Extension Guide）

`LanCollabTaskPool` 采用 **“角色即命令权限集合（ACL）”** 设计，可在主仓库配置角色和任务池。新增池的自动派生、里程碑分项和专属门禁需要另行扩展。配置文件为 `.lan-collab/state/tasks.json`。

---

## 一、 新增角色步骤（示例：引入 `security` 安全审计员）

1. **在 `roles` 中注册角色**：
   ```json
   "security": {
     "names": ["Sec-Agent"],
     "parallel": true,
     "pools": ["sec"],
     "commands": ["status", "claim", "release", "submit", "done", "reject", "block"],
     "can_merge_shared": false
   }
   ```
2. **在 `pools` 中声明专属任务池（可选）**：
   ```json
   "sec": {
     "prefix": "SEC-",
     "isolation": "git_worktree",
     "description": "合规规范检查任务池"
   }
   ```
3. **在 `skill_presets` 中绑定专用技能与证据要求**：
   ```json
   "security_audit": {
     "plan": ["superpowers"],
     "analyze": ["codegraph"],
     "implement": ["codegraph"],
     "verify": ["playwright"],
     "review": ["superpowers"],
     "required_evidence_keys": ["impact_analysis", "audit_report_path"]
   }
   ```

---

4. 使用独立工作树的预设必须在 completeness_gate.verify_commands_by_preset 注册实际项目验证命令，例如给 security_audit 配置适用于项目的合规检查。自定义角色仍需用独立人员进行复核。

## 二、 权限设计黄金法则

* **串行角色（`parallel: false`）**：parallel 仅用于约定协作分工，引擎按状态文件加锁。全项目建议仅保留 `reviewer` 与 `product` 为串行，并仅授予 `reviewer` 唯一的 `"can_merge_shared": true` 权限，避免多分支合入主干时发生公共文件冲突。
* **分池闭环**：若某个新角色（如 `qa` 或 `security`）需要独立验收自己池子里的任务，将其自己的池名加入 `pools` 并授予 `done` 与 `reject` 命令即可，避免所有验收都积压在总评审者处。
