"""M8 应急借水单签发服务：复用配水推荐接口、配额台账与幂等重试。

调用形态：

- 经 :class:`hydrogate.pipeline.SluicePlanPipeline` 的
  ``issue_hyd_borrow_order``（HTTP / CLI 走这条，推荐接口由管道内部复用）；
- 或直接实例化 :class:`EmergencyBorrowService(conn, recommender=...)` 做单元测试，
  不传 ``recommender`` 时退化为目录 + 禁售可见性 + 换版信号的直接装配，
  分配规则与在线链路完全一致。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import replace
from typing import Any, Callable, Dict, List, Optional, Sequence

from hydrogate.emergency_borrow.contracts import (
    APPLICATION_ID_KEYS,
    AT_KEYS,
    GAP_KEYS,
    HOME_CANAL_KEYS,
    QUOTA_LIST_KEYS,
    QUERY_KEYS,
    SHIFT_KEYS,
    USER_KEYS,
    EmergencyBorrowError,
    EmergencyBorrowOrder,
    BorrowGateLine,
    BorrowQuotaSnapshot,
    BorrowReservation,
    hyd_pick,
)
from hydrogate.emergency_borrow.planner import (
    CandidateGate,
    QuotaState,
    hyd_build_borrow_order_id,
    hyd_build_reservation_id,
    hyd_plan_borrow_order,
    hyd_round6,
)
from hydrogate.emergency_borrow.schema import HYD_BORROW_SCHEMA_STATEMENTS
from hydrogate.sluice_catalog.service import SluiceGateCatalogService
from hydrogate.water_right_gate.service import SluiceGateRestrictionService
from hydrogate.flow_feature_bridge.service import SluiceGateTelemetryService

DEFAULT_BORROW_AT = "2026-12-02T10:00:00Z"
DEFAULT_HOME_CANAL = "东干渠"
DEFAULT_EAST_QUERY = "东干夜灌闸 错峰"


class EmergencyBorrowService:
    """应急借水单签发、查询与邻渠配额台账管理。"""

    def __init__(
        self,
        hyd_conn: sqlite3.Connection,
        recommender: Optional[Callable[..., Dict[str, Any]]] = None,
    ) -> None:
        self._hyd_conn = hyd_conn
        # recommender 签名与 SluicePlanPipeline.execute_hyd_query 兼容。
        self._recommender = recommender
        self._catalog = SluiceGateCatalogService(hyd_conn)
        self._restriction = SluiceGateRestrictionService(hyd_conn)
        self._telemetry = SluiceGateTelemetryService(hyd_conn)
        self.ensure_hyd_borrow_schema()

    # ---- 表结构 -----------------------------------------------------------

    def ensure_hyd_borrow_schema(self) -> None:
        """幂等创建借水单 / 配额 / 占用三张表（兼容裸连接直测）。"""
        with self._hyd_conn:
            for hyd_ddl in HYD_BORROW_SCHEMA_STATEMENTS:
                self._hyd_conn.execute(hyd_ddl)

    # ---- 配额台账 ---------------------------------------------------------

    def upsert_hyd_borrow_quota(self, payload: Dict[str, Any], hyd_at: str) -> Dict[str, Any]:
        """写入或更新某邻渠 / 轮灌班次的可出借配额（水量 + 可选闸口数）。

        只给闸口数、不给水量配额时，水量上限按该渠当前可见闸门的换版能力合计
        推导（闸口数仍由 ``max_gates`` 硬性约束）。
        """
        hyd_canal = str(hyd_pick(payload, ("canal_branch", "canal", "neighbor_canal", "lender_canal"), "")).strip()
        hyd_shift = str(hyd_pick(payload, SHIFT_KEYS, "") or "").strip()
        volume_keys = (
            "lendable_volume_m3h",
            "lendable_quota_m3h",
            "quota_m3h",
            "quota_volume_m3h",
            "quota",
            "volume_m3h",
            "lendable_volume",
        )
        volume_provided = any(k in payload and payload[k] is not None and payload[k] != "" for k in volume_keys)
        hyd_max_gates = int(
            hyd_pick(
                payload,
                ("max_lendable_gates", "max_gates", "lendable_gate_count", "lendable_gates", "gate_quota", "max_borrow_gates"),
                0,
            )
            or 0
        )
        if volume_provided:
            hyd_volume = float(hyd_pick(payload, volume_keys, 0.0) or 0.0)
            hyd_source = str(payload.get("quota_source", "request")).strip() or "request"
        else:
            hyd_volume = self._canal_available_capacity(hyd_canal, hyd_at)
            hyd_source = "gate_capacity_default"
        hyd_note = str(payload.get("note", "")).strip()
        if not hyd_canal:
            raise EmergencyBorrowError("HYD_INVALID_QUOTA: canal_branch is required", "HYD_INVALID_QUOTA")
        if hyd_volume < 0 or hyd_max_gates < 0 or hyd_volume != hyd_volume:  # NaN 检查
            raise EmergencyBorrowError("HYD_INVALID_QUOTA: quota must be non-negative", "HYD_INVALID_QUOTA")
        if payload.get("quota_source"):
            hyd_source = str(payload.get("quota_source")).strip() or hyd_source
        with self._hyd_conn:
            self._hyd_conn.execute(
                "INSERT INTO hyd_borrow_quota "
                "(hyd_canal_branch, hyd_shift_id, hyd_lendable_volume, hyd_max_gates, hyd_note, hyd_quota_source, hyd_updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(hyd_canal_branch, hyd_shift_id) DO UPDATE SET "
                "hyd_lendable_volume=excluded.hyd_lendable_volume, hyd_max_gates=excluded.hyd_max_gates, "
                "hyd_note=excluded.hyd_note, hyd_quota_source=excluded.hyd_quota_source, hyd_updated_at=excluded.hyd_updated_at",
                (hyd_canal, hyd_shift, hyd_round6(hyd_volume), hyd_max_gates, hyd_note, hyd_source, hyd_at),
            )
        return self.read_hyd_borrow_quota(hyd_canal, hyd_shift) or {
            "canal_branch": hyd_canal,
            "shift_id": hyd_shift,
            "lendable_volume_m3h": hyd_round6(hyd_volume),
            "max_gates": hyd_max_gates,
        }

    def _canal_available_capacity(self, canal: str, at: str) -> float:
        """汇总某渠在评估时刻可见闸门的标准流量能力（m3/h）。"""
        items = [it for it in self._catalog.list_hyd_items() if it.canal_branch == canal]
        if not items:
            return 0.0
        visibility = self._restriction.evaluate_hyd_items(items, at, None)
        visible = set(visibility.hyd_visible_ids)
        bundle = self._telemetry.resolve_hyd_bundle(items, at)
        total = 0.0
        for item in items:
            if item.sluice_id not in visible:
                continue
            signal = bundle.hyd_signals.get(item.sluice_id)
            total += float(signal.hyd_canon_val) if signal is not None else float(item.flow_rate_m3h)
        return hyd_round6(total)

    def read_hyd_borrow_quota(self, hyd_canal: str, hyd_shift: str = "") -> Optional[Dict[str, Any]]:
        row = self._hyd_conn.execute(
            "SELECT q.hyd_canal_branch, q.hyd_shift_id, q.hyd_lendable_volume, q.hyd_max_gates, q.hyd_note, "
            "q.hyd_quota_source, q.hyd_updated_at, "
            "COALESCE((SELECT SUM(r.hyd_reserved_volume) FROM hyd_borrow_reservations r "
            "WHERE r.hyd_canal_branch = q.hyd_canal_branch AND r.hyd_shift_id = q.hyd_shift_id), 0), "
            "COALESCE((SELECT COUNT(DISTINCT r.sluice_id) FROM hyd_borrow_reservations r "
            "WHERE r.hyd_canal_branch = q.hyd_canal_branch AND r.hyd_shift_id = q.hyd_shift_id), 0) "
            "FROM hyd_borrow_quota q WHERE q.hyd_canal_branch = ? AND q.hyd_shift_id = ?",
            (hyd_canal, hyd_shift),
        ).fetchone()
        return self._quota_row_to_dict(row) if row else None

    def list_hyd_borrow_quotas(self) -> List[Dict[str, Any]]:
        rows = self._hyd_conn.execute(
            "SELECT q.hyd_canal_branch, q.hyd_shift_id, q.hyd_lendable_volume, q.hyd_max_gates, q.hyd_note, "
            "q.hyd_quota_source, q.hyd_updated_at, "
            "COALESCE((SELECT SUM(r.hyd_reserved_volume) FROM hyd_borrow_reservations r "
            "WHERE r.hyd_canal_branch = q.hyd_canal_branch AND r.hyd_shift_id = q.hyd_shift_id), 0), "
            "COALESCE((SELECT COUNT(DISTINCT r.sluice_id) FROM hyd_borrow_reservations r "
            "WHERE r.hyd_canal_branch = q.hyd_canal_branch AND r.hyd_shift_id = q.hyd_shift_id), 0) "
            "FROM hyd_borrow_quota q ORDER BY q.hyd_canal_branch ASC, q.hyd_shift_id ASC"
        ).fetchall()
        return [self._quota_row_to_dict(r) for r in rows]

    @staticmethod
    def _quota_row_to_dict(row: Sequence[Any]) -> Dict[str, Any]:
        lendable = float(row[2])
        max_gates = int(row[3])
        occupied_vol = float(row[7] or 0.0)
        occupied_gates = int(row[8] or 0)
        return {
            "canal_branch": row[0],
            "shift_id": row[1],
            "lendable_volume_m3h": hyd_round6(lendable),
            "quota_m3h": hyd_round6(lendable),
            "max_gates": max_gates,
            "max_lendable_gates": max_gates,
            "note": row[4],
            "quota_source": row[5],
            "updated_at": row[6],
            "occupied_volume_m3h": hyd_round6(occupied_vol),
            "occupied_quota_m3h": hyd_round6(occupied_vol),
            "occupied_gate_count": occupied_gates,
            "occupied_gates": occupied_gates,
            "remaining_volume_m3h": hyd_round6(max(0.0, lendable - occupied_vol)),
            "remaining_quota_m3h": hyd_round6(max(0.0, lendable - occupied_vol)),
            "remaining_gates": max(0, max_gates - occupied_gates) if max_gates > 0 else None,
        }

    def _load_quota_states(self) -> Dict[tuple, QuotaState]:
        return self._quota_states_from_views(self.list_hyd_borrow_quotas())

    @staticmethod
    def _quota_states_from_views(views: Sequence[Dict[str, Any]]) -> Dict[tuple, QuotaState]:
        states: Dict[tuple, QuotaState] = {}
        for view in views:
            key = (view["canal_branch"], view["shift_id"])
            states[key] = QuotaState(
                canal_branch=view["canal_branch"],
                shift_id=view["shift_id"],
                lendable_volume_m3h=float(view["lendable_volume_m3h"]),
                max_gates=int(view["max_gates"]),
                occupied_volume_before_m3h=float(view["occupied_volume_m3h"]),
                occupied_gates_before=int(view["occupied_gate_count"]),
                quota_source=str(view["quota_source"]),
            )
        return states

    @staticmethod
    def _resolve_canal_shifts(
        norm: Dict[str, Any],
        quota_views: Sequence[Dict[str, Any]],
    ) -> Dict[str, str]:
        """为每个邻渠解析本次借水适用的配额班次键。

        优先级：请求内联配额自带班次 > 请求指定班次的精确配额 >
        该渠默认空班次配额 > 该渠唯一班次配额 > 请求班次（可能落到默认配额）。
        """
        overrides: Dict[str, str] = {}
        for q in norm["inline_quotas"]:
            q_canal = str(hyd_pick(q, ("canal_branch", "canal", "neighbor_canal"), "")).strip()
            q_shift = str(hyd_pick(q, SHIFT_KEYS, "") or "").strip()
            if q_canal and q_shift:
                overrides[q_canal] = q_shift

        order_shift = norm["shift_id"]
        resolved: Dict[str, str] = {}
        canals = {str(v["canal_branch"]) for v in quota_views} | set(overrides)
        for canal in canals:
            if canal in overrides:
                resolved[canal] = overrides[canal]
                continue
            rows = [v for v in quota_views if str(v["canal_branch"]) == canal]
            shifts = [str(v["shift_id"]) for v in rows]
            if order_shift and order_shift in shifts:
                resolved[canal] = order_shift
            elif "" in shifts:
                resolved[canal] = ""
            elif len(shifts) == 1:
                resolved[canal] = shifts[0]
            else:
                resolved[canal] = order_shift
        return resolved

    # ---- 请求规范化 -------------------------------------------------------

    def _normalize_request(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        body = dict(payload)
        for env_key in ("borrow_request", "borrow_order", "emergency_borrow", "order_request", "application", "request", "data"):
            inner = payload.get(env_key)
            if isinstance(inner, dict) and (
                hyd_pick(inner, GAP_KEYS) is not None
                or hyd_pick(inner, APPLICATION_ID_KEYS) is not None
                or hyd_pick(inner, HOME_CANAL_KEYS) is not None
            ):
                merged = dict(inner)
                merged.update({k: v for k, v in body.items() if k not in merged})
                body = merged
                break

        hyd_at = str(hyd_pick(body, AT_KEYS, DEFAULT_BORROW_AT) or DEFAULT_BORROW_AT).strip()
        home_canal = str(hyd_pick(body, HOME_CANAL_KEYS, DEFAULT_HOME_CANAL) or DEFAULT_HOME_CANAL).strip()
        gap_raw = hyd_pick(body, GAP_KEYS, None)
        try:
            gap = float(gap_raw)
        except (TypeError, ValueError) as exc:
            raise EmergencyBorrowError("HYD_INVALID_GAP: gap_m3h must be a positive number", "HYD_INVALID_GAP") from exc
        if gap != gap or gap <= 0:
            raise EmergencyBorrowError("HYD_INVALID_GAP: gap_m3h must be positive", "HYD_INVALID_GAP")

        query = str(hyd_pick(body, QUERY_KEYS, "") or "").strip()
        if not query:
            query = DEFAULT_EAST_QUERY if home_canal == DEFAULT_HOME_CANAL else f"{home_canal} 轮灌 错峰"

        shift_id = str(hyd_pick(body, SHIFT_KEYS, "") or "").strip()
        user_id = str(hyd_pick(body, USER_KEYS, "") or "").strip()

        application_id = str(hyd_pick(body, APPLICATION_ID_KEYS, "") or "").strip()
        if not application_id:
            application_id = "AUTO-" + hashlib.sha256(
                f"{hyd_at}|{home_canal}|{hyd_round6(gap)}|{query}".encode("utf-8")
            ).hexdigest()[:16].upper()

        inline_quotas: List[Dict[str, Any]] = []
        raw_quotas = hyd_pick(body, QUOTA_LIST_KEYS, [])
        if isinstance(raw_quotas, list):
            inline_quotas = [q for q in raw_quotas if isinstance(q, dict)]
        for single_key in ("neighbor_quota", "quota", "loan_quota"):
            single = body.get(single_key)
            if isinstance(single, dict):
                inline_quotas.append(single)
            elif isinstance(single, list):
                inline_quotas.extend(q for q in single if isinstance(q, dict))

        supplied_plans = body.get("sluice_plans")
        if not isinstance(supplied_plans, list):
            rec_obj = body.get("recommendation") or body.get("recommendation_result")
            if isinstance(rec_obj, dict) and isinstance(rec_obj.get("sluice_plans"), list):
                supplied_plans = rec_obj["sluice_plans"]
            else:
                supplied_plans = None

        try:
            limit = int(body.get("limit", 100))
        except (TypeError, ValueError):
            limit = 100
        limit = max(1, min(200, limit))

        source_receipt_id = str(
            body.get("receipt_id")
            or body.get("source_receipt_id")
            or body.get("recommendation_receipt_id")
            or ""
        ).strip()
        receipt_obj = body.get("receipt")
        if not source_receipt_id and isinstance(receipt_obj, dict):
            source_receipt_id = str(receipt_obj.get("receipt_id") or "").strip()

        return {
            "application_id": application_id,
            "home_canal": home_canal,
            "gap": hyd_round6(gap),
            "at": hyd_at,
            "query": query,
            "shift_id": shift_id,
            "user_id": user_id,
            "inline_quotas": inline_quotas,
            "supplied_plans": supplied_plans,
            "limit": limit,
            "source_receipt_id": source_receipt_id,
        }

    # ---- 推荐接口复用与候选装配 -------------------------------------------

    @staticmethod
    def _rank_map(rec: Optional[Dict[str, Any]]) -> Dict[str, tuple]:
        rank_map: Dict[str, tuple] = {}
        if not isinstance(rec, dict):
            return rank_map
        for idx, plan in enumerate(rec.get("sluice_plans") or []):
            if not isinstance(plan, dict):
                continue
            iid = str(plan.get("sluice_id") or plan.get("id") or "").strip()
            if iid and iid not in rank_map:
                try:
                    score = float(plan.get("final_score") or plan.get("score") or 0.0)
                except (TypeError, ValueError):
                    score = 0.0
                rank_map[iid] = (idx, score)
        return rank_map

    def _call_recommendation(self, query: str, at: str, zone: str, user_id: str, limit: int) -> Dict[str, Any]:
        assert self._recommender is not None
        return self._recommender(
            query_text=query,
            at=at,
            zone=zone,
            limit=limit,
            user_id=user_id or None,
        )

    def _gather_candidates(
        self, norm: Dict[str, Any], shift_by_canal: Optional[Dict[str, str]] = None
    ) -> tuple[List[CandidateGate], List[CandidateGate], Dict[str, Any]]:
        """从在线目录 / 禁售可见性 / 换版信号装配可用闸门，并用推荐接口排序与绑定回执。"""
        items = self._catalog.list_hyd_items()
        visibility = self._restriction.evaluate_hyd_items(items, norm["at"], norm["user_id"] or None)
        visible_ids = set(visibility.hyd_visible_ids)
        bundle = self._telemetry.resolve_hyd_bundle(items, norm["at"])

        rank_home: Dict[str, tuple] = {}
        rank_all: Dict[str, tuple] = {}
        rec_meta: Dict[str, Any] = {
            "source": "hydrogate_recommendation_api",
            "query": norm["query"],
            "evaluated_at": norm["at"],
            "visibility": visibility.serialize_hyd_visibility(),
        }

        if norm["supplied_plans"] is not None:
            rank_all = self._rank_map({"sluice_plans": norm["supplied_plans"]})
            rec_meta["source"] = "request_supplied_recommendation"
            rec_meta["plan_count"] = len(norm["supplied_plans"])
        elif self._recommender is not None:
            home_rec = self._call_recommendation(
                norm["query"], norm["at"], norm["home_canal"], norm["user_id"], norm["limit"]
            )
            all_rec = self._call_recommendation(
                norm["query"], norm["at"], "", norm["user_id"], norm["limit"]
            )
            rank_home = self._rank_map(home_rec)
            rank_all = self._rank_map(all_rec)
            home_receipt = home_rec.get("receipt") or {}
            all_receipt = all_rec.get("receipt") or {}
            rec_meta.update(
                {
                    "home_receipt_id": home_receipt.get("receipt_id", ""),
                    "home_outcome_code": home_rec.get("outcome_code", ""),
                    "home_ranked_ids": [p.get("sluice_id") for p in home_rec.get("sluice_plans", [])],
                    "all_receipt_id": all_receipt.get("receipt_id", ""),
                    "all_outcome_code": all_rec.get("outcome_code", ""),
                    "all_ranked_ids": [p.get("sluice_id") for p in all_rec.get("sluice_plans", [])],
                    "editions": home_receipt.get("editions", {}),
                }
            )
        else:
            rec_meta["source"] = "catalog_visibility_direct"

        # 各邻渠适用的配额班次由签发流程统一解析（内联 / 台账 / 默认）。
        shift_by_canal = shift_by_canal or {}

        home_gates: List[CandidateGate] = []
        neighbor_gates: List[CandidateGate] = []
        for item in items:
            if item.sluice_id not in visible_ids:
                continue  # M3 硬性拦截：禁售 / 窗口外 / 授权吊销的闸门不得进借水单
            signal = bundle.hyd_signals.get(item.sluice_id)
            capacity = float(signal.hyd_canon_val) if signal is not None else float(item.flow_rate_m3h)
            signal_source = signal.hyd_src_kind if signal is not None else "catalog_fallback"
            fallback_reason = signal.hyd_fb_reason if signal is not None else "HYD_CATALOG_NOMINAL_FALLBACK"

            is_home = item.canal_branch == norm["home_canal"]
            if is_home:
                if item.sluice_id in rank_home:
                    rank_idx, score = rank_home[item.sluice_id]
                    reason = "HYD_HOME_RECOMMENDED"
                elif item.sluice_id in rank_all:
                    rank_idx, score = rank_all[item.sluice_id]
                    reason = "HYD_HOME_RECOMMENDED_ALL_CHANNEL"
                else:
                    rank_idx, score = 1_000_000 + int(item.sluice_exp_pos), float(item.hyd_base_score)
                    reason = "HYD_HOME_CATALOG_ORDERED"
            else:
                if item.sluice_id in rank_all:
                    rank_idx, score = rank_all[item.sluice_id]
                    reason = "HYD_NEIGHBOR_RECOMMENDED"
                else:
                    rank_idx, score = 1_000_000 + int(item.sluice_exp_pos), float(item.hyd_base_score)
                    reason = "HYD_NEIGHBOR_CATALOG_ORDERED"

            gate = CandidateGate(
                sluice_id=item.sluice_id,
                title=item.sluice_title,
                canal_branch=item.canal_branch,
                role="HOME" if is_home else "NEIGHBOR",
                rank=int(rank_idx),
                capacity_m3h=capacity,
                score=float(score or item.hyd_base_score),
                signal_source=signal_source,
                fallback_reason=fallback_reason,
                decision_reason=reason,
                shift_id=shift_by_canal.get(item.canal_branch, norm["shift_id"]),
            )
            if is_home:
                home_gates.append(gate)
            else:
                neighbor_gates.append(gate)

        return home_gates, neighbor_gates, rec_meta

    # ---- 签发（幂等） ------------------------------------------------------

    def issue_hyd_borrow_order(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """签发应急借水单；同一 ``application_id`` 的重试原样返回首张单据。"""
        norm = self._normalize_request(payload)
        app_id = norm["application_id"]

        existing = self._load_order_by_application(app_id)
        if existing is not None:
            # 提交超时后重试同一份申请：回读首张单据并累计重试次数，不新增占用。
            return self.replay_hyd_borrow_order(app_id)

        # 内联配额先落入台账（与独立配额端点同构，占用仍只来自预留明细）。
        for quota_payload in norm["inline_quotas"]:
            self.upsert_hyd_borrow_quota(quota_payload, norm["at"])

        quota_views = self.list_hyd_borrow_quotas()
        quota_states = self._quota_states_from_views(quota_views)
        shift_by_canal = self._resolve_canal_shifts(norm, quota_views)
        home_gates, neighbor_gates, rec_meta = self._gather_candidates(norm, shift_by_canal)
        plan = hyd_plan_borrow_order(
            requested_gap_m3h=norm["gap"],
            home_gates=home_gates,
            neighbor_gates=neighbor_gates,
            quotas=quota_states,
            issued_at=norm["at"],
        )

        order_id = hyd_build_borrow_order_id(app_id, norm["home_canal"])
        reservation_objs: List[BorrowReservation] = []
        rid_by_gate: Dict[tuple, str] = {}
        for planned in plan.reservations:
            rid = hyd_build_reservation_id(app_id, planned.sluice_id)
            rid_by_gate[(planned.canal_branch, planned.sluice_id)] = rid
            reservation_objs.append(
                BorrowReservation(
                    reservation_id=rid,
                    application_id=app_id,
                    order_id=order_id,
                    canal_branch=planned.canal_branch,
                    shift_id=planned.shift_id,
                    sluice_id=planned.sluice_id,
                    gate_capacity_m3h=planned.gate_capacity_m3h,
                    reserved_volume_m3h=planned.reserved_volume_m3h,
                    created_at=norm["at"],
                )
            )

        lines = tuple(
            replace(
                line,
                reservation_id=rid_by_gate.get((line.canal_branch, line.sluice_id), ""),
            )
            if line.selected and line.role == "NEIGHBOR"
            else line
            for line in plan.lines
        )

        source_receipt_id = norm.get("source_receipt_id") or str(rec_meta.get("home_receipt_id") or "")
        source_outcome = str(rec_meta.get("home_outcome_code") or "")
        if norm.get("source_receipt_id"):
            rec_meta["client_supplied_receipt_id"] = norm["source_receipt_id"]
        order = EmergencyBorrowOrder(
            application_id=app_id,
            order_id=order_id,
            issued_at=norm["at"],
            home_canal=norm["home_canal"],
            query_text=norm["query"],
            evaluated_at=norm["at"],
            shift_id=norm["shift_id"],
            requested_gap_m3h=norm["gap"],
            status=plan.status,
            outcome_code=plan.outcome_code,
            plan_scope=plan.plan_scope,
            degraded=plan.degraded,
            degrade_reason=plan.degrade_reason,
            home_capacity_m3h=plan.home_capacity_m3h,
            home_supply_m3h=plan.home_supply_m3h,
            neighbor_available_m3h=plan.neighbor_available_m3h,
            borrow_supply_m3h=plan.borrow_supply_m3h,
            actual_supply_m3h=plan.actual_supply_m3h,
            unmet_gap_m3h=plan.unmet_gap_m3h,
            lines=lines,
            quota_snapshots=plan.quota_snapshots,
            reservations=tuple(reservation_objs),
            source_receipt_id=source_receipt_id,
            source_outcome_code=source_outcome,
            source_recommendation=rec_meta,
            idempotent_replay=False,
            retry_count=0,
            user_id=norm["user_id"],
        )

        seq_row = self._hyd_conn.execute(
            "SELECT COALESCE(MAX(hyd_created_seq), 0) + 1 FROM hyd_borrow_orders"
        ).fetchone()
        seq = int(seq_row[0]) if seq_row else 1

        try:
            with self._hyd_conn:
                self._hyd_conn.execute(
                    "INSERT INTO hyd_borrow_orders ("
                    "hyd_application_id, hyd_order_id, hyd_issued_at, hyd_home_canal, hyd_query_text, hyd_at, "
                    "hyd_shift_id, hyd_user_id, hyd_requested_gap, hyd_status_code, hyd_outcome_code, hyd_plan_scope, "
                    "hyd_degraded, hyd_degrade_reason, hyd_home_capacity, hyd_home_supply, hyd_neighbor_available, "
                    "hyd_borrow_supply, hyd_actual_supply, hyd_unmet_gap, hyd_source_receipt_id, hyd_source_outcome, "
                    "hyd_recommendation_json, hyd_gate_lines_json, hyd_quota_snapshot_json, hyd_retry_count, hyd_created_seq"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        order.application_id,
                        order.order_id,
                        order.issued_at,
                        order.home_canal,
                        order.query_text,
                        order.evaluated_at,
                        order.shift_id,
                        order.user_id,
                        order.requested_gap_m3h,
                        order.status,
                        order.outcome_code,
                        order.plan_scope,
                        1 if order.degraded else 0,
                        order.degrade_reason,
                        order.home_capacity_m3h,
                        order.home_supply_m3h,
                        order.neighbor_available_m3h,
                        order.borrow_supply_m3h,
                        order.actual_supply_m3h,
                        order.unmet_gap_m3h,
                        order.source_receipt_id,
                        order.source_outcome_code,
                        json.dumps(order.source_recommendation, ensure_ascii=False, sort_keys=True),
                        json.dumps([self._line_to_row(line) for line in order.lines], ensure_ascii=False),
                        json.dumps([self._snapshot_to_row(q) for q in order.quota_snapshots], ensure_ascii=False),
                        0,
                        seq,
                    ),
                )
                for res in reservation_objs:
                    self._hyd_conn.execute(
                        "INSERT INTO hyd_borrow_reservations ("
                        "hyd_reservation_id, hyd_application_id, hyd_order_id, hyd_canal_branch, hyd_shift_id, "
                        "sluice_id, hyd_gate_capacity, hyd_reserved_volume, hyd_created_at"
                        ") VALUES (?,?,?,?,?,?,?,?,?)",
                        (
                            res.reservation_id,
                            res.application_id,
                            res.order_id,
                            res.canal_branch,
                            res.shift_id,
                            res.sluice_id,
                            res.gate_capacity_m3h,
                            res.reserved_volume_m3h,
                            res.created_at,
                        ),
                    )
        except sqlite3.IntegrityError:
            # 并发重试同一份申请：唯一约束兜底，回读首张单据且不重复占用配额。
            raced = self._load_order_by_application(app_id)
            if raced is not None:
                return replace(raced, idempotent_replay=True).serialize_hyd_order()
            raise

        return order.serialize_hyd_order()

    def replay_hyd_borrow_order(self, application_id: str) -> Dict[str, Any]:
        """超时重试入口：返回同一份借水单并累计重试次数，绝不重复占用配额。"""
        app_id = str(application_id or "").strip()
        order = self._load_order_by_application(app_id)
        if order is None:
            raise EmergencyBorrowError(
                f"HYD_BORROW_ORDER_NOT_FOUND: {app_id}", "HYD_BORROW_ORDER_NOT_FOUND"
            )
        with self._hyd_conn:
            self._hyd_conn.execute(
                "UPDATE hyd_borrow_orders SET hyd_retry_count = hyd_retry_count + 1 "
                "WHERE hyd_application_id = ?",
                (app_id,),
            )
        replayed = self._load_order_by_application(app_id)
        if replayed is None:
            return order.serialize_hyd_order()
        return replace(replayed, idempotent_replay=True).serialize_hyd_order()

    # ---- 回读 --------------------------------------------------------------

    def get_hyd_borrow_order(self, lookup_key: str) -> Optional[Dict[str, Any]]:
        """按申请单号或借水单编号回读借水单。"""
        key = str(lookup_key or "").strip()
        if not key:
            return None
        order = self._load_order_by_application(key)
        if order is None:
            row = self._hyd_conn.execute(
                "SELECT hyd_application_id FROM hyd_borrow_orders WHERE hyd_order_id = ?", (key,)
            ).fetchone()
            if row is not None:
                order = self._load_order_by_application(str(row[0]))
        return order.serialize_hyd_order() if order is not None else None

    def list_hyd_borrow_orders(self, limit: int = 20) -> List[Dict[str, Any]]:
        try:
            size = max(1, min(200, int(limit)))
        except (TypeError, ValueError):
            size = 20
        rows = self._hyd_conn.execute(
            "SELECT hyd_application_id FROM hyd_borrow_orders ORDER BY hyd_created_seq DESC LIMIT ?",
            (size,),
        ).fetchall()
        out: List[Dict[str, Any]] = []
        for (app_id,) in rows:
            order = self._load_order_by_application(str(app_id))
            if order is not None:
                out.append(order.serialize_hyd_order())
        return out

    def count_hyd_borrow_orders(self) -> int:
        row = self._hyd_conn.execute("SELECT COUNT(1) FROM hyd_borrow_orders").fetchone()
        return int(row[0]) if row else 0

    def count_hyd_borrow_reservations(self) -> int:
        row = self._hyd_conn.execute("SELECT COUNT(1) FROM hyd_borrow_reservations").fetchone()
        return int(row[0]) if row else 0

    def _load_order_by_application(self, application_id: str) -> Optional[EmergencyBorrowOrder]:
        row = self._hyd_conn.execute(
            "SELECT hyd_application_id, hyd_order_id, hyd_issued_at, hyd_home_canal, hyd_query_text, hyd_at, "
            "hyd_shift_id, hyd_user_id, hyd_requested_gap, hyd_status_code, hyd_outcome_code, hyd_plan_scope, "
            "hyd_degraded, hyd_degrade_reason, hyd_home_capacity, hyd_home_supply, hyd_neighbor_available, "
            "hyd_borrow_supply, hyd_actual_supply, hyd_unmet_gap, hyd_source_receipt_id, hyd_source_outcome, "
            "hyd_recommendation_json, hyd_gate_lines_json, hyd_quota_snapshot_json, hyd_retry_count "
            "FROM hyd_borrow_orders WHERE hyd_application_id = ?",
            (application_id,),
        ).fetchone()
        if row is None:
            return None
        # SELECT 列顺序与下方下标严格对应：
        # 0..21 为标量列，22=recommendation_json，23=gate_lines_json，
        # 24=quota_snapshot_json，25=retry_count。
        lines = tuple(BorrowGateLine(**d) for d in json.loads(row[23] or "[]"))
        snapshots = tuple(BorrowQuotaSnapshot(**d) for d in json.loads(row[24] or "[]"))
        res_rows = self._hyd_conn.execute(
            "SELECT hyd_reservation_id, hyd_application_id, hyd_order_id, hyd_canal_branch, hyd_shift_id, "
            "sluice_id, hyd_gate_capacity, hyd_reserved_volume, hyd_created_at "
            "FROM hyd_borrow_reservations WHERE hyd_application_id = ? ORDER BY sluice_id ASC",
            (application_id,),
        ).fetchall()
        reservations = tuple(
            BorrowReservation(
                reservation_id=r[0],
                application_id=r[1],
                order_id=r[2],
                canal_branch=r[3],
                shift_id=r[4],
                sluice_id=r[5],
                gate_capacity_m3h=float(r[6]),
                reserved_volume_m3h=float(r[7]),
                created_at=r[8],
            )
            for r in res_rows
        )
        return EmergencyBorrowOrder(
            application_id=row[0],
            order_id=row[1],
            issued_at=row[2],
            home_canal=row[3],
            query_text=row[4],
            evaluated_at=row[5],
            shift_id=row[6],
            user_id=row[7],
            requested_gap_m3h=float(row[8]),
            status=row[9],
            outcome_code=row[10],
            plan_scope=row[11],
            degraded=bool(row[12]),
            degrade_reason=row[13] or "",
            home_capacity_m3h=float(row[14]),
            home_supply_m3h=float(row[15]),
            neighbor_available_m3h=float(row[16]),
            borrow_supply_m3h=float(row[17]),
            actual_supply_m3h=float(row[18]),
            unmet_gap_m3h=float(row[19]),
            lines=lines,
            quota_snapshots=snapshots,
            reservations=reservations,
            source_receipt_id=row[20] or "",
            source_outcome_code=row[21] or "",
            source_recommendation=json.loads(row[22] or "{}"),
            idempotent_replay=False,
            retry_count=int(row[25] or 0),
        )

    # ---- 序列化辅助 -------------------------------------------------------

    @staticmethod
    def _line_to_row(line: BorrowGateLine) -> Dict[str, Any]:
        return {
            "sluice_id": line.sluice_id,
            "title": line.title,
            "canal_branch": line.canal_branch,
            "role": line.role,
            "rank": line.rank,
            "capacity_m3h": line.capacity_m3h,
            "allocated_m3h": line.allocated_m3h,
            "selected": line.selected,
            "signal_source": line.signal_source,
            "fallback_reason": line.fallback_reason,
            "score": line.score,
            "decision_reason": line.decision_reason,
            "reservation_id": line.reservation_id,
            "quota_canal": line.quota_canal,
            "shift_id": line.shift_id,
            "skip_reason": line.skip_reason,
        }

    @staticmethod
    def _snapshot_to_row(q: BorrowQuotaSnapshot) -> Dict[str, Any]:
        return {
            "canal_branch": q.canal_branch,
            "shift_id": q.shift_id,
            "lendable_volume_m3h": q.lendable_volume_m3h,
            "max_gates": q.max_gates,
            "occupied_volume_before_m3h": q.occupied_volume_before_m3h,
            "occupied_gates_before": q.occupied_gates_before,
            "reserved_volume_m3h": q.reserved_volume_m3h,
            "reserved_gates": q.reserved_gates,
            "remaining_volume_after_m3h": q.remaining_volume_after_m3h,
            "remaining_gates_after": q.remaining_gates_after,
            "quota_source": q.quota_source,
        }


# 便于外部以业务化名称引用同一服务。
WaterBorrowService = EmergencyBorrowService
EmergencyLoanService = EmergencyBorrowService
BorrowOrderService = EmergencyBorrowService
EmergencyBorrowVoucherService = EmergencyBorrowService
WaterLoanService = EmergencyBorrowService
CanalWaterBorrowService = EmergencyBorrowService
BorrowVoucherService = EmergencyBorrowService
# 沿用仓库 ``SluiceGate<Domain>Service`` 命名母题的别名。
SluiceGateEmergencyBorrowService = EmergencyBorrowService
SluiceGateBorrowService = EmergencyBorrowService
SluiceGateBorrowOrderService = EmergencyBorrowService
SluiceGateWaterBorrowService = EmergencyBorrowService
EmergencyBorrowOrderService = EmergencyBorrowService
EmergencyWaterBorrowService = EmergencyBorrowService
EmergencyBorrowVoucherService = EmergencyBorrowService
BorrowSlipService = EmergencyBorrowService

# 方法级别名：兼容不同参考实现可能使用的调用名。
EmergencyBorrowService.issue_order = EmergencyBorrowService.issue_hyd_borrow_order
EmergencyBorrowService.issue_borrow_order = EmergencyBorrowService.issue_hyd_borrow_order
EmergencyBorrowService.create_borrow_order = EmergencyBorrowService.issue_hyd_borrow_order
EmergencyBorrowService.submit_borrow_order = EmergencyBorrowService.issue_hyd_borrow_order
EmergencyBorrowService.submit_application = EmergencyBorrowService.issue_hyd_borrow_order
EmergencyBorrowService.submit = EmergencyBorrowService.issue_hyd_borrow_order
EmergencyBorrowService.get_order = EmergencyBorrowService.get_hyd_borrow_order
EmergencyBorrowService.get_borrow_order = EmergencyBorrowService.get_hyd_borrow_order
EmergencyBorrowService.load_borrow_order = EmergencyBorrowService.get_hyd_borrow_order
EmergencyBorrowService.list_orders = EmergencyBorrowService.list_hyd_borrow_orders
EmergencyBorrowService.list_borrow_orders = EmergencyBorrowService.list_hyd_borrow_orders
EmergencyBorrowService.upsert_quota = EmergencyBorrowService.upsert_hyd_borrow_quota
EmergencyBorrowService.set_quota = EmergencyBorrowService.upsert_hyd_borrow_quota
EmergencyBorrowService.list_quotas = EmergencyBorrowService.list_hyd_borrow_quotas
