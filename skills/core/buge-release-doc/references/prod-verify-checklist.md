# 目标环境只读核准清单

生成上线文档或复核已有文档前，先按 `~/.config/buge-cloud/environments.json` 定位目标环境（默认 `prod`，明确要求测试时查 `test`），**仅执行本次变更涉及项的只读核准**。查询失败禁止自动切环境；严禁任何写操作；严禁打印或落盘任何密码、密钥、Token、Cookie 或连接串。

## 1. 代码基线与发版服务核查

- 对照最新 `origin/master` 检查真实 `git diff`，确认没有遗漏近期已合入主干的新消费者/新活动适配。
- 若改动公共库或二方包（如 `libraries/*`、`voicelive-commons`、`*-api`、`gift-business`），通过 `pom.xml` 反查**全部实际打包宿主服务**，防止漏发。
- 核对关联前端/H5/XXL-Job 仓分支及前后依赖顺序（如消费侧或下游 RPC 先发、确认旧 Pod 100% 退出后再切开关或发上游）。

## 2. MongoDB 核准（分清主库与活动库）

优先复用 `environments.json` 指定的只读 helper（生产优先 `dbw-query.py` 或 `buge-obs mongo-query`，测试用兼容 `mongosh`）。**严格区分主库（`champion_db` / `sit5_champion_db`）与活动库（`mongodb_act`）**，防止建错库。

- **真实版本与语法兼容**：核实 `buildInfo().version`（生产常见 `4.0.28`，须兼容 `4.0.3+`）。禁止生成 4.2+ 语法（如 pipeline update），注释统一用 `//`。
- **索引存在性与冲突检查**：实查目标集合 `getIndexes()`：
  - 键序、唯一性、`partialFilterExpression` 完全一致 → 已就绪，归入文档顶部「已核准无需操作」，不重复列入脚本。
  - 同名或同键但定义/过滤条件不同 → 在脚本中显式先给 `dropIndex("...")` 再 `createIndex(...)`（防 `IndexOptionsConflict`）。
- **量级与 `IXSCAN` 检查**：
  - 查集合量级（`estimatedDocumentCount`），大集合标注注释（如 `// 9700w`），建索引一律加 `background: true`。
  - 部分索引核对 4.0 匹配规则（警惕多键前缀、`partialFilterExpression` 与查询 `$type` 一致性），必要时 `explain("executionStats")` 验证可命中 `IXSCAN` 而非 `COLLSCAN`。
- **唯一索引防冲突 & 存量数据核准**：
  - 建唯一索引前，必先聚合查询是否存在存量重复；重复 > 0 时，查出精确 `_id` 与核对字段生成精准 `deleteOne`；重复 = 0 时在顶部汇总标明。
  - 涉及字段类型迁移、回填、清理或状态筛选时，必抽样实查现网真实字段名与类型（如 `status` 是数字 `0` 还是字符串、`isDeleted` 是 `2` 还是 `false`、历史记录是否缺 `updateTime`、null/非数组条数、待回填真实行数、`sys_sequence` 当前值是否 `>= max(_id)`）。

## 3. MySQL 与 CMS 菜单/权限核准

- 核对真实库名（如 `risk_db`）、表和索引是否已存在及字段兼容性。
- 涉及 CMS 菜单/按钮权限时，实查目标环境菜单与角色授权表：
  - 确认新菜单 ID 无冲突、不会误停现网仍在使用的菜单；
  - 核实业务操作所需的角色授权 SQL 是否齐全。

## 4. Nacos 核准

有可用只读入口时必查；若目标环境缺少只读入口，**必须如实写入文档顶部「未实查」提醒**。

- **真实 Data ID 核验**：核实目标环境实际生效的 Data ID（如生产多为基础名 `buge-order-server.yaml` / `buge-cms-server.yaml` / `common-application.yaml`，避免臆造带 `-prod` 后缀的 404 文件）。
- **作用域与重复键检查**：
  - 服务专属配置严禁放进 `common-application.yaml`；
  - 核查目标文件是否已存在同名顶级键（如 `order:`、`buge:`），防止用户直接贴到文末造成重复顶级键覆盖原配置！复核环境时用 YAML 解析检测重复键及布尔/数值类型。
- **配置精简与提前配置安全性**：
  - 仅列出必须新增/修改的项，优先确认既有密钥/配置能否复用，不堆砌源码默认值；
  - 明确标注该配置能否在代码发版前提前修改（提前改会不会影响现网旧实例）。

## 5. XXL-Job 核准

- 核对目标环境执行器名称与在线地址、任务是否已存在、旧任务 ID 与当前启停状态。
- 对照源码 `@XxlJob` 核对 `JobHandler` 名称与参数字段名（如 `statMonth` 与 `month`），确保零拼写偏差。
- 核对阻塞处理策略（防并发重跑用 `DISCARD_LATER` 而非 `SERIAL_EXECUTION`）及启停时机（对应代码未上线前严禁启动新任务）。

## 6. 关联中间件与运营阻塞项（按需）

- RabbitMQ：若涉及新队列/新交换机/绑定或开关切流，核对队列由哪个服务启动声明，确保消费侧先上线并核验绑定后再开生产侧开关；确认死信表实际字段口径。
- 运营/存量前置阻塞：若代码依赖运营预置配置（如品类标签、SKU 配置、在册数据补齐），实查当前缺口条数；缺口 > 0 写进顶部提醒，缺口 = 0 则归入已核准汇总。
