# 失准复盘、录像留卷与复点单

本文件描述 2026-12-09 复盘工单新增的四条链路，全部为标准库实现，复用现有
SQLite/WAL、动作分发、审计与 HTTP 框架。端到端数据见
[`fixtures/review_scenario.json`](../fixtures/review_scenario.json)（9 步，
`python3 -m service demo --scenario fixtures/review_scenario.json` 可重放并逐字段校验），
中文逐档报告由 `python3 tools/review_report.py` 生成，并发 SLA 由
`python3 tools/bench_recheck.py --stress` 实测。

## 1. 诊断接口按站报实际失准秒数（含空等）

时间均为 UTC Unix 秒，区间左闭右开。盒子目录的 `tested_until` 是校准有效期
终点；`t >= tested_until` 即视为失准。若计数行在过期之后才开测
（`start_at > tested_until`），失准区间锚定在 `[tested_until, end_at)`，
因此**过期到开测之间的空等秒数自动计入**，不再只算测试段。

`measure-survey-channel-usage` 与 `diagnose-incidents` 的报告在原有逐条
`calibration_expired` 事件之外新增：

- `station_misalignment_seconds`: `{站点: 实际失准秒数}`，同站多行/多盒的
  失准区间先做并集合并，重叠不重复计；
- `station_misalignment`: 每站证据，含 `segments`（合并后的失准段及每段
  `idle_seconds`）、`idle_wait_seconds`（失准并集减去所有计数窗口后的真空等
  部分）、`idle_segments`、`event_ids`、`boxes`；
- 每条站级异常同时以规则 `station_calibration_gap`、`subject=站点` 进入既有
  事件流（open/update/close、`incident-history`、`compare-invariant-residuals`
  与 `list-inventory-incidents` 原样可用）。

判定实现见 `service/domain/calibration_gaps.py` 与
`service/domain/counter_kits.py` 的 `analyze`。

## 2. 录像整存留卷：逐档最优与选卷代价

动作 `plan-video-reel-retention`（CLI 同名子命令 /
`POST /v1/actions/plan-video-reel-retention`）。

输入要点：

- `capacity_mb`：明早覆盖前的实际库容预算（MB，整数）；
- `tiers_mb`：要求逐档报数的库容档（1–12 个整数）；实际 `capacity_mb` 总会
  并入档位；
- `stream`（+可选 `revision`）：失准需求直接取自已发布目录版本下的实测帧，
  按第 1 节规则推导各站缺口；或给 `gaps` 显式区间（二者互斥）；
- `stations[]`：每站 `site` 与 `gap_cap_seconds`（单站缺口承认上限，各站
  不同；缺省等于该站缺口总秒数），可带中文 `label`；
- `reels[]`：每卷 `reel_id`、`size_mb`（整卷代价，不可拆分）、`covers[]`
  （`site/start_at/end_at`，一卷可多段，多卷可覆盖同站同段）。

算法：把所有缺口与覆盖端点做坐标压缩得到“缺口原子段”，每卷编码为原子位掩码；
目标为

```
max  Σ_station min(gap_cap_s, 被至少一卷覆盖的缺口秒数)
s.t. Σ_{reel 选中} size_mb ≤ budget
```

重叠覆盖只计并集；精确分支限界搜索（目标单调子模，剩余卷对当前并集的边际
之和是合法上界），平局依次取“秒数最大 → 占用最小 → 卷号字典序”。小实例另有
暴力枚举对照测试（60 组随机用例）。结果持久化在 `reel_plans`，同 `plan_id`
同输入重放返回同一决策，异输入返回 409 `plan_conflict`；
`get-video-reel-plan`、`list-video-reel-plans` 可回溯。

响应包含 `tier_table`（每档 `budget_mb / max_recovered_seconds / used_mb /
free_mb / reel_count / selected_reel_ids`）、`tiers`（含每站明细与未覆盖
缺口）、`recommended`（实际库容档）、`cost_account`（每卷单独可贡献、对
决策的归因秒、未留卷若追加的冗余边际）、`tier_deltas`（相邻档边际代价）与
中文 `cost_notes`。

###  canonical 实例的逐档答案（fixture 数据，已由求解器与暴力枚举一致验证）

四站缺口：河口 S1 5400s（含过期后空等 3600s）、杉桥 S2 3600s、竹海 S3
7200s、灯塔 S4 1800s，合计 18000s；各站上限 3600/2400/4800/1800，上限合计
12600s——即使录像全覆盖，全线最多承认 **12600 秒**。十卷总容量 832MB，
多卷同站同段重叠。

| 库容档 (MB) | 最多可补 (s) | 整存占用 (MB) | 剩余 (MB) | 选定卷 |
|---:|---:|---:|---:|---|
| 128 | 6000 | 120 | 8 | R02, R05 |
| 192 | 8400 | 160 | 32 | R02, R07 |
| 256 | 12000 | 256 | 0 | R02, R05, R07, R10 |
| 384 | 12600 | 264 | 120 | R02, R05, R07, R08 |
| **480（实际库容）** | **12600** | **264** | **216** | **R02, R05, R07, R08** |

**选定 R02（64MB，河口空等段 3600s）、R05（56MB，杉桥上限段 2400s）、
R07（96MB，竹海上限段 4800s）、R08（48MB，灯塔全段 1800s）**，共 264MB，
补满单站上限之和 12600s。代价说明：

- 其余 6 卷（R01/R03/R04/R06/R09/R10，共 568MB）不留：它们要么与已留卷
  同站同段重复（R04↔R05、R06/R09↔R07、R10↔R08、R01 覆盖 R02 段），要么
  被单站上限截断（R03 的 1800s 落在 S1 上限已被 R02 占满之后），对当前
  决策的追加边际均为 0；
- 480MB 档仍空 216MB：达到上限和后加卷不增加受承认秒数，不必为“保险”
  整存；
- 选卷按**当时已知缺口与上限**做最小代价饱和，风险是若晚到校准改变缺口
  分布，便宜的上限段卷可能恰好盖在随后被愈合的片段上（见第 3 节的真实
  演示结果）——这正是复点单阶段要处理的问题，而不是在留卷阶段假设未来
  校准。

## 3. 晚到校准与复点单派发边界

动作 `submit-late-calibration-records` 批量补录晚到校准
（`record_id/box/valid_until/source?/received_at?`），只追加、按 `seq`
排序；同一 `record_id` 同内容重放幂等，异内容 409。有效校准终点取
`max(目录 tested_until, 所有晚到 valid_until)`，只延长不缩短。

动作 `generate-recheck-orders {plan_id}`：

1. 用最新校准状态从同一实测帧重算各站**仍失准**片段；
2. 取留存方案 `selected_reel_ids` 对应卷的覆盖并集；
3. 仅对“仍失准 ∩ 留存卷覆盖”的片段生成复点单
   （`recheck_orders` 物化，含 `reel_ids`、父片段、秒数、generation）；
4. “仍失准但无留存卷覆盖”的片段进入 `dropped_gaps`，随 generation 报告
   照常上报，**不派单**；已被晚到校准愈合的秒数计入 `healed_seconds`。

每次生成写一行 `recheck_generations` 与一批订单（复合主键
`(generation_id, order_id)`），可重复生成、按代回溯；
`list-recheck-orders` 支持 `plan_id/station/status/generation_id/limit`
（limit 1–500），`get-recheck-generation` 取含丢口的完整报告。

canonical 场景中两条晚到记录把 box-s1 有效期延到 07:00（愈合 R02 所盖的
整段 3600s 空等）、box-s3 延到 11:40（愈合 R07 所盖的 4800s）。重算后：

- 原缺口 18000s → 愈合 8400s → 仍失准 9600s；
- 复点单仅 2 张、4200s：杉桥 [08:00,08:40) 2400s（R05）、灯塔 [13:00,13:30)
  1800s（R08）；
- 丢掉的缺口照报 3 段共 5400s：河口 [07:00,07:30) 1800s（盖它的 R03/R01
  未留）、杉桥 [08:40,09:00) 1200s（R04 未留）、竹海 [11:40,12:00) 2400s
  （R09/R06 未留）。

若在补录晚到校准**之前**先生成，则派单为 4 张共 12600s（R02/R05/R07/R08
各一段），丢口同样是那 5400s 的三段尾——测试
`test_orders_before_late_records...` 锁定该守恒关系
（派单秒 + 丢口秒 = 原缺口秒）。

## 4. 五人并发查询的 130ms SLA

- 热路径为 `GET /v1/recheck-orders?plan_id=&station=&limit=`：直接读
  WAL SQLite 的物化订单表（索引 `(generation_id, station, start_at)`），
  并按库路径 + 代次做进程内快照缓存；生成新一代后版本号失配自动重载，
  同进程生成时还会主动失效。该 GET 不经动作审计写事务，适合并发读。
- 另有资源式别名 `POST /v1/recheck-orders`（JSON 过滤体）等价于
  `list-recheck-orders` 动作；动作路径本身也走索引查询。
- 验收测试 `tests/test_recheck_perf.py` 以 5 线程并发 250 次 HTTP 查询与
  200 次动作分发，断言 p95 < 130ms，并含 240 订单快照的规模用例。
- 本机实测（`python3 tools/bench_recheck.py --stress`，300 请求/5 用户）：
  2 订单快照 p50≈2.1ms、**p95≈4.3ms**、p99≈5.9ms；240 订单快照
  p95≈4.3ms；动作分发 p95 约 4–9ms（含审计写事务串行，尾部偶发数百 ms
  锁等待，不影响 p95）。余量约 30 倍。

## 5. 复现命令

```sh
python3 -m unittest discover -s tests          # 101 项回归
python3 -m pytest -q
python3 -m service --db state/review-demo.sqlite3 demo \
  --scenario fixtures/review_scenario.json     # 9 步逐字段校验
python3 tools/review_report.py                 # 中文逐档报告
python3 tools/bench_recheck.py --stress        # 并发 p95 实测
python3 -m service --db state/review-demo.sqlite3 serve --port 19907
curl -s 'http://127.0.0.1:19907/v1/recheck-orders?plan_id=retention-20261209'
```
