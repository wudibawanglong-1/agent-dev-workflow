# 技术栈手册：Web/H5、客户端与全栈多仓（`client-and-fullstack`）

按需加载：覆盖 Web/H5 前端、游戏/应用客户端（Unity/Unreal/Godot/iOS/Android/Desktop）及前后端/客户端-服务端多仓联动交付。

## 1. Web / H5

- **Tail-A / B**：运行类型检查、lint、生产构建（`build_check`）与单测/组件测试（`l1_skill`）；`test_paths` 如 `["**/*.test.*", "**/*.spec.*"]`，非 Java 阶段固定 `--skip-repo-hook`。
- **Tail-C2**：发布预览/测试站点，记录 **Preview URL + 构建资源 hash**（`targets` 中 `deploy` 锚点记 `preview:<hash>`）。
- **Tail-C4**：运行 Playwright / 浏览器 E2E（校验核心流程、接口契约与控制台零未捕获错误）。**重要**：通过 `run_gpt.sh` 委派需调用浏览器 MCP 的任务时，**必须显式传 `--profile none`**（默认 `exec-lean` 会屏蔽重型桌面/浏览器 MCP）并带 `--skip-repo-hook`。

## 2. 游戏 / 应用客户端（Unity / Unreal / Godot / iOS / Android / Desktop）

- **Tail-A / B**：执行静态检查、脚本/工程编译与资源引用完整性校验（防止丢失 prefab/shader/资产引用）；重型工程设 `worktree_strategy: "serial"` 或 `"shared-build-cache"` 避免重复导入缓存。
- **Tail-C2**：产出可测构建包（APK/IPA/桌面包），以构建制品摘要作为交付锚点（`deploy=pkg:<hash>`）；无远程服务部署时配 `release_doc_skill: "none"`。
- **Tail-C4（`human_gate`）**：真机兼容、渲染画面、FPS/发热与手感等人工验收项声明为 `human_gate`（如 `human_gates: ["device_qa"]`、`l2_skill: "human_gate"`）。到达门禁时记为 **`BLOCKED`** 并列明包体位置与验收清单等人工签收，**绝不消耗代码修复配额**；无远程测试环境推进的目标可设 `delivery_exit: "VERIFIED"` 收口。

## 3. 全栈 / 客户端-服务端联动（多仓两级交付）

1. **先冻共享契约**：先锁定 Protobuf / OpenAPI / TypeScript 共享类型与错误码语义（对齐 `impl_ref`），再拆仓编码。
2. **分仓 A/B/C**：各仓按各自 `.agent-flow.json` 并行或按依赖序（后端先就绪、前端/客户端对接）完成 A/B/C，按 `--repo <repo>` 局部合并 `targets` 与 `blocker` 互不覆盖。
3. **交付级联合 E2E**：全部参与仓均就绪后执行跨仓联合 E2E，全部通过才整体落 `TESTING`。
4. **失败归因与最小重跑（最早失效证据原则）**：联合 E2E 失败先定位责任仓，仅热续接/冷接力责任仓 `orchestrator` 修复，并**只从最早失效证据起重新验证受影响仓**——例如仅修前端/客户端时，**严禁重部署未变更的后端服务**，未改仓已有 `verified`/`deploy` 证据继续有效（闭环上限 2 轮）。

## `.agent-flow.json` 紧凑示例

Web / H5：
```json
{
  "stack": "web",
  "profile_doc": "client-and-fullstack.md",
  "build_check": "pnpm typecheck && pnpm lint && pnpm build",
  "test_paths": ["**/*.test.*", "**/*.spec.*"],
  "delivery_exit": "TESTING",
  "adapters": {
    "l1_skill": "pnpm test --run",
    "deploy_test_cmd": "./scripts/deploy-preview.sh",
    "l2_skill": "pnpm exec playwright test --grep @smoke",
    "release_doc_skill": "none"
  }
}
```

游戏 / 应用客户端：
```json
{
  "stack": "client",
  "profile_doc": "client-and-fullstack.md",
  "worktree_strategy": "serial",
  "build_check": "./scripts/ci-compile-and-asset-check.sh",
  "human_gates": ["device_qa"],
  "delivery_exit": "VERIFIED",
  "adapters": {
    "l1_skill": "none",
    "deploy_test_cmd": "./scripts/build-test-pkg.sh",
    "l2_skill": "human_gate",
    "release_doc_skill": "none"
  }
}
```
