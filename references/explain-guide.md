# EXPLAIN 核心指标判定指南

配合 `SKILL.md` Step 2 逐项核对使用。优先看 `EXPLAIN FORMAT=JSON`，关键字段速查如下。

## 一、关键列速查

| 列 | 看什么 | 风险信号 |
|---|---|---|
| `type` | 访问类型 | `ALL`（全表扫描）、`index`（全索引扫描） |
| `possible_keys` | 可能用到的索引 | 为空或未包含期望索引 |
| `key` | 实际使用的索引 | `NULL` 表示未用索引 |
| `key_len` | 联合索引用到的列长度 | 远小于索引定义长度，说明只用了前几列 |
| `rows` | 优化器预估扫描行数 | 远大于预期返回行数 |
| `filtered` | 过滤后剩余比例 | 极低说明大量行被无效扫描 |
| `Extra` | 额外执行信息 | 见第三节 |

## 二、type 判定

从好到差：`system` > `const` > `eq_ref` > `ref` > `range` > `index` > `ALL`。

- `const` / `eq_ref` / `ref` / `range`：通常可接受，继续看 `key` 与 `rows`。
- `index`：全索引扫描，仍需遍历整个索引；除覆盖索引的小表外要警惕。
- `ALL`：全表扫描。**表少于 1000 行时全表扫描往往是优化器正常选择，应直接说明而不是硬加索引。**
- 千万级表的 `ALL` 或大 `rows`，必须给出改写或索引方案。

## 三、Extra 常见项

| 值 | 含义 | 判断 |
|---|---|---|
| `Using index` | 覆盖索引，不回表 | 通常较好 |
| `Using where` | 回表后或索引下过滤 | 结合 `rows` 看是否有大量无效扫描 |
| `Using index condition` | 索引下推（ICP） | 一般可接受 |
| `Using filesort` | 需要额外排序 | 大结果集需优化，可用联合索引覆盖排序 |
| `Using temporary` | 使用临时表（GROUP BY / DISTINCT / UNION） | 大结果集需警惕 |
| `Using join buffer` | 被驱动表无可用索引 | 检查关联列索引 |
| `Using MRR` | 多范围读 | 一般可接受 |
| `Select tables optimized away` | 优化器直接返回聚合结果 | 正常 |

## 四、索引失效的常见原因

- 索引列套函数或计算：`WHERE YEAR(create_time) = 2026`、`WHERE price + 10 = 100`
- 隐式类型转换：`varchar` 字段传整型数字（如手机号字段传数字）
- 前导模糊：`LIKE '%xxx'`
- 违背联合索引最左前缀，或跳过前序列
- `OR` 两侧存在未建索引的列
- 关联列字符集/排序规则不一致
- 对索引列做 `NOT IN`、`!=`、`<>`，大数据量下常退化为扫描（以 `EXPLAIN` 为准）

## 五、写法与代码层缺陷

- **深分页**：`LIMIT 1000000, 20` 扫描并丢弃前面大量行再回表；改用延迟关联（先查主键再回表）或游标分页（`WHERE id > last_id ORDER BY id LIMIT 20`）。
- **SELECT \***：拉回无用大字段，也断送覆盖索引的可能；只查需要的列。
- **N+1 查询**：单条 SQL 走主键很快，但被塞进 `for` 循环逐条查询；改为批量 `IN` 查询或 JOIN。
- **一对多统计翻倍**：先对子表做子查询聚合再关联，避免外层 `SUM` 按明细行数翻倍。
- **LEFT JOIN 退化**：右表过滤条件写进 `WHERE` 会滤掉右表为 `NULL` 的行，退化为 `INNER JOIN`；应放到 `ON` 中。
- **NOT IN 遇 NULL**：子查询结果含 `NULL` 时 `NOT IN` 返回空集；改用 `NOT EXISTS` 或显式排除 `NULL`。

## 六、EXPLAIN 正常但线上慢

如果 `EXPLAIN` 显示扫描行数极少、`type` 正常，但线上耗时很长，不要盲目加索引，提示排查：

- 锁等待（`SHOW ENGINE INNODB STATUS`、`performance_schema.data_locks`）
- 长事务未提交
- 连接池耗尽或排队
- 磁盘 I/O 抖动、刷脏

`EXPLAIN ANALYZE` 会真实执行查询，生产环境禁用，仅可在测试库/仿真库使用。

## 七、优化优先级与索引规则

1. 改写 SQL 逻辑（消除索引失效、深分页、`SELECT *`、N+1 等）
2. 复用或微调现有联合索引
3. 新增最小代价索引（先检查是否与现有索引冗余）
4. 架构级方案（游标分页、缓存、冷热归档、读写分离）

联合索引列顺序：**等值条件列在前 → 高区分度列在前 → 范围条件列在后**。

千万级大表加索引或改结构：必须评估 MDL 锁表风险，走在线 DDL（`gh-ost` / `pt-online-schema-change`）与 DBA 评审。

## 八、验证方法

在测试库或仿真库对优化前后分别执行：

```sql
EXPLAIN FORMAT=JSON <优化前 SQL>;
EXPLAIN FORMAT=JSON <优化后 SQL>;
```

对比 `type`、`key`、`key_len`、`rows`、`Extra` 是否改善，并记录实际耗时（目标：从秒级压到毫秒级）。新增索引需同时评估写入放大与存储开销。
