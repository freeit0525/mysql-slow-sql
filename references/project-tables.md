# 项目核心大表画像与团队规范（模板）

> 使用前按实际项目填写并替换示例内容。本文件只在命中慢 SQL 排查时加载，平时不占上下文。

## 1. 核心大表画像

| 表名 | 当前行数 | 日增 | 读写比 | 备注 / 索引约束 |
|---|---|---|---|---|
| t_order（示例） | 4500 万 | 15 万 | 3:7 | 高频写入大表，禁止为低频运营报表随意加多个联合索引 |
| ... | ... | ... | ... | ... |

填写提示：
- 标注每张表是“高频写入”还是“读多写少”，新增索引需权衡写入放大。
- 记录已存在的联合索引与最左前缀，便于判断能否复用。

## 2. 框架与代码定位约定

- 技术栈（示例）：Spring Boot + MyBatis-Plus。
- 数据库配置位置（示例）：`src/main/resources/application-dev.yml`（只读从库/测试库），慢 SQL 排查默认 `--profile dev`；生产配置禁止用于排查。
- 数据库类型：这里写实际使用的 MySQL 或 PostgreSQL（或两者都有），排查时用 `--dialect mysql / postgres` 指定；配置里 URL 为 `jdbc:mysql://` 或 `jdbc:postgresql://` 时可自动识别。
- 给出 SQL 优化方案后，顺带定位对应的 `Mapper.xml` / `Service`（MyBatis）或 Repository 文件，并给出代码改写草案。
- 其他约定：...

## 3. 变更审批红线

- 超过 **500 万行**的表改结构或加索引，必须走 DBA 评审：MySQL 使用 `gh-ost` 或 `pt-online-schema-change`，PostgreSQL 使用 `CREATE INDEX CONCURRENTLY`（不可在事务块内执行）。
- 生产环境禁止执行 `EXPLAIN ANALYZE`（MySQL 与 PostgreSQL 均禁用）。
- 其他团队红线：...
