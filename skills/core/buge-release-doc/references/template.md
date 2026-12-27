# 最简上线文档模板

严格遵守以下骨架与风格：**无废话、线性顺序不互跳、代码块全部复制即执行**。**不涉及的章节或子节整段删掉**，禁止保留空节或写“无”。

## 模板骨架

````markdown
# <简短标题> 上线文档（生产）

<!-- 顶部提示最多 3 行，无则删对应行 -->
> **已核准无需操作（YYYY-MM-DD）**：`<mongo_db>`（Mongo 4.0.28）；`xxx` 索引已存在且命中 IXSCAN；存量重复 0 条。
> **人工核对**：生产 Nacos 实际 Data ID 与签名密钥（无只读入口）。
> **注意**：发版前停用 XXL `<JOB_ID_A>`；合入前注释模拟接口。[上线文档（test）](<子文档URL>)

## 1. 发版分支与服务

- **分支**：`feature/<name>-<需求ID>`（`<repo-a>`、`<repo-b>`、`<repo-web>`）
- **发版顺序**（同序号并行，只列部署应用，不列纯二方依赖包）：
  1. `<svc-a>`
  2. `<svc-b>`（旧 Pod 100% 退出后再执行第 3 节）
  3. `<svc-c>`、`<static-web>`

## 2. 发版前执行

<!-- 全部自包含、可直接粘贴进 DMS / DataGrip / Nacos；无变更子节直接删 -->

### 2.1 数据处理

`<mongo_db>`（实查 2 条待清理，先执行再建唯一索引）

```javascript
db.order_main.updateOne(
  { _id: NumberLong("10001"), version: 3 },
  { $set: { memberIds: [], version: 4 } }
);
db.wallet_expense_record.deleteOne({
  _id: ObjectId("000000000000000000000001"),
  businessId: "1000000000000000000000000000001",
  userId: NumberLong("1000001")
});
```

### 2.2 Mongo

`<mongo_db>`（`order_ledger` 约 12w，`order_main` 约 193w）

```javascript
// 新集合幂等创建（若已存在可跳过）
if (!db.getCollectionNames().includes("order_domain_outbox")) {
  db.createCollection("order_domain_outbox");
}

// 建索引（同名异定义先 dropIndex 再建）
db.order_main.createIndex(
  { memberIds: 1, isDeleted: 1, createTime: -1, _id: -1 },
  { name: "idx_order_member_create_time", background: true }
);
db.order_ledger.createIndex(
  { "payees.payeeUserId": 1, "payees.lineStatus": 1 },
  { name: "idx_ledger_payee_user_line_status", background: true, partialFilterExpression: { isDeleted: NumberInt(2) } }
);

// 核验
db.order_main.getIndexes();
db.order_ledger.getIndexes();
```

### 2.3 MySQL

`<mysql_db>`

```sql
CREATE TABLE IF NOT EXISTS <mysql_db>.user_withdraw_freeze (
  id BIGINT NOT NULL AUTO_INCREMENT COMMENT '主键ID',
  user_id BIGINT NOT NULL COMMENT '用户ID',
  PRIMARY KEY (id),
  UNIQUE KEY uk_user_id (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='用户提现冻结表';
```

### 2.4 菜单与权限

`<mysql_db>`（已实查无 ID 冲突）

```sql
-- 直接可执行的菜单与角色授权 SQL
```

### 2.5 Nacos（发版前）

`<svc-c>.yaml`（合并到已有 `custom.app:` 下，勿重复新增顶级键）

```yaml
custom:
  app:
    afterSalePreviewUrl: "<订单服务前缀>/plat/afterSale/v1/preview"
    afterSaleSealPayoutUrl: "<订单服务前缀>/plat/afterSale/v1/seal-payout"
    whitelistCallerId: "<与订单侧 callers 对应>"
    whitelistSecret: "<人工填写：与订单侧一致>"
    firstApproveSecret: "<人工填写：初审独立密钥>"
    secondApproveSecret: "<人工填写：复审独立密钥，不可与初审或系统密钥相同>"
```

`<svc-b>.yaml`（Group：`<GROUP>`，合并到已有 `order:` 下）

```yaml
order:
  domain-events:
    publish-enabled: false
```

## 3. 发版后执行（旧 Pod 100% 退出后）

### 3.1 Nacos 切流

`<svc-b>.yaml`

```yaml
order:
  domain-events:
    publish-enabled: true
```

### 3.2 定时任务（XXL-Job）

| 动作与时机 | 任务ID | 执行器 | JobHandler | Cron | 参数 | 阻塞策略 |
|-|-|-|-|-|-|-|
| 发版后新建启动 | 新建 | `<svc-b>` | `orderCompensationJob` | `0 0/5 * * * ?` | `V1` | `SERIAL_EXECUTION` |
| 发版后新建启动 | 新建 | `<svc-b>` | `ledgerReconcileJob` | `0 0 4 * * ?` | 留空 | `DISCARD_LATER` |
| 发版后恢复 | `<JOB_ID_A>` | `<svc-b>` | 原任务 | 原配置 | 恢复原参数 | 原配置 |
| 保持停用 | `<JOB_ID_B>` | `<svc-b>` | 原任务 | — | — | — |

### 3.3 废弃清理 / 外部配置

- 外部回调地址切为线上地址

`<mongo_db>`

```javascript
// 废弃表，旧 Pod 全退后删除
db.getCollection("legacy_pay_notify_record").drop();
```

## 4. 回滚红线

<!-- 仅存在不可逆操作或禁回拨项时写 1~3 条短句；常规回滚整节删 -->
- `<JOB_ID_A>` 共用多个子任务，禁止直接清空参数。
- 切流 `publish-enabled: true` 后严禁回拨 `false`。
````

## 典型反例（严禁出现）

- **反例 1（半截参数块 + 外部脚本）**：`运行 02_cleanup_and_backfill.js` + `var __F08_OPTS = {apply:true};` → **禁止**。必须给能直接贴进 DMS 跑的完整语句，或说明改用一次性 XXL-Job。
- **反例 2（样板校验刷屏）**：每段代码块第一行都写 `if (db.getName() !== "<mongo_db>") throw new Error(...)` → **禁止**。在代码块前一行标明库名即可。
- **反例 3（散文写 Nacos / XXL）**：用一段话描述配置下的十几个字段名，或把参数单独放进代码块 → **禁止**。Nacos 一律给完整层级缩进 YAML 代码块，XXL 一律用 Markdown 表格。
- **反例 4（跨节跳号 + 空洞停写）**：写“第 2 节通过后做第 1 节①，第 3 节后做第 1 节②”“暂停全部资金并排空在途请求” → **禁止**。按线性顺序写具体可执行动作。
- **反例 5（二方包凑服务数）**：把 `order-api`、`trade-api` 写进发版服务 → **禁止**。只列真正需要发布部署的服务。
- **反例 6（无故拆块 / 重复贴核验块）**：把同库同阶段的 8 条 `updateOne` 无故拆成两个代码块，或在发版前和发版后原样贴两遍相同的 `countDocuments` → **禁止**。同库同阶段合在一个代码块一键复制（跨库、跨阶段或有明确前后确认顺序的才拆开）；发版后复跑只需一句话引用「复跑 2.x 核验确认均为 0」。
