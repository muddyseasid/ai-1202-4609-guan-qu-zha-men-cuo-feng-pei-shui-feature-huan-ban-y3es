# 灌区闸门错峰配水特征换版接口与数据契约规范

## 1. 服务定位

- **包名**：`hydrogate`
- **使用角色**：灌区水情调度工程师
- **主业务对象**：支渠错峰轮灌时段推荐请求
- **主业务结果**：兼容流量单位换版与缺测兜底的闸门配水方案
- **核心指标字段**：`flow_rate_m3h`（标准单位 `m3/h`，兼容辅助单位 `L/s`，换算倍率 `3.6`）
- **业务分区字段**：`canal_branch`

## 2. SQLite WAL 数据表清单

| 表名 | 角色 | 主键 / 唯一约束 |
| --- | --- | --- |
| `hyd_edition_ledger` | 四维世代台账（lexicon/catalog/restriction/telemetry） | `PRIMARY KEY (hyd_domain_slot)` |
| `hyd_lexicon_rules` | 词典映射与生效时间窗规则 | `PRIMARY KEY (hyd_rule_id)` |
| `hyd_active_sluices` | 在线主目录记录 | `PRIMARY KEY (sluice_id)` |
| `hyd_staged_sluices` | 暂存待发布批次（坏行已隔离） | `PRIMARY KEY (hyd_batch_id, sluice_id)` |
| `hyd_catalog_snapshots` | 历史目录世代全量快照 | `PRIMARY KEY (hyd_generation)` |
| `hyd_restriction_rules` | 禁售/停权独立约束表（不随目录回滚覆盖） | `PRIMARY KEY (sluice_id, hyd_win_start)` |
| `hyd_telemetry_feed` | 双时点（采样/到达）遥测与实验观测流水 | 索引 `(sluice_id, hyd_sampled_at)` |
| `hyd_issued_receipts` | 已签发回执与四维世代摘要台账 | `PRIMARY KEY (hyd_receipt_id)` |
| `hyd_runtime_state` | 授权凭据、Schema 版本与熔断开关状态 | `PRIMARY KEY (hyd_state_key)` |
| `hyd_borrow_orders` | M8 应急借水单台账（申请单号即幂等键，含推荐闸门行与实际供水量） | `PRIMARY KEY (hyd_application_id)`，`UNIQUE (hyd_order_id)` |
| `hyd_borrow_quota` | 邻渠下一班轮灌可出借配额（水量 m3/h + 最多闸口数） | `PRIMARY KEY (hyd_canal_branch, hyd_shift_id)` |
| `hyd_borrow_reservations` | 借水对邻渠配额的占用明细（重试不重复占用） | `PRIMARY KEY (hyd_reservation_id)`，`UNIQUE (hyd_application_id, sluice_id)` |

## 3. HTTP API 端点与状态码

- `GET /healthz` → `200 OK`：返回 WAL 模式、各表计数、四维世代与熔断状态。
- `GET /routes` → `200 OK`：返回全部已注册路由清单。
- `GET /api/v1/editions` → `200 OK`：返回当前四维世代号与有效 Schema。
- `GET|POST /api/v1/sluices` → `200 OK`：执行主查询，返回 `sluice_plans`、词典解析、可见性决策、召回轨迹、遥测摘要及绑定世代的 `receipt`。
- `POST /api/v1/lexicon` → `200 OK` / `400 Bad Request`：写入或更新词典规则并递增 `lexicon` 世代。
- `POST /api/v1/catalog/stage` → `200 OK`：校验待发布批次，合法行写入暂存表，非法行原样返回至 `rejected`。
- `POST /api/v1/catalog/publish` → `200 OK` / `409 Conflict`：校验 `expected_generation` 乐观锁后签发新世代。
- `POST /api/v1/catalog/restore` → `200 OK` / `409 Conflict`：按历史快照恢复主目录并继续递增目录世代号，保留独立禁售约束。
- `POST /api/v1/restrictions` / `POST /api/v1/grants` / `POST /api/v1/telemetry` → `200 OK`：分别推进 `restriction` / `telemetry` 世代。
- `GET /api/v1/receipts/<receipt_id>` → `200 OK`（有效） / `409 Conflict`（世代已漂移） / `404 Not Found`。
- `POST /api/v1/receipts/<receipt_id>/feedback` → `200 OK` / `409 Conflict`（陈旧回执拦截）。
- `POST /api/v1/borrow/orders`（别名 `POST /api/v1/borrow-orders`、`/api/v1/emergency-borrow`、`/api/v1/water-borrow/orders`）→ `200 OK`：东干渠清淤停水时复用 `/api/v1/sluices` 推荐链路签发应急借水单；请求体以 `application_id` 为幂等键，同一申请超时重试返回原单且不重复占用邻渠配额。响应含 `status`（`HOME_PLAN` / `ISSUED` / `PARTIAL` / `NO_SUPPLY`）、`outcome_code`、`recommended_gates`（推荐闸门与各自能力/分配水量）、`actual_supply_m3h`、`quota_snapshot` 与 `reservations`。
- `GET /api/v1/borrow/orders` / `GET /api/v1/borrow/orders/<application_id>`（含短路径别名）→ `200 OK` / `404 Not Found`（单号不存在）。
- `POST /api/v1/borrow/quotas` / `GET /api/v1/borrow/quotas` → `200 OK`：登记或查询邻渠按轮灌班次的可出借水量配额与闸口数，占用量由 `hyd_borrow_reservations` 实时汇总。
- 借水分配业务规则：本渠可见闸门能力合计可补足 `gap_m3h` 时只签 `HOME_PLAN`（不占用邻渠配额）；不足部分按推荐排名向邻渠逐闸分配并受配额约束；邻渠配额不足时单据降级为 `PARTIAL`，`actual_supply_m3h` 等于配额约束下实际能供水量。

## 4. CLI 子命令约定

- `python3 -m hydrogate init-db [--force]`：建表并幂等装载 `sample_data/baseline_seed.json`。
- `python3 -m hydrogate status`：打印当前数据库状态与四维世代。
- `python3 -m hydrogate plan-sluices --query "..." [--at ...] [--zone ...]`：执行单次查询并输出结构化 JSON。
- `python3 -m hydrogate demo-dirty`：一键演示脏查询退化、零结果轨迹与坏行隔离。
- `python3 -m hydrogate stage / publish / restore / verify-receipt / feedback`：直接从终端验证目录发布、回滚与回执防漂移。
- `python3 -m hydrogate borrow --application-id <申请单号> --gap <缺口 m3/h> [--home-canal 东干渠] [--at ...] [--quota 南支渠:200:1] [--quota 西支渠:260:1]`：签发应急借水单；同一 `--application-id` 重试幂等；`--list-orders` / `--list-quotas` 回读台账。
