# agent-dev-workflow & dev-flywheel

个人 AI 开发工具流统一版本仓与自动化评测/自我改进飞轮（**轻 Harness、重模型、0-Token 取证前置、全 PR 审批与对称防钟摆 Watch**）。

## 仓库拓扑

- `skills/core/`：核心开发工具流技能（`evaluate: true`，纳入飞轮日/周扫）+ `skill-retro`
- `skills/extra/`：其他个人自研技能（`evaluate: false`，仅享受 Git 版本管理与白名单映射）
- `tools/review-loop/`：`review-loop` Python 实现
- `rules/`：`shared.md` + `gemini.md` + `codex.md`（由 `install.py` 合成到两端 `AGENTS.md`，私密规范放在 `~/.config/dev-flywheel/rules/*.local.md`）
- `flywheel/`：纯 Python 3 标准库飞轮核心（`config` / `state` / `scan` / `evaluate` / `gitops` / `notify` / `watch` / `privacy` / `cli`）
- `manifest.json` & `install.py`：声明式白名单软链安装、规则合成与 `doctor` 体检

## 常用命令

```bash
# 环境体检与安装
python3 ~/agent-dev-workflow/install.py --doctor
dev-flywheel doctor

# 0-Token 增量扫描与紧凑档案（替代 50 步手写脚本）
dev-flywheel scan --days 21
dev-flywheel dossier --refresh --last 3
dev-flywheel dossier --workflow <需求ID或分支>
dev-flywheel dirty

# 飞轮调度与 PR/同步/回滚
dev-flywheel tick --mode daily --dry-run
dev-flywheel tick --mode weekly --deliver
dev-flywheel sync
dev-flywheel show FW-0001
dev-flywheel revert FW-0001

# 飞书私聊卡片自检 & 安装 launchd 定时任务
dev-flywheel notify-test --deliver
dev-flywheel install-launchd --load
```

## 安全与防坑红线

1. **三道隐私门禁**（`pre-commit` / `commit-msg` / `pre-push`）：阻断 Webhook、群/用户/应用 ID、飞书文档链接、密钥、原始会话 UUID 与本机绝对路径入库。
2. **物理 Anti-Self-Loop**：评估器强制独立 `CODEX_HOME` + `--sandbox read-only --ephemeral` + 独立 telemetry + 启动前登记 `origin=evaluation`。
3. **保护 Mode B 顺手改**：后台同步仅在工作区完全干净时执行 `git merge --ff-only --no-overwrite-ignore`，绝不执行 `reset --hard` / `stash` / `pull --rebase`。
4. **飞书私聊强隔离**：代码硬编码 `lark-cli --as bot --user-id <本人>`，不接 `--chat-id`，绝不回退 `--as user` 或污染业务群。
