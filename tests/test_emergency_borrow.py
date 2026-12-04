"""M8 应急借水单测试：本渠优先、邻渠配额降级、幂等重试不重复占配额。

覆盖业务规则：
- 东干渠清淤停水（HYD-904 CANAL_DREDGING_SHUTOFF）场景下从配水推荐接口签发借水单；
- 本渠可用闸门能补足缺口时仍签本渠方案，不占用邻渠配额；
- 邻渠可出借配额不足时借水单降级为实际能供水量（PARTIAL）；
- 同一 application_id 超时重试返回同一张单，配额占用只发生一次（重启后仍可回读）；
- HTTP / CLI / 直接服务三种入口与兼容别名。
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, Tuple

from hydrogate.cli import run_hyd_cli
from hydrogate.db_store import IrrigationLedger
from hydrogate.http_app import create_hyd_http_server
from hydrogate.pipeline import SluicePlanPipeline
from hydrogate.seed_loader import load_hyd_baseline_seed
from hydrogate.emergency_borrow import (
    EmergencyBorrowService,
    CandidateGate,
    QuotaState,
    hyd_plan_borrow_order,
)
from hydrogate.water_borrow.service import WaterBorrowService
from hydrogate.borrow_voucher.service import BorrowVoucherService

AT = "2026-12-02T10:00:00Z"
# 基线种子在 AT 时刻的标准流量能力：HYD-901=378（遥测），HYD-902=125 L/s*3.6=450。
HOME_CAPACITY = 828.0


class TestEmergencyBorrowService(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "emergency_borrow.sqlite3"
        self.store = IrrigationLedger(self.db_path)
        load_hyd_baseline_seed(self.store.connection)
        self.pipe = SluicePlanPipeline(self.store)
        self.svc = self.pipe.hyd_borrow

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    # ---- 规则 4：本渠能补足时仍签本渠方案 --------------------------------

    def test_home_plan_signed_when_own_gates_cover_gap(self) -> None:
        res = self.pipe.issue_hyd_borrow_order(
            {"application_id": "EB-HOME-1", "home_canal": "东干渠", "gap_m3h": 600, "at": AT}
        )
        self.assertEqual(res["status"], "HOME_PLAN")
        self.assertEqual(res["outcome_code"], "HYD_BORROW_HOME_SELF_SUFFICIENT")
        self.assertEqual(res["plan_scope"], "HOME")
        self.assertFalse(res["degraded"])
        self.assertEqual(res["degrade_reason"], None)
        self.assertAlmostEqual(res["requested_gap_m3h"], 600.0, places=3)
        self.assertAlmostEqual(res["home_capacity_m3h"], HOME_CAPACITY, places=3)
        self.assertAlmostEqual(res["actual_supply_m3h"], 600.0, places=3)
        self.assertEqual(res["borrow_supply_m3h"], 0.0)
        self.assertEqual(res["reservations"], [])
        self.assertEqual(res["borrowed_gate_ids"], [])

        home_ids = {g["sluice_id"] for g in res["recommended_gates"] if g["role"] == "HOME"}
        self.assertIn("HYD-901", home_ids)
        self.assertIn("HYD-902", home_ids)
        # 清淤停水闭锁闸口被 M3 硬拦截，不得出现在借水单推荐闸门中。
        all_ids = {g["sluice_id"] for g in res["recommended_gates"]}
        self.assertNotIn("HYD-904", all_ids)
        # 借水单绑定现有配水推荐接口回执。
        self.assertTrue(bool(res["source_receipt_id"]))
        self.assertEqual(res["source_recommendation"]["source"], "hydrogate_recommendation_api")
        # 本渠方案不触碰任何邻渠配额。
        for quota in self.pipe.list_hyd_borrow_quotas():
            self.assertEqual(quota["occupied_volume_m3h"], 0.0)
            self.assertEqual(quota["occupied_gate_count"], 0)

    def test_home_capacity_uses_canonical_unit_conversion(self) -> None:
        # 缺口恰好等于本渠换版后总能力（378 + 450），仍为本渠方案、全额满足。
        res = self.svc.issue_hyd_borrow_order(
            {"application_id": "EB-HOME-CAP", "gap_m3h": HOME_CAPACITY, "at": AT}
        )
        self.assertEqual(res["status"], "HOME_PLAN")
        self.assertAlmostEqual(res["actual_supply_m3h"], HOME_CAPACITY, places=3)
        self.assertAlmostEqual(res["unmet_gap_m3h"], 0.0, places=3)
        caps = {g["sluice_id"]: g["capacity_m3h"] for g in res["recommended_gates"]}
        self.assertAlmostEqual(caps["HYD-902"], 450.0, places=3)  # 125 L/s -> 450 m3/h

    # ---- 规则 3：借水单列出推荐闸门与实际能供水量 -------------------------

    def test_order_lists_recommended_gates_and_actual_supply(self) -> None:
        res = self.svc.issue_hyd_borrow_order(
            {"application_id": "EB-LIST-1", "gap_m3h": 1000, "at": AT}
        )
        self.assertEqual(res["status"], "ISSUED")
        self.assertFalse(res["degraded"])
        self.assertGreaterEqual(len(res["recommended_gates"]), 3)
        for gate in res["recommended_gates"]:
            self.assertIn("capacity_m3h", gate)
            self.assertIn("allocated_m3h", gate)
            self.assertIn(gate["role"], ("HOME", "NEIGHBOR"))
        # 实际供水量 = 本渠 828 + 邻渠补 172。
        self.assertAlmostEqual(res["actual_supply_m3h"], 1000.0, places=3)
        self.assertAlmostEqual(res["home_supply_m3h"], 828.0, places=3)
        self.assertAlmostEqual(res["borrow_supply_m3h"], 172.0, places=3)
        self.assertEqual(len(res["reservations"]), 1)
        reservation = res["reservations"][0]
        self.assertIn(reservation["canal_branch"], ("南支渠", "西支渠"))
        self.assertAlmostEqual(reservation["reserved_volume_m3h"], 172.0, places=3)
        # 配额快照记录占用前后余量。
        touched = [q for q in res["quota_snapshot"] if q["reserved_volume_m3h"] > 0]
        self.assertEqual(len(touched), 1)
        self.assertGreater(touched[0]["remaining_quota_m3h"], 0)

    # ---- 规则 5：邻渠配额不够时降级为实际能给的水量 ----------------------

    def test_neighbor_quota_shortfall_degrades_to_actual_amount(self) -> None:
        payload = {
            "application_id": "EB-PART-1",
            "gap_m3h": 5000,
            "at": AT,
            "quotas": [
                {"canal_branch": "南支渠", "lendable_volume_m3h": 120.0, "max_gates": 1},
                {"canal_branch": "西支渠", "lendable_volume_m3h": 80.0, "max_gates": 1},
            ],
        }
        res = self.pipe.issue_hyd_borrow_order(payload)
        self.assertEqual(res["status"], "PARTIAL")
        self.assertEqual(res["outcome_code"], "HYD_BORROW_QUOTA_DEGRADED")
        self.assertTrue(res["degraded"])
        self.assertIn("QUOTA", res["degrade_reason"])
        # 本渠 828 全出 + 南 120 + 西 80 = 1028，远小于 5000 的缺口。
        self.assertAlmostEqual(res["actual_supply_m3h"], 1028.0, places=3)
        self.assertAlmostEqual(res["unmet_gap_m3h"], 3972.0, places=3)
        self.assertLess(res["actual_supply_m3h"], 5000)
        reserved = {r["canal_branch"]: r["reserved_volume_m3h"] for r in res["reservations"]}
        self.assertAlmostEqual(reserved["南支渠"], 120.0, places=3)
        self.assertAlmostEqual(reserved["西支渠"], 80.0, places=3)
        # 降级单同样持久化，可回读。
        reloaded = self.svc.get_hyd_borrow_order("EB-PART-1")
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded["status"], "PARTIAL")
        self.assertAlmostEqual(reloaded["actual_supply_m3h"], 1028.0, places=3)

    def test_zero_neighbor_quota_still_issues_home_only_degraded_order(self) -> None:
        res = self.svc.issue_hyd_borrow_order(
            {
                "application_id": "EB-ZERO-Q",
                "gap_m3h": 2000,
                "at": AT,
                "quotas": [
                    {"canal_branch": "南支渠", "quota_m3h": 0},
                    {"canal_branch": "西支渠", "quota_m3h": 0},
                ],
            }
        )
        self.assertEqual(res["status"], "PARTIAL")
        self.assertAlmostEqual(res["actual_supply_m3h"], HOME_CAPACITY, places=3)
        self.assertEqual(res["reservations"], [])

    # ---- 规则 6：超时重试同一份申请，不重复占用邻渠配额 ------------------

    def test_retry_same_application_is_idempotent(self) -> None:
        payload = {
            "application_id": "EB-RETRY-1",
            "gap_m3h": 5000,
            "at": AT,
            "quotas": [
                {"canal_branch": "南支渠", "lendable_volume_m3h": 120.0, "max_gates": 1},
                {"canal_branch": "西支渠", "lendable_volume_m3h": 80.0, "max_gates": 1},
            ],
        }
        first = self.pipe.issue_hyd_borrow_order(payload)
        occupied_after_first = {
            q["canal_branch"]: q["occupied_volume_m3h"] for q in self.pipe.list_hyd_borrow_quotas()
        }
        second = self.pipe.issue_hyd_borrow_order(dict(payload))  # 模拟超时后原样重试
        self.assertEqual(second["order_id"], first["order_id"])
        self.assertEqual(second["application_id"], first["application_id"])
        self.assertTrue(second["idempotent_replay"])
        self.assertTrue(second["retried"])
        self.assertEqual(second["retry_count"], 1)
        self.assertEqual(len(second["reservations"]), len(first["reservations"]))
        third = self.pipe.issue_hyd_borrow_order(dict(payload))
        self.assertEqual(third["order_id"], first["order_id"])
        self.assertEqual(third["retry_count"], 2)

        db_reservation_count = self.store.connection.execute(
            "SELECT COUNT(1) FROM hyd_borrow_reservations WHERE hyd_application_id = ?",
            ("EB-RETRY-1",),
        ).fetchone()[0]
        self.assertEqual(int(db_reservation_count), 2)  # 南、西各一条，重试不新增
        occupied_after_retry = {
            q["canal_branch"]: q["occupied_volume_m3h"] for q in self.pipe.list_hyd_borrow_quotas()
        }
        for canal, vol in occupied_after_first.items():
            self.assertAlmostEqual(occupied_after_retry[canal], vol, places=6)

    def test_order_and_quota_occupancy_survive_reopen(self) -> None:
        payload = {
            "application_id": "EB-REOPEN-1",
            "gap_m3h": 5000,
            "at": AT,
            "quotas": [{"canal_branch": "南支渠", "lendable_volume_m3h": 150.0, "max_gates": 1}],
        }
        first = self.pipe.issue_hyd_borrow_order(payload)
        # 内联南支配额（空班次，150）+ 种子西支配额（下一班次，260）各产生一条占用。
        self.assertEqual(len(first["reservations"]), 2)

        reopened = IrrigationLedger(self.db_path)
        try:
            pipe2 = SluicePlanPipeline(reopened)
            got = pipe2.get_hyd_borrow_order("EB-REOPEN-1")
            self.assertIsNotNone(got)
            self.assertEqual(got["order_id"], first["order_id"])
            self.assertEqual(got["status"], "PARTIAL")
            self.assertEqual(len(got["reservations"]), 2)
            self.assertTrue(callable(pipe2.get_hyd_borrow_order))
            south = [q for q in pipe2.list_hyd_borrow_quotas() if q["canal_branch"] == "南支渠" and q["shift_id"] == ""]
            self.assertEqual(len(south), 1)
            self.assertAlmostEqual(south[0]["occupied_volume_m3h"], 150.0, places=3)
        finally:
            reopened.close()

    def test_distinct_applications_accumulate_quota_occupancy(self) -> None:
        self.pipe.upsert_hyd_borrow_quota(
            {"canal_branch": "南支渠", "lendable_volume_m3h": 10000.0, "max_gates": 0}, AT
        )
        # 缺口 3000：本渠 828；推荐排名靠前的西支渠种子配额先出 260（1 闸），
        # 余 1912 由南支 HYD-903（能力 288）全额供给。
        r1 = self.svc.issue_hyd_borrow_order(
            {"application_id": "EB-ACC-1", "gap_m3h": 3000, "at": AT,
             "quotas": [{"canal_branch": "南支渠", "lendable_volume_m3h": 10000.0}]}
        )
        self.assertAlmostEqual(r1["borrow_supply_m3h"], 548.0, places=3)  # 260 + 288
        south_default = {
            (q["canal_branch"], q["shift_id"]): q for q in self.pipe.list_hyd_borrow_quotas()
        }[("南支渠", "")]
        self.assertAlmostEqual(south_default["occupied_volume_m3h"], 288.0, places=3)

        r2 = self.svc.issue_hyd_borrow_order(
            {"application_id": "EB-ACC-2", "gap_m3h": 2000, "at": AT,
             "quotas": [{"canal_branch": "南支渠", "lendable_volume_m3h": 10000.0}]}
        )
        # 西支渠下一班闸口配额已被首单占用（max_gates=1），第二单只走南支 288。
        self.assertAlmostEqual(r2["borrow_supply_m3h"], 288.0, places=3)
        south_default = {
            (q["canal_branch"], q["shift_id"]): q for q in self.pipe.list_hyd_borrow_quotas()
        }[("南支渠", "")]
        self.assertAlmostEqual(south_default["occupied_volume_m3h"], 576.0, places=3)
        self.assertEqual(
            self.store.connection.execute(
                "SELECT COUNT(1) FROM hyd_borrow_reservations WHERE hyd_canal_branch='南支渠'"
            ).fetchone()[0],
            2,
        )

    # ---- 输入校验与入口别名 ----------------------------------------------

    def test_invalid_gap_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.svc.issue_hyd_borrow_order({"application_id": "EB-BAD", "gap_m3h": 0})
        with self.assertRaises(ValueError):
            self.svc.issue_hyd_borrow_order({"application_id": "EB-BAD2", "gap_m3h": -10})
        with self.assertRaises(ValueError):
            self.svc.issue_hyd_borrow_order({"application_id": "EB-BAD3", "gap_m3h": "not-a-number"})

    def test_pipeline_alias_and_compat_class_imports(self) -> None:
        res = self.pipe.submit_hyd_borrow_application(
            {"application_id": "EB-ALIAS-1", "gap": 100}  # 别名键 gap
        )
        self.assertEqual(res["status"], "HOME_PLAN")
        self.assertIs(WaterBorrowService, EmergencyBorrowService)
        self.assertIs(BorrowVoucherService, EmergencyBorrowService)
        # 业务化字段别名均可读。
        self.assertEqual(res["borrow_order_id"], res["order_id"])
        self.assertEqual(res["actual_amount_m3h"], res["actual_supply_m3h"])
        self.assertEqual(res["recommended_gates"], res["gate_lines"])

    def test_direct_service_without_recommender_assembles_candidates(self) -> None:
        direct = EmergencyBorrowService(self.store.connection)
        res = direct.issue_hyd_borrow_order(
            {"application_id": "EB-DIRECT-1", "gap_m3h": 400, "at": AT}
        )
        self.assertEqual(res["status"], "HOME_PLAN")
        self.assertAlmostEqual(res["actual_supply_m3h"], 400.0, places=3)
        self.assertEqual(res["source_recommendation"]["source"], "catalog_visibility_direct")


class TestEmergencyBorrowPlannerPure(unittest.TestCase):
    """纯分配逻辑的边界用例（不依赖数据库）。"""

    def _gate(self, iid: str, canal: str, cap: float, rank: int, shift: str = "") -> CandidateGate:
        return CandidateGate(
            sluice_id=iid, title=iid, canal_branch=canal,
            role="HOME" if canal == "东干渠" else "NEIGHBOR",
            rank=rank, capacity_m3h=cap,
        )

    def test_home_covers_no_neighbor_reservation(self) -> None:
        plan = hyd_plan_borrow_order(
            100,
            home_gates=[self._gate("H1", "东干渠", 120, 0)],
            neighbor_gates=[self._gate("N1", "南支渠", 300, 0)],
            quotas={("南支渠", ""): QuotaState("南支渠", "", 300)},
        )
        self.assertEqual(plan.status, "HOME_PLAN")
        self.assertEqual(plan.plan_scope, "HOME")
        self.assertEqual(plan.reservations, ())
        self.assertAlmostEqual(plan.actual_supply_m3h, 100)

    def test_volume_quota_caps_neighbor_supply_and_degrades(self) -> None:
        plan = hyd_plan_borrow_order(
            500,
            home_gates=[self._gate("H1", "东干渠", 100, 0)],
            neighbor_gates=[self._gate("N1", "南支渠", 300, 0)],
            quotas={("南支渠", ""): QuotaState("南支渠", "", 50)},
        )
        self.assertEqual(plan.status, "PARTIAL")
        self.assertTrue(plan.degraded)
        self.assertAlmostEqual(plan.home_supply_m3h, 100)
        self.assertAlmostEqual(plan.borrow_supply_m3h, 50)
        self.assertAlmostEqual(plan.actual_supply_m3h, 150)
        self.assertAlmostEqual(plan.unmet_gap_m3h, 350)
        self.assertEqual(len(plan.reservations), 1)
        self.assertAlmostEqual(plan.reservations[0].reserved_volume_m3h, 50)

    def test_gate_count_quota_limits_discrete_gates(self) -> None:
        plan = hyd_plan_borrow_order(
            5000,
            home_gates=[],
            neighbor_gates=[
                self._gate("N1", "南支渠", 100, 0),
                self._gate("N2", "南支渠", 200, 1),
            ],
            quotas={("南支渠", ""): QuotaState("南支渠", "", 10000, max_gates=1)},
        )
        self.assertEqual(plan.status, "PARTIAL")
        selected = [ln.sluice_id for ln in plan.lines if ln.selected]
        self.assertEqual(selected, ["N1"])  # 排名第一的闸口占用唯一闸口配额
        skipped = [ln for ln in plan.lines if not ln.selected]
        self.assertEqual(skipped[0].skip_reason, "HYD_NEIGHBOR_GATE_QUOTA_EXHAUSTED")
        snap = plan.quota_snapshots[0]
        self.assertEqual(snap.reserved_gates, 1)
        self.assertEqual(snap.remaining_gates_after, 0)

    def test_occupied_quota_from_prior_orders_is_respected(self) -> None:
        plan = hyd_plan_borrow_order(
            1000,
            home_gates=[],
            neighbor_gates=[self._gate("N1", "南支渠", 300, 0)],
            quotas={("南支渠", ""): QuotaState("南支渠", "", 200, occupied_volume_before_m3h=150.0, occupied_gates_before=1, max_gates=2)},
        )
        # 水量余量 50、闸口余量 1 -> 最多分配 50。
        self.assertAlmostEqual(plan.borrow_supply_m3h, 50)
        self.assertEqual(plan.status, "PARTIAL")


class TestEmergencyBorrowHttpAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "emergency_http.sqlite3"
        self.store = IrrigationLedger(self.db_path)
        load_hyd_baseline_seed(self.store.connection)
        self.pipe = SluicePlanPipeline(self.store)
        self.server = create_hyd_http_server("127.0.0.1", 0, self.pipe)
        self.port = int(self.server.server_address[1])
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2.0)
        self.store.close()
        self._tmp.cleanup()

    def _http(self, method: str, path: str, body: Dict[str, Any] | None = None) -> Tuple[int, Dict[str, Any]]:
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return int(err.code), json.loads(err.read().decode("utf-8"))

    def test_routes_registered(self) -> None:
        st, routes = self._http("GET", "/routes")
        self.assertEqual(st, 200)
        paths = {r["path"] for r in routes["routes"]}
        self.assertIn("/api/v1/borrow/orders", paths)
        self.assertIn("/api/v1/borrow/quotas", paths)
        self.assertIn("/api/v1/borrow-orders", paths)
        self.assertIn("/api/v1/emergency-borrow", paths)

    def test_http_issue_retry_get_and_errors(self) -> None:
        body = {
            "application_id": "HTTP-EB-1",
            "gap_m3h": 5000,
            "at": AT,
            "quotas": [
                {"canal_branch": "南支渠", "lendable_volume_m3h": 120},
                {"canal_branch": "西支渠", "lendable_volume_m3h": 80},
            ],
        }
        st, first = self._http("POST", "/api/v1/borrow/orders", body)
        self.assertEqual(st, 200)
        self.assertEqual(first["status"], "PARTIAL")
        self.assertAlmostEqual(first["actual_supply_m3h"], 1028.0, places=3)

        # 超时重试：换一个别名路径提交同一份申请，必须返回同一单且不新增占用。
        st, retry = self._http("POST", "/api/v1/emergency-borrow", body)
        self.assertEqual(st, 200)
        self.assertEqual(retry["order_id"], first["order_id"])
        self.assertTrue(retry["idempotent_replay"])
        self.assertEqual(len(retry["reservations"]), 2)

        st, got = self._http("GET", "/api/v1/borrow/orders/HTTP-EB-1")
        self.assertEqual(st, 200)
        self.assertEqual(got["order_id"], first["order_id"])
        self.assertEqual(got["retry_count"], 1)

        # 显式 retry 端点再次重投同一申请：仍为同一单，重试计数继续累加。
        st, retry2 = self._http("POST", "/api/v1/borrow/orders/HTTP-EB-1/retry", {})
        self.assertEqual(st, 200)
        self.assertEqual(retry2["order_id"], first["order_id"])
        self.assertTrue(retry2["idempotent_replay"])
        self.assertEqual(retry2["retry_count"], 2)
        self.assertEqual(len(retry2["reservations"]), 2)

        st, retry_missing = self._http("POST", "/api/v1/borrow/orders/NO-SUCH/retry", {})
        self.assertEqual(st, 404)

        st, missing = self._http("GET", "/api/v1/borrow/orders/NO-SUCH")
        self.assertEqual(st, 404)
        self.assertEqual(missing["error"], "HYD_BORROW_ORDER_NOT_FOUND")

        st, bad = self._http("POST", "/api/v1/borrow-orders", {"application_id": "BAD", "gap_m3h": 0})
        self.assertEqual(st, 400)
        self.assertIn("HYD_INVALID_GAP", bad["error"])

        st, qs = self._http("GET", "/api/v1/borrow/quotas")
        self.assertEqual(st, 200)
        self.assertGreaterEqual(len(qs["quotas"]), 2)

        st, listing = self._http("GET", "/api/v1/borrow/orders")
        self.assertEqual(st, 200)
        self.assertGreaterEqual(len(listing["orders"]), 1)

    def test_http_home_plan_short_path(self) -> None:
        st, res = self._http("POST", "/api/v1/borrow-orders", {"application_id": "HTTP-HOME", "gap": 200})
        self.assertEqual(st, 200)
        self.assertEqual(res["status"], "HOME_PLAN")
        self.assertAlmostEqual(res["actual_supply_m3h"], 200.0, places=3)
        self.assertEqual(res["reservations"], [])

    def test_cli_borrow_and_retry(self) -> None:
        cli_db = str(Path(self._tmp.name) / "cli_borrow.sqlite3")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = run_hyd_cli(
                ["--db", cli_db, "borrow", "--application-id", "CLI-EB-1", "--gap", "600", "--at", AT]
            )
        self.assertEqual(rc, 0)
        first = json.loads(buf.getvalue())
        self.assertEqual(first["status"], "HOME_PLAN")

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = run_hyd_cli(
                ["--db", cli_db, "borrow", "--application-id", "CLI-EB-1", "--gap", "600", "--at", AT]
            )
        self.assertEqual(rc2, 0)
        retry = json.loads(buf2.getvalue())
        self.assertEqual(retry["order_id"], first["order_id"])
        self.assertTrue(retry["idempotent_replay"])

        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            rc3 = run_hyd_cli(["--db", cli_db, "borrow", "--list-quotas"])
        self.assertEqual(rc3, 0)
        quotas = json.loads(buf3.getvalue())["quotas"]
        self.assertIsInstance(quotas, list)


if __name__ == "__main__":
    unittest.main()
