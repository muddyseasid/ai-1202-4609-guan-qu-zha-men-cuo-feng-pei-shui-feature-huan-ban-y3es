# 灌区闸门错峰配水特征换版架构与工程深度登记

- **所属领域**：AI/ML — 搜索与推荐（线上特征版本兼容与兜底）
- **服务角色**：面向灌区水情调度工程师，承接支渠错峰轮灌时段推荐请求并输出兼容流量单位换版与缺测兜底的闸门配水方案
- **运行依赖**：Python 3.11 纯标准库（零第三方依赖），持久化基于 SQLite WAL 与原子 JSON 导出
- **跨模块版本传播**：词典（lexicon）、目录（catalog）、限制/授权（restriction）、遥测（telemetry）四维世代号经 SQLite 台账单调推进，并在回执核验与反馈提交时严格校对

## 功能模块

| 编号 | 模块名称 | 职责摘要 | 核心文件 | 验证测试 |
| --- | --- | --- | --- | --- |
| M1 | 支渠闸口名称规范 | 解析灌区支渠别名与轮灌时段并记录原始文本偏移。 | `src/hydrogate/canal_intent/contracts.py`, `src/hydrogate/canal_intent/sluice_vocab.py`, `src/hydrogate/canal_intent/service.py` | `tests/test_canal_intent.py` |
| M2 | 闸门台账版本签发 | 隔离坏行参数并支持乐观锁增量发布与撤单回滚。 | `src/hydrogate/sluice_catalog/contracts.py`, `src/hydrogate/sluice_catalog/gate_editions.py`, `src/hydrogate/sluice_catalog/service.py` | `tests/test_sluice_catalog.py` |
| M3 | 水权配额与维修禁启 | 按半开轮灌窗口与检修停水指令硬性拦截禁用闸口。 | `src/hydrogate/water_right_gate/contracts.py`, `src/hydrogate/water_right_gate/allocation_guard.py`, `src/hydrogate/water_right_gate/service.py` | `tests/test_water_right_gate.py` |
| M4 | 支渠拓扑与需求召回 | 结合支渠倒排与需水曲线通道进行秩融合召回。 | `src/hydrogate/gate_recall/contracts.py`, `src/hydrogate/gate_recall/branch_matcher.py`, `src/hydrogate/gate_recall/service.py` | `tests/test_gate_recall.py` |
| M5 | 流量特征换版与兜底 | 精确换算 v1(L/s) 与 v2(m3/h) 流量特征，用 Welford 标准化并提供目录兜底。 | `src/hydrogate/flow_feature_bridge/contracts.py`, `src/hydrogate/flow_feature_bridge/unit_adapter.py`, `src/hydrogate/flow_feature_bridge/service.py` | `tests/test_flow_feature_bridge.py` |
| M6 | 错峰配水综合打分 | 基于换版兼容特征与峰值削减收益排序推荐闸口。 | `src/hydrogate/irrigation_scorer/contracts.py`, `src/hydrogate/irrigation_scorer/peak_shaving.py`, `src/hydrogate/irrigation_scorer/service.py` | `tests/test_irrigation_scorer.py` |
| M7 | 配水凭据与特征版本锁 | 绑定特征 schema 版本号与目录世代，换版后拒绝陈旧缓存。 | `src/hydrogate/dispatch_voucher/contracts.py`, `src/hydrogate/dispatch_voucher/water_receipt.py`, `src/hydrogate/dispatch_voucher/service.py` | `tests/test_dispatch_voucher.py` |
| M8 | 应急借水单（清淤停水跨渠借水） | 复用 M1-M7 配水推荐接口签发借水单；本渠优先、邻渠配额约束、不足降级为实际供水量；申请单号幂等重试且不重复占用邻渠配额。 | `src/hydrogate/emergency_borrow/contracts.py`, `src/hydrogate/emergency_borrow/planner.py`, `src/hydrogate/emergency_borrow/service.py`, `src/hydrogate/emergency_borrow/schema.py` | `tests/test_emergency_borrow.py` |

## 深度陷阱登记表

| 陷阱编号 | 业务边界与故障场景 | 处理位置 | 验证测试 |
| --- | --- | --- | --- |
| TRAP-10 | 多源读数采用主/辅不同计量单位时，统一换算至标准基准量纲并保留原始来源 | `src/hydrogate/flow_feature_bridge/unit_adapter.py` | `tests/test_flow_feature_bridge.py::TestSluiceGateTelemetry::test_unit_conversion_to_canonical` |
| TRAP-15 | 按采样时间与到达时间双时点过滤遥测读数，阻断晚到或未来读数泄漏进当前查询 | `src/hydrogate/flow_feature_bridge/unit_adapter.py` | `tests/test_flow_feature_bridge.py::TestSluiceGateTelemetry::test_point_in_time_excludes_future_ingested` |
| TRAP-17 | 实测读数缺失或跨版本未覆盖时回落目录基线值，并记录可追溯降级理由 | `src/hydrogate/flow_feature_bridge/unit_adapter.py` | `tests/test_flow_feature_bridge.py::TestSluiceGateTelemetry::test_missing_signal_fallback_to_baseline` |
| TRAP-19 | 禁售与授权有效窗口严格按左闭右开 [start, end) 判定，起止边界不误放也不误杀 | `src/hydrogate/water_right_gate/allocation_guard.py` | `tests/test_water_right_gate.py::TestSluiceGateRestriction::test_half_open_window_boundary` |
| TRAP-23 | 目录发布与回滚校验预期世代号（乐观锁），冲突返回冲突异常，回滚时世代继续单调递增 | `src/hydrogate/sluice_catalog/service.py` | `tests/test_sluice_catalog.py::TestSluiceGateCatalog::test_optimistic_lock_and_monotonic_restore` |
| TRAP-26 | 回执与审计快照经临时文件刷盘后原子替换写入，服务重启后可完整回读状态 | `src/hydrogate/dispatch_voucher/water_receipt.py` | `tests/test_dispatch_voucher.py::TestSluiceGateAudit::test_atomic_receipt_export_and_reload` |
| TRAP-32 | 双通道原始分数量纲差异放大数倍时，秩融合排序顺序保持稳定不失真 | `src/hydrogate/gate_recall/branch_matcher.py` | `tests/test_gate_recall.py::TestSluiceGateRecall::test_rrf_scale_invariance` |
| TRAP-35 | 回执绑定词典/目录/限制/遥测四维世代摘要，任一上游变更后沿用旧回执立即拦截 | `src/hydrogate/dispatch_voucher/service.py` | `tests/test_dispatch_voucher.py::TestSluiceGateAudit::test_stale_receipt_rejected_after_mutation` |
| TRAP-42 | 结合词条倒排与代码编码双路召回并采用倒数秩融合（RRF）生成稳定候选集 | `src/hydrogate/gate_recall/branch_matcher.py` | `tests/test_gate_recall.py::TestSluiceGateRecall::test_dual_channel_rrf_fusion` |
| TRAP-43 | 禁售/停权规则独立于目录快照持久化，目录回滚至旧世代后不会复活已禁售项 | `src/hydrogate/water_right_gate/service.py` | `tests/test_water_right_gate.py::TestSluiceGateRestriction::test_restriction_survives_catalog_restore` |
| TRAP-50 | 监测实验分组流量配比偏斜（SRM）及异常失败率，超阈值立即触发护栏告警与熔断 | `src/hydrogate/flow_feature_bridge/unit_adapter.py` | `tests/test_flow_feature_bridge.py::TestSluiceGateTelemetry::test_srm_guardrail_breach_detection` |
| TRAP-54 | 脏查询、空白字符或过期凭据进入请求链时优雅退化并返回清晰可观测状态，不崩溃 | `src/hydrogate/canal_intent/service.py` | `tests/test_canal_intent.py::TestSluiceGateLexicon::test_dirty_query_graceful_degradation` |
| TRAP-56 | 东干渠清淤停水缺口先由本渠可见闸门（换版后标准流量合计）补足；本渠能力够时只签本渠方案，邻渠配额零占用，清淤闭锁闸 HYD-904 被 M3 拦截不进单 | `src/hydrogate/emergency_borrow/planner.py` | `tests/test_emergency_borrow.py::TestEmergencyBorrowService::test_home_plan_signed_when_own_gates_cover_gap` |
| TRAP-57 | 邻渠可出借水量配额与闸口数配额双重约束；配额不够时借水单不报错而是降级 `PARTIAL`，`actual_supply_m3h` 等于配额削峰后实际能给的水量 | `src/hydrogate/emergency_borrow/planner.py` | `tests/test_emergency_borrow.py::TestEmergencyBorrowService::test_neighbor_quota_shortfall_degrades_to_actual_amount` |
| TRAP-58 | 提交超时后以同一 `application_id` 重试：借水单主键幂等回读，`hyd_borrow_reservations` 对 `(application_id, sluice_id)` 唯一，配额占用只发生一次，重开数据库后占用仍可汇总 | `src/hydrogate/emergency_borrow/service.py` | `tests/test_emergency_borrow.py::TestEmergencyBorrowService::test_retry_same_application_is_idempotent` |
| TRAP-59 | 邻渠配额按 `(canal_branch, shift_id)` 分班次台账，占用量由预留明细实时 SUM/COUNT 聚合；不同申请累加、同申请重试不重复，单连接重开后状态完整 | `src/hydrogate/emergency_borrow/service.py` | `tests/test_emergency_borrow.py::TestEmergencyBorrowService::test_order_and_quota_occupancy_survive_reopen` |
