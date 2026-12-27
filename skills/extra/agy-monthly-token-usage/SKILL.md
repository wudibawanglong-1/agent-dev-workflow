---
name: agy-monthly-token-usage
description: 统计本机 Antigravity CLI（agy）和桌面版的上月 token 用量，或按指定自然月查询。适用于按月复盘本地模型消耗。
---

运行 `python3 scripts/monthly_usage.py`，脚本路径相对于本 Skill 目录。默认使用 Asia/Singapore 时区和上一个完整自然月。查询指定月份用 `--month YYYY-MM`，用户明确指定其他时区时用 `--timezone IANA时区`。

默认统计两个来源。只查 CLI 或桌面版时分别用 `--source cli` 或 `--source desktop`。`--brain-dir PATH` 只统计指定目录。

脚本只读本机 CLI 的 `~/.gemini/antigravity-cli/brain/` 和桌面版的 `~/.gemini/antigravity/brain/` 下的 `*/.system_generated/logs/transcript.jsonl`，按模型响应的时间归月，并纳入该目录中单独记录的子 Agent 响应。它只输出汇总和覆盖情况。

- 按 sources 分列各端及顶层 usage 合计。合计按会话目录名、步骤索引、响应时间和三项计数匹配跨端副本，报告 duplicates_removed。同端记录保留。
- 目录不存在时说明来源缺失。扫描文件数不等于当月会话数。无记录不能推断用量为零。
- 汇报未缓存输入、缓存读取、输出及含缓存总量。输出计数已包含思考，别再累加一次。
- `usage` 为 null 时，说明该月没有可汇总的 token 记录。部分响应缺计数或日志无法解析时，报告已记录的小计和缺失情况。
- 结果只覆盖这台机器保留的 CLI 和桌面版 transcript。其他设备、网页、其他 IDE、远程运行和已清理的记录可能缺失。账号切换后的本地总数可能跨账号，也不能作为账单或账号额度。
- 不用输入历史、额度百分比、文本长度或文件修改时间推算 token。

CLI 的 transcript 路径见 [状态栏文档](https://antigravity.google/docs/cli/statusline/)。本地响应字段口径见 [agy-token-stats](https://github.com/vikrant82/agy-token-stats)。
