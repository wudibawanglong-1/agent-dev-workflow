# 技术栈手册：游戏服务端（Go / C++，`game-server`）

按需加载：适用于高并发状态服、战斗/房间/匹配服等 Go 或 C++ 游戏服务端，重点覆盖并发竞态、协议兼容、重编译缓存与长稳内存验证。

## 1. Go 游戏服务端

- **Tail-A（`build_check` 与代码终审）**：必跑 `go test -race ./...` 与静态检查（如 `golangci-lint run`）；涉及房间/匹配/状态机并发改动时禁跳过 `-race`；`test_paths` 可设为 `["**/*_test.go"]`（非 Java 校验阶段传 `--skip-repo-hook`）。
- **Tail-B（本地深度验证 `l1_skill`）**：覆盖协议/wire 兼容性测试（Protobuf/二进制帧向后兼容、未知字段与边界包体校验）、核心状态机单测与本地单机多协程并发压测。
- **Tail-C（交付与联机验收 `l2_skill`）**：C2 发布至测试服并核验进程镜像/commit SHA 与健康探针；C4 运行并发机器人压测、断线重连与协议回归（验证错误率、P99 帧/RPC 延迟、无 panic 与 goroutine 泄漏）；命中服务端缺陷按 C5 有界回流 `orchestrator`（优先热续接，最多 2 轮）。

## 2. C++ 游戏服务端

- **构建与隔离策略（`worktree_strategy`）**：重型 C++ 仓默认禁用每批次冷建独立构建目录（避免动辄 10 分钟冷编译）；在 `.agent-flow.json` 中显式设 `"shared-build-cache"`（复用 `ccache`/`sccache` 与预热依赖）或 `"serial"`（单工作区串行复用 `build/`，严禁并发写同一构建目录）。
- **Tail-A / B（`build_check` + 本地验证 `l1_skill`）**：CMake 增量构建 + CTest 单测，并在 Sanitizer 构建配置下运行 **ASan/UBSan**（`-fsanitize=address,undefined`）抓越界、UAF、空指针与未定义行为；附协议 wire 兼容测试，任何 crash / sanitizer 告警即 `FAIL`。
- **Tail-C（交付与长稳验收 `l2_skill`）**：C2 部署带符号/监控探针的测试服并核验运行版本 SHA；C4 执行机器人并发验证与**内存/长稳浸泡检查（soak）**（核验 RSS/堆增长趋势、tick 耗时抖动与零 core dump）；若无远程测试环境则设 `delivery_exit: "VERIFIED"`，本地门禁全过即收口。

## `.agent-flow.json` 紧凑示例

Go 游戏服：
```json
{
  "stack": "go-game-server",
  "profile_doc": "game-server.md",
  "worktree_strategy": "ephemeral",
  "build_check": "go test -race ./... && golangci-lint run",
  "test_paths": ["**/*_test.go"],
  "delivery_exit": "TESTING",
  "adapters": {
    "l1_skill": "go test -race -tags=wire ./proto/... ./internal/...",
    "deploy_test_cmd": "./scripts/deploy-test.sh",
    "l2_skill": "./scripts/bot-load-verify.sh --env test",
    "release_doc_skill": "none"
  }
}
```

C++ 游戏服：
```json
{
  "stack": "cpp-game-server",
  "profile_doc": "game-server.md",
  "worktree_strategy": "shared-build-cache",
  "build_check": "cmake --build build-asan -j && ctest --test-dir build-asan --output-on-failure",
  "test_paths": ["tests/**"],
  "delivery_exit": "TESTING",
  "adapters": {
    "l1_skill": "ctest --test-dir build-asan -L '^(wire|concurrency)$' --no-tests=error --output-on-failure",
    "deploy_test_cmd": "./scripts/deploy-cpp-test.sh",
    "l2_skill": "./scripts/soak-and-bot-verify.sh --env test --duration 15m",
    "release_doc_skill": "none"
  }
}
```
