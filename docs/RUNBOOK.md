# 灌区闸门错峰配水特征换版运行与验收手册

## 1. 本地直接运行（零装包）

```bash
PYTHONPATH=src python3 -m hydrogate init-db --force
PYTHONPATH=src python3 -m hydrogate status
PYTHONPATH=src python3 -m hydrogate plan-sluices --query "东干夜灌闸 错峰" --at "2026-12-02T10:00:00Z"
PYTHONPATH=src python3 -m hydrogate demo-dirty
```

### 1.1 应急借水单验收（M8）

```bash
# 本渠能力足够（基线东干渠可用能力 378+450=828 m3/h）：签本渠方案，不占邻渠配额
PYTHONPATH=src python3 -m hydrogate borrow --application-id JSD-CHECK-HOME --gap 600 --at "2026-12-02T10:00:00Z"

# 缺口过大且邻渠配额有限：降级为实际能供水量（PARTIAL）
PYTHONPATH=src python3 -m hydrogate borrow --application-id JSD-CHECK-PART --gap 5000 --at "2026-12-02T10:00:00Z" \
  --quota "南支渠:200:1" --quota "西支渠:260:1"

# 超时后用同一申请单号重试：返回同一 order_id，idempotent_replay=true，配额占用不增加
PYTHONPATH=src python3 -m hydrogate borrow --application-id JSD-CHECK-PART --gap 5000 --at "2026-12-02T10:00:00Z" \
  --quota "南支渠:200:1" --quota "西支渠:260:1"
PYTHONPATH=src python3 -m hydrogate borrow --list-quotas
```

HTTP 等价入口：`POST /api/v1/borrow/orders`（别名 `/api/v1/borrow-orders`、`/api/v1/emergency-borrow`），
回读 `GET /api/v1/borrow/orders/<application_id>`，配额台账 `GET/POST /api/v1/borrow/quotas`。

## 2. 本地测试验证

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
pytest -q
```

## 3. 容器化启动与重启持久化检查

```bash
docker compose up -d --build
curl -s http://127.0.0.1:18248/healthz
curl -s http://127.0.0.1:18248/routes
docker compose restart
curl -s http://127.0.0.1:18248/api/v1/editions
docker compose down -v --remove-orphans
```

## 4. 常见问题排查

- **409 冲突（目录发布或回滚失败）**：先请求 `GET /api/v1/editions` 获取最新 `catalog` 世代号，再填入 `expected_generation`。
- **409 陈旧回执（反馈被拒）**：词典、目录、禁售约束或遥测读数之一发生过更新，需重新调用 `/api/v1/sluices` 获取新回执。
- **SQLite 路径覆盖**：通过环境变量 `HYDROGATE_DB_PATH` 或命令行 `--db` 指定独立数据文件路径。
- **借水重试疑似重复占配额**：重试必须携带与首次完全相同的 `application_id`（HTTP 体或 CLI `--application-id`）；服务端以 `hyd_borrow_orders.hyd_application_id` 主键与 `hyd_borrow_reservations(application_id, sluice_id)` 唯一约束去重，可经 `borrow --list-quotas` 核对 `occupied_volume_m3h` 未随重试增长。
- **借水单返回 `PARTIAL`**：表示邻渠按班次可出借配额（水量或闸口数）不足，单据已降级为 `actual_supply_m3h` 实际可供水；可调大 `/api/v1/borrow/quotas` 配额或先发布更多邻渠闸门后重新申请（新 `application_id`）。
