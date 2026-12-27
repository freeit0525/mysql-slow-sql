---
name: mysql-slow-sql
description: 排查和优化 MySQL / PostgreSQL 慢 SQL，提供只读采集脚本、EXPLAIN 判定标准与审查清单。当用户提供慢查询日志、反馈接口查库慢、要求分析执行计划、优化 SQL 性能或审查 SQL 隐患时触发。
---

# MySQL / PostgreSQL 慢 SQL 排查规范

先拿真实诊断数据，再下结论。未采集 DDL 与 EXPLAIN 前，禁止凭经验直接说“加个联合索引”。

## 安全红线（最高优先级）

1. 严禁生成或执行任何修改数据的语句（INSERT / UPDATE / DELETE / DROP / TRUNCATE），只允许只读查询。
2. 严禁在生产环境执行 `EXPLAIN ANALYZE`，它会真实执行慢 SQL 并可能打满 CPU；只允许 `EXPLAIN` 或 `EXPLAIN FORMAT=JSON`。
3. 严禁凭空猜测表结构和索引，必须先调用 `scripts/inspect_sql.py` 采集真实元数据。
4. 只连接只读从库或仿真测试库，优先使用项目内测试/开发环境的只读配置或专用最小权限只读账号；不要连接生产主库，不要复用业务写账号。
5. 不要把用户真实敏感数据贴给外部模型。

只读账号授权参考：

```sql
-- 确认慢查询日志与 performance_schema 状态
SHOW VARIABLES LIKE 'slow_query_log%';
SHOW VARIABLES LIKE 'long_query_time';
SHOW VARIABLES LIKE 'performance_schema';

-- 创建 AI 排查专用只读账号
CREATE USER 'ai_sql_auditor'@'%' IDENTIFIED BY 'StrongPassword!123';
GRANT SELECT, SHOW VIEW, PROCESS ON your_db.* TO 'ai_sql_auditor'@'%';
GRANT SELECT ON performance_schema.* TO 'ai_sql_auditor'@'%';
FLUSH PRIVILEGES;
```

PostgreSQL 只读账号参考：

```sql
CREATE ROLE ai_sql_auditor LOGIN PASSWORD 'StrongPassword!123';
GRANT CONNECT ON DATABASE your_db TO ai_sql_auditor;
GRANT USAGE ON SCHEMA public TO ai_sql_auditor;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO ai_sql_auditor;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO ai_sql_auditor;
```

配完立即验证：用只读账号执行 `SELECT 1;` 应成功；执行 `DELETE FROM 任意表 ...` 必须被拒绝（MySQL 报 Access denied，PostgreSQL 报 permission denied）。

## 标准排查流程（必须按顺序执行）

### Step 1：采集真实上下文

提取慢 SQL 原文，识别涉及的所有数据表，然后执行只读采集脚本：

```bash
python scripts/inspect_sql.py "<慢 SQL>" "table1,table2"
```

- **同时支持 MySQL 与 PostgreSQL**，`--dialect auto`（默认）按配置自动识别（`jdbc:mysql://` / `jdbc:postgresql://`、`mysql.*` / `postgres.*` / `pg_*`），也可用 `--dialect mysql` / `--dialect postgres` 强制指定。依赖：MySQL 需 `pip install pymysql`，PostgreSQL 需 `pip install psycopg2-binary`。
- **连接配置直接复用项目现有数据库配置**，优先级：只读环境变量（MySQL 为 `MYSQL_RO_*`，PostgreSQL 为 `PG_RO_HOST/PORT/USER/PASS/DB`）> `--config` 指定的配置文件 > 自动发现的项目配置（当前目录及 `config/`、`resources/`、`src/main/resources/` 下的 `.env`、`application.yml` / `application.yaml`、`application.properties`、`config.json`、`database.json`）。
- 支持 Spring Boot 的 `spring.datasource.url/username/password`、`.env` 的 `MYSQL_*` / `POSTGRES_*` / `PGHOST` 等变量、`DATABASE_URL`（`mysql://` 或 `postgresql://`）、JSON 中的 `mysql.*` / `postgres.*` 等写法，以及 `${VAR:default}` 占位符。
- 默认读取 `SPRING_PROFILES_ACTIVE`，也可用 `--profile dev` 指定；若 profile 为 `prod/production/online`，脚本会拒绝自动连接，此时必须改传只读从库/测试库配置。
- 脚本只接受单条 `SELECT` / `WITH` 查询，禁止分号多语句以及 `FOR UPDATE` / `FOR SHARE` / `INTO OUTFILE`；连接超时 5 秒、读取超时 10 秒（PostgreSQL 会额外设置会话只读事务）。
- 若项目内找不到可用配置，先向用户确认测试/只读库连接信息，不要自行连接生产库。

拿到脚本输出的 JSON 后，检查以下内容：

1. 相关表的 DDL（MySQL 来自 `SHOW CREATE TABLE`；PostgreSQL 来自 `information_schema.columns` + `pg_indexes`，含字段类型、默认值、非空约束与索引定义）
2. 表的预估行数 `est_rows` 与数据体积 `data_length_mb`（MySQL 为 `SHOW TABLE STATUS`；PostgreSQL 为 `pg_class.reltuples` 估算值与 `pg_total_relation_size`；若表少于 1000 行，全表扫描往往是优化器正常选择，需直接说明）
3. 该 SQL 的执行计划（MySQL 为 `EXPLAIN FORMAT=JSON`；PostgreSQL 为 `EXPLAIN (FORMAT JSON)`）

### Step 2：逐项定位瓶颈

按以下维度核对执行计划与 SQL 写法：

- **访问类型**：MySQL 看 `type` 是否退化为 `ALL`（全表扫描）或 `index`（全索引扫描）；PostgreSQL 看 `Node Type` 是否为 `Seq Scan`（大表）、`Bitmap Heap Scan` 扫描行数是否失控。
- **索引失效**：索引列是否套了函数或计算（如 `YEAR(create_time)`）、存在隐式类型转换、前导模糊 `LIKE '%xxx'`、违背联合索引最左前缀、或 `OR` 两侧存在未建索引列（PostgreSQL 的 `Filter` / `Rows Removed by Filter` 大量命中是典型信号）。
- **额外开销**：MySQL 看 `Extra` 是否出现 `Using filesort`、`Using temporary`、大范围回表或 `Using join buffer`；PostgreSQL 看 `Sort Method` 是否落盘（`external merge Disk`）、`Hash Join` 的 `Batches > 1`、`Nested Loop` 驱动行数是否过大。
- **写法缺陷**：是否存在深分页（`LIMIT 1000000, 20`）、无必要的 `SELECT *`，或业务代码中存在循环查库（N+1）。
- **锁与并发排除**：如果 `EXPLAIN` 显示扫描行数极少但线上耗时很长，必须提示排查锁等待、长事务、连接池或磁盘 I/O 抖动，不要盲目建议加索引。
- 指标判定细节见 `references/explain-guide.md`（含 PostgreSQL 的 EXPLAIN JSON 字段判定）。

### Step 3：给出最小代价的落地方案

- 严格遵循优化优先级：**改写 SQL 逻辑 → 复用或微调现有联合索引 → 新增最小代价索引 → 架构级方案（游标分页、缓存、冷热归档）**。
- 建议新增索引前，必须检查是否与现有索引冗余；涉及联合索引，必须说明列排序依据（等值列在前、高区分度在前、范围列在后）。
- 对照 `references/project-tables.md` 的大表清单，涉及千万级表加索引时：MySQL 必须提示使用在线 DDL 工具（如 `gh-ost` 或 `pt-online-schema-change`）评估锁表风险；PostgreSQL 使用 `CREATE INDEX CONCURRENTLY`（不能在事务块内执行），并设置 `lock_timeout` 评估锁等待。
- 若 SQL 由 AI 生成，再按 `references/sql-review-checklist.md` 的 5 个维度（表结构、查询逻辑、性能扩展、并发一致性、安全运维）逐项复核。

## 输出格式

1. **根因结论**：一句话指出核心瓶颈，并引用 `EXPLAIN` 中的关键字段和数据作证。
2. **详细诊断**：列出表量级、预估扫描行数、索引命中/失效原因。
3. **优化方案**：给出改写后的 SQL 或索引变更语句，明确写出预期收益与副作用（如写入放大、存储增加）。
4. **验证方式**：给出测试库对比优化前后 `EXPLAIN` 和耗时的具体验证步骤。

## 可选：慢 SQL 自动巡检

发版前需要巡检时，用只读账号查询 `performance_schema`，拉取过去一段时间总耗时排名前 5 的 SQL 模板：

```sql
SELECT
  DIGEST_TEXT AS sql_template,
  COUNT_STAR AS exec_count,
  ROUND(SUM_TIMER_WAIT / 1e12, 2) AS total_sec,
  ROUND(AVG_TIMER_WAIT / 1e9, 2) AS avg_ms,
  SUM_ROWS_EXAMINED AS total_rows_examined,
  SUM_ROWS_SENT AS total_rows_sent
FROM performance_schema.events_statements_summary_by_digest
WHERE SCHEMA_NAME = 'your_db'
ORDER BY SUM_TIMER_WAIT DESC
LIMIT 5;
```

PostgreSQL 对应使用 `pg_stat_statements`（需已启用该扩展）：

```sql
SELECT left(query, 200) AS sql_template,
       calls AS exec_count,
       round(total_exec_time::numeric, 2) AS total_ms,
       round(mean_exec_time::numeric, 2) AS avg_ms,
       rows AS total_rows_sent
FROM pg_stat_statements
ORDER BY total_exec_time DESC
LIMIT 5;
```

（PostgreSQL 12 及更早版本把 `total_exec_time` / `mean_exec_time` 写成 `total_time` / `mean_time`。）

拿到榜单后，对每条 SQL 走 Step 1–3 完整排查，在代码仓库反查对应的 Mapper / Repository 调用点，输出带优先级排序的排查清单。

## 参考文件（按需加载）

- `references/explain-guide.md`：EXPLAIN 核心指标判定（MySQL / PostgreSQL）、索引失效原因、优化优先级与验证方法。
- `references/sql-review-checklist.md`：审查 AI 生成 SQL 的 5 个维度。
- `references/project-tables.md`：项目核心大表量级、读写比、代码定位约定与变更审批红线（使用前按实际项目填写）。
