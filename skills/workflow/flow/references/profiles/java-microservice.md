# 技术栈手册：Java 微服务（`java-microservice`）

按需加载：仅当仓库为 Java 微服务栈（或未配置 `.agent-flow.json` / `repo_profiles` 走默认后端回退）时读取，完整承接既有 Tail-A/B/C 运维与验收纪律，零回归。

## Tail-A / B：L0 门禁、用例与 L1 容器集成验证

1. **L0 构测与 Hook 纪律**：编改 Java 源码/单测时保留仓级质量 Hook（Checkstyle / ArchUnit / 构测）；非 Java 编改阶段（文档、用例、只读核查、L1/L2 脚本）固定传 `--skip-repo-hook`（兼容旧别名 `--skip-java-hook`）。仅改 `src/test/**` 可跳过全量 `review-loop`，但仍须过质量门禁与已 push `feature_sha`。
2. **结果 SSOT 与并发底线**：Surefire XML / JSONL 为测试结果唯一事实源；**同工作目录禁并行多个 `mvn`，共享测试容器跨 worktree 必须串行**。
3. **文档与用例并发**：先调 `flow_feishu.py find-child <workspace_url> "<title>"` 查重复用（本地 `matrix.md` 缺失但飞书用例已存在时先 `docs +fetch` 回拉还原），并发派发 `release_doc_skill`（实证阻塞上线项置顶汇报并写 `--add-release-blocker`）与 `qa_cases_skill`（默认 `$gen-test-case`，固定 `--skip-repo-hook`，纯数字 `TC-<digits>`）。首次校验通过后固化只读非易失基线 `~/.local/state/agent-flow/baselines/<deliverable_id>/matrix.baseline.md` 防删行/降级。
4. **L1 真容器集成测试**：基于 `context-pack.md`（若配 `context_pack_cmd` 先生成）与 `matrix.md` 在干净工作区或隔离 worktree 跑 `l1_skill`（实证事务回滚、索引、MQ 等）。若未映射用例缺口补齐修改了测试代码，须重跑构测并 commit/push 刷新 `--feature-sha <sha> --verified-sha "" --deploy-sha ""` 且重跑 0-Token `context-pack`；通过后写 `patch --repo <repo> --verified-sha <sha>`。

## Tail-C：Test Prep → 自动部署 → L2 终验与有界回流

已通过步骤按外部证据（`deploy_sha` / `rollout.json` / 最新有效 `verdict`）幂等短路：

1. **C1｜Test Prep**：若《上线文档（test）》含发版前可执行项，派 `/gpt --skip-repo-hook`（硬锁 `env=test`）先只读核对并幂等跳过已存在项，自动执行 `test` Nacos 新增/修改（如关态预置）与 `test` Mongo/MySQL 建索引及幂等 DML。**硬停红线**：遇删库/删表/删索引/全量清数据、任何未授权 `prod` 变更或无自动化权限的外部网关控制台，立即 `FUSE`/`BLOCKED` 停机落账。
2. **C2｜Deploy（`glab-mr` + 滚动等待）**：调 `deploy_test_cmd submit --provider glab-mr`（合并前自动快照目标服务当前容器镜像 tag `baseline_tags`、推送特性分支至 `gitlab` remote、创建/复用并带 `--sha <feature_sha>` 自动合入 `feature -> test` MR 触发构建，**严禁将 `test` 反向合回特性分支**）；再调 `wait-rollout --submission-id <id> --out <rollout.json>` 轮询直到全部目标服务切换新 tag、旧 Pod 全退、在线 Pod 全 Ready 单版本无混跑且启动日志命中，落盘 `rollout.json` 并刷 `patch --repo <repo> --deploy-sha <deploy_sha>`。`glab` 401、MR 冲突或滚动超时立即 `BLOCKED` 停机，不消耗修复配额。
3. **C3｜Post-Deploy（按需）**：若《上线文档（test）》含旧副本全退后的配置热更（如 `enabled: true`），在 `wait-rollout` 通过后派 `/gpt --skip-repo-hook` 热更并回读校验。
4. **C4｜Live Verify（L2 黑盒终验与门禁）**：跑 0-Token `preflight_cmd` → 派 `/gpt --skip-repo-hook` 跑 `l2_skill` 黑盒终验 → 调终审门禁 `verdict`（必传 `--deploy-state <rollout.json>`、`--leak-scan <report.md>`，存在非易失 `matrix.baseline.md` 时必传 `--baseline-matrix`，联动 `matrix_report_cmd --require-pass`）。退出码 `0`、`UNKNOWN == 0` 且无基线降级/删行即回报 `PASS`，由外层统一落账 `TESTING`（多仓须全部仓就绪且联合 E2E 通过后整体落账）。
5. **C5｜Bounded Return（最多 2 轮，跨续跑累计计数）**：仅 L2 脚本/数据问题在 L2 内自修重跑；疑似服务端代码 Bug 时优先热续接上一次干净退出的 `orchestrator` 会话（`FLOW_STAGE="l2-fix"`，`run_agy.sh --conversation <last_orch_id> --model gemini-4-carbon-high --mode accept-edits --out-dir "<orch_dir>/relays/<relay_id>"`；无可用会话或触换窗压力时同 `<orch_dir>` 用 `gemini-4-carbon-high` 冷接力），传入 `verdict.json`、`l2-verify-report.md` 与失败 `TC-*` 做三路裁决：
   - **真服务端 Bug**：隔离 worktree `/agy` 修复 → 独立 `/gpt` 复审 → `worktree.sh land` → L0 构测与受影响 L1 → commit/push → 刷新 `--feature-sha <sha> --verified-sha <sha> --deploy-sha ""` 后自动回 **C2** 重合 `test`、等新 rollout 并复验 L2（最多 **2 轮**，超限即 `FUSE`；免重跑全量 `review-loop`）；
   - **`NO_CODE_CHANGE`**：确认为脚本/环境/脏数据误报，不改代码不重部署，带证据退回 C4 改脚本重跑；
   - **`FUSE`**：触及已封板契约/范围冲突，立即停机交人工拍板。

## `.agent-flow.json` 示例（可选）

> 已配置全局 `feishu.json` `adapters` 的既有 Java 仓库**无需新增本文件**（3 层解析自动 100% 向后兼容）。仅多仓混栈或单仓覆写时按需声明：

```json
{
  "stack": "java-microservice",
  "profile_doc": "java-microservice.md",
  "worktree_strategy": "ephemeral",
  "build_check": "mvn -pl <module> -am test-compile",
  "test_paths": ["src/test/**"],
  "delivery_exit": "TESTING",
  "adapters": {
    "deploy_test_cmd": "<deploy-test-cli>",
    "preflight_cmd": "<preflight-cli>",
    "l1_skill": "<l1-skill>",
    "l2_skill": "<l2-skill>"
  }
}
```
