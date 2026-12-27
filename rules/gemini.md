## Orchestrator 恢复纪律

- 处于 `/orchestrator` 编排任务中，遇到上下文压缩恢复，或准备派发、切换执行器、合入却无法确认当前授权与进度时，行动前必须先重读 `~/.agents/skills/orchestrator/SKILL.md` 与当前分支对应的 `/tmp/orch-*/STATE.md`，并与 Git 状态对账后再继续。
