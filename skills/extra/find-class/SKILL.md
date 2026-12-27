---
name: find-class
description: "按功能描述查找入口类（Controller、Feign、XXL-Job、@Scheduled、RabbitMQ/Kafka 监听），返回类名、路由、文件路径和行号；用户问“某某功能的 controller/job/消费者在哪”“找某个回调/接口”时使用。"
metadata:
  author: zsy
  version: '1.0.0'
---

# 入口类查找

用脚本对入口类索引做正则检索，不要自己用 Grep/Glob 在仓库里满处搜。索引覆盖：HTTP 接口、Feign、`@XxlJob`、`@Scheduled`、`@RabbitListener`、`@KafkaListener`。不含 Service、Mapper、Entity。

## 用法

在目标仓库（或其 worktree）内执行：

```bash
python3 ~/.codex/skills/find-class/scripts/find_class.py '<词1>' '<词2>' ...
```

- 多个参数之间是 AND，每个参数是不区分大小写的正则。
- 同一概念的中英文说法用 `|` 合并，因为索引里中英文混杂。把用户的话先拆成"对象"和"动作"两组词，每组扩展同义词：
  - 微信回调 → `'wx|wechat|weixin|微信' 'notify|callback|advise|回调|通知'`
  - 提现定时任务 → `'withdraw|提现' 'job|schedule|定时'`
  - 银豆消费者 → `'xpay|银豆|coin' 'consumer|MQ'`
- 可检索字段：类名、类描述（Javadoc 或 Swagger）、HTTP 方法、路由、方法名、方法描述、文件路径。
- `kind` 取值：`HTTP`、`FEIGN`、`JOB`、`SCHED`、`MQ-RABBIT`、`MQ-KAFKA`。要限定类型就把它当关键词，例如 `'JOB'`、`'MQ-'`。
- 命中太多时加关键词收窄，不要加 `-n`。`-n` 控制最多显示几个类（默认 10），`--per` 控制每个类显示几条入口（默认 6）。

其他命令：

```bash
python3 ~/.codex/skills/find-class/scripts/find_class.py --stats     # 索引位置与条目数
python3 ~/.codex/skills/find-class/scripts/find_class.py --rebuild   # 强制重建
```

索引按仓库根目录分别缓存在 `~/.codex/skills/find-class/cache/`。HEAD 或未提交的 `.java` 改动变化时，下次调用自动重建，约 1.5 秒，无需手动处理。

## 回答方式

- 直接给出类名、`文件路径:行号`、路由和一句功能说明，不要再读源码来"确认"，除非用户要看实现。
- 结果为空：放宽关键词，减少词数，补同义词；仍为空就说明索引里没有，再退回 Grep。
- 同名类出现在多个模块时（例如不同模块都有 `UnionPayController`），把各个路径都列出并标出所在模块，由用户判断。
- 索引的描述来自代码里的 Javadoc/Swagger。描述为空的类只能靠类名和路由命中，这类类可以提醒用户补注释。

## 已知局限

- 只识别注解形式的入口。通过 `implements`/接口、XML 配置或动态注册的入口不在索引内。
- 被注释掉的注解会被忽略，不会入索引。
- 路由只拼接类级和方法级的字符串字面量。用常量引用的路径会原样显示常量表达式。
