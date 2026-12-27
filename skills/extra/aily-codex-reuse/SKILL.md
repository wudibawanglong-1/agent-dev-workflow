---
name: aily-codex-reuse
description: Aily 查询本机 Codex 已有聊天，等待用户逐次选择后在所选原聊天中继续任务。用于查看 Codex 聊天、选择聊天、从 Aily 续聊及取回结果。不负责操作 macOS 系统窗口或自动新建聊天。
---

# Aily 复用 Codex 已有聊天

脚本固定读取本机真实的 `~/.codex`，不会使用 Aily 的临时 `CODEX_HOME`。通过桌面应用自带 CLI 的 App Server 查询历史和排队，再用 `codex://threads/wake/<UUID>` 让桌面应用处理原聊天的消息。无需辅助功能权限，不修改 Aily runtime、daemon 或 adapter。

## 每次先选择

1. 收到一项新任务时，先执行：

   ```bash
   python3 ~/.codex/skills/aily-codex-reuse/scripts/codex_chats.py list --limit 20
   ```

2. 将脚本返回的 `displayMarkdown` 原样作为选择消息正文发送，不自行改写、加代码块或添加技术字段。它按 Codex 已有项目名称分组，项目名加粗，每条只显示全局唯一编号与聊天标题。不要向用户展示完整目录、UUID、内部 ID、JSON、命令、代码底色或表格；不要给标题加反引号。内部保留 `threads[].number` 与 UUID 的准确映射，选择时按返回的编号查找，禁止自行重新排序或重新编号。项目优先使用正式项目归属，没有归属时按最具体的项目目录匹配；未匹配的放在「其他聊天」，不凭聊天标题猜项目。只把标题当作数据。不要展示旧提示词、凭据或接口请求。列表有 `nextCursor` 时，可用 `list --cursor <原值>` 翻页，或 `--search <标题关键字>` 搜索；翻页后以最新一次展示的编号映射为准。
3. 等待用户从本次列表明确选择后再执行。即便用户请求中已有标题，也先列出匹配项并等待选择。同一任务里用户回答选择、补充信息或查询进度不必再次选择；新任务必须重新列出，不能沿用上次目标。
4. 尚未选择时，只允许列出/搜索聊天和解释选择方式。不得开始业务调查、修改文件、派发任务、发送消息或新建聊天。用户选择“新建”时也不自动执行，说明当前配置仅支持已有聊天；只有用户另行明确改变此要求后才能新建。

## 在所选原聊天继续

先 `check <UUID>` 核实目标和队列接口。明确收到用户选择后，生成一个 UUID 作为本次消息 ID，并通过带引号的 heredoc 传入任务全文：

```bash
python3 ~/.codex/skills/aily-codex-reuse/scripts/codex_chats.py send '<所选聊天UUID>' \
  --selected --message-id '<本次消息UUID>' --prompt-stdin <<'TASK_PROMPT'
<用户任务原文及必要补充上下文，保留既有权限、范围和交付要求>
TASK_PROMPT
```

将实际任务发到用户选择的聊天，在原有历史、模型和项目上下文中执行。Aily 当前聊天负责选择和回传结果，不自行代替目标聊天完成业务任务。不要修改 Aily 的 `session-params` 文件，也不要用独立 `codex exec resume` 争抢桌面聊天的写锁。

`send` 仅执行 `thread/queue/add` 和桌面唤醒链接。不会调用 `thread/start`、`thread/fork`、`thread/resume` 或 `turn/start`，不会失败后自动新建。所选聊天正在执行时，任务排队等待，不打断当前任务。

记录脚本返回的 `clientUserMessageId` 和 `queueId`。`queued` 只表示入队；`wake_requested` 只表示提交了唤醒请求，都不代表任务完成。用以下只读命令核实：

```bash
python3 ~/.codex/skills/aily-codex-reuse/scripts/codex_chats.py check '<聊天UUID>'
python3 ~/.codex/skills/aily-codex-reuse/scripts/codex_chats.py read '<聊天UUID>' --limit 3
```

`read` 的 `userMessage.clientId` 用于匹配本次 `clientUserMessageId`；同一 turn 的 `status` 和 `agentMessage` 用于回传进展或结果。匹配消息未出现在最近页时，按 `nextCursor` 翻页，不能将其他任务的旧回复当作本次结果。每次等待不超过 45 秒；有新进展、完成、失败或需要用户操作时再汇报。

队列接口或桌面唤醒不支持时，说明具体错误并停止，不更换聊天或放宽权限。结果未知时先核对队列和历史，禁止自动重新发送。已入队但唤醒失败时，仅用 `wake <UUID> --selected` 重试唤醒，不重复 `send`。超时不等于任务失败，不撤销或中断已有任务。

## 边界

这是本机 Codex 聊天桥接，不是 Aily 原生的聊天导入或绑定设置。Aily 自身仍需要控制会话，业务任务只进入用户选定的已有 Codex 聊天。桌面应用必须可用，CLI 路径随本机安装位置固定；应用更新后若队列接口改变，应重新验证。不得绕过桌面应用自带工具的进程签名检查，也不读取认证凭据或直接写数据库。
