## 飞书文档

- 读写飞书文档（含 wiki）优先用 `lark-cli`，CLI 不支持时再用浏览器。

## 日志规范

以下外部调用必须在调用前后各打一条日志：
- 数据库调用
- Feign 调用
- RPC / HTTP 远程调用
- Redis 操作

日志格式要求：
- 消息以 `ClassName.methodName` 开头。
- 调用前：`log.info("XxxServiceImpl.method 操作描述，参数：{}", xxx);`
- 调用后：`log.info("XxxServiceImpl.method 操作描述，结果：{}", xxx);`

## Commit 规范

- 格式：`<type>: <描述> -<需求ID>`（无对应需求的纯技术改动可不带）。
- 提交前优先从当前分支名或对话上下文提取需求 ID；若均未提供且属于业务 `feat`/`fix` 改动，先向用户确认需求 ID 再提交。
- 每次改完一个 bug 或完成一个完整任务后，主动进行 commit、push。

## 工程决策

- 方案设计、排错修复与 Review 裁决时，默认按 **第一性原理 + 工程 ROI**：先回本质治本，不迁就旧代码/旧测试塞脏兼容或过度防御，也不借机扩范围或造多余抽象。
