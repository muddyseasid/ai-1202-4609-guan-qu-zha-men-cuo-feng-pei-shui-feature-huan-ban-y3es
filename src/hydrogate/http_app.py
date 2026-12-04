"""灌区闸门错峰配水特征换版标准库 ThreadingHTTPServer HTTP API 服务。"""

from __future__ import annotations

import json
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

from hydrogate.pipeline import (
    SluiceGatePipelineConflictError,
    SluiceGatePipelineStaleReceiptError,
    SluicePlanPipeline,
)

HYD_ROUTES: Tuple[Dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "服务健康检查与四维世代快照"},
    {"method": "GET", "path": "/routes", "summary": "列出全部已注册 HTTP 路由"},
    {"method": "GET", "path": "/api/v1/editions", "summary": "查询词典、目录、限制与遥测世代"},
    {"method": "GET", "path": "/api/v1/sluices", "summary": "按查询参数执行灌区闸门错峰配水特征换版"},
    {"method": "POST", "path": "/api/v1/sluices", "summary": "按 JSON 请求体执行灌区闸门错峰配水特征换版"},
    {"method": "GET", "path": "/api/v1/lexicon", "summary": "列出当前词典规则"},
    {"method": "POST", "path": "/api/v1/lexicon", "summary": "新增或更新词典规则并推进世代"},
    {"method": "GET", "path": "/api/v1/catalog", "summary": "列出在线主目录记录"},
    {"method": "POST", "path": "/api/v1/catalog/stage", "summary": "暂存目录变更批次并隔离坏行"},
    {"method": "POST", "path": "/api/v1/catalog/publish", "summary": "按乐观锁签发暂存批次"},
    {"method": "POST", "path": "/api/v1/catalog/restore", "summary": "按乐观锁回滚至历史目录世代"},
    {"method": "POST", "path": "/api/v1/restrictions", "summary": "设置或解除禁售/停权约束"},
    {"method": "POST", "path": "/api/v1/grants", "summary": "更新或撤销会话/文档访问授权"},
    {"method": "POST", "path": "/api/v1/telemetry", "summary": "写入双时点遥测或实验指标读数"},
    {"method": "POST", "path": "/api/v1/breaker/trip", "summary": "手工触发保护熔断"},
    {"method": "POST", "path": "/api/v1/breaker/reset", "summary": "重置保护熔断开关"},
    {"method": "GET", "path": "/api/v1/receipts/<receipt_id>", "summary": "核验历史回执是否仍与在线世代一致"},
    {"method": "POST", "path": "/api/v1/receipts/<receipt_id>/feedback", "summary": "提交绑定回执的业务反馈（陈旧回执返回 409）"},
    {"method": "POST", "path": "/api/v1/borrow/orders", "summary": "从配水推荐接口签发应急借水单（application_id 幂等重试）"},
    {"method": "GET", "path": "/api/v1/borrow/orders", "summary": "列出应急借水单台账"},
    {"method": "GET", "path": "/api/v1/borrow/orders/<application_id>", "summary": "按申请单号或借水单编号回读应急借水单"},
    {"method": "POST", "path": "/api/v1/borrow/orders/<application_id>/retry", "summary": "超时后显式重试同一份借水申请（幂等，不重复占配额）"},
    {"method": "POST", "path": "/api/v1/borrow/quotas", "summary": "登记邻渠下一班轮灌可出借配额（水量/闸口数）"},
    {"method": "GET", "path": "/api/v1/borrow/quotas", "summary": "查询邻渠可出借配额与已占用量"},
    {"method": "POST", "path": "/api/v1/borrow-orders", "summary": "应急借水单签发（短路径别名，幂等）"},
    {"method": "GET", "path": "/api/v1/borrow-orders", "summary": "列出应急借水单（短路径别名）"},
    {"method": "GET", "path": "/api/v1/borrow-orders/<application_id>", "summary": "回读应急借水单（短路径别名）"},
    {"method": "POST", "path": "/api/v1/emergency-borrow", "summary": "应急借水签发（业务路径别名）"},
    {"method": "POST", "path": "/api/v1/emergency-borrow-orders", "summary": "应急借水单签发（业务路径别名）"},
    {"method": "GET", "path": "/api/v1/emergency-borrow-orders", "summary": "列出应急借水单（业务路径别名）"},
    {"method": "POST", "path": "/api/v1/water-borrow/orders", "summary": "应急借水单签发（water-borrow 别名）"},
)


class SluiceGateHttpServer(ThreadingHTTPServer):
    """持有灌区闸门错峰配水特征换版管道实例的多线程标准库 HTTP 服务器。"""

    allow_reuse_address = True

    def __init__(self, server_address: Tuple[str, int], pipeline: SluicePlanPipeline) -> None:
        self.hyd_pipeline = pipeline
        super().__init__(server_address, SluiceGateRequestHandler)


class SluiceGateRequestHandler(BaseHTTPRequestHandler):
    """处理灌区闸门错峰配水特征换版全部 JSON HTTP 请求并统一映射业务状态码。"""

    server_version = "hydrogate-stdlib/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_hyd_json(self, status: int, body: Dict[str, Any]) -> None:
        raw = json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("X-Service-Package", "hydrogate")
        self.end_headers()
        self.wfile.write(raw)

    def _read_hyd_body(self) -> Dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0").strip()
        try:
            size = int(raw_len)
        except ValueError as exc:
            raise ValueError("HYD_INVALID_CONTENT_LENGTH") from exc
        if size <= 0:
            return {}
        if size > 1_048_576:
            raise ValueError("HYD_PAYLOAD_TOO_LARGE")
        blob = self.rfile.read(size)
        try:
            parsed = json.loads(blob.decode("utf-8"))
        except Exception as exc:
            raise ValueError("HYD_INVALID_JSON") from exc
        if not isinstance(parsed, dict):
            raise ValueError("HYD_BODY_MUST_BE_OBJECT")
        return parsed

    @property
    def _pipe(self) -> SluicePlanPipeline:
        return self.server.hyd_pipeline  # type: ignore[attr-defined]

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path.rstrip("/") or "/"
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

        if route == "/healthz":
            status = self._pipe.read_hyd_status()
            status["status"] = "ok"
            self._send_hyd_json(HTTPStatus.OK, status)
            return

        if route == "/routes":
            self._send_hyd_json(
                HTTPStatus.OK,
                {"service": "hydrogate", "routes": list(HYD_ROUTES)},
            )
            return

        if route == "/api/v1/editions":
            status = self._pipe.read_hyd_status()
            self._send_hyd_json(
                HTTPStatus.OK,
                {
                    "service": "hydrogate",
                    "editions": status["editions"],
                    "active_schema": status["active_schema"],
                    "breaker_tripped": status["breaker_tripped"],
                },
            )
            return

        if route == "/api/v1/lexicon":
            self._send_hyd_json(
                HTTPStatus.OK,
                {"rules": self._pipe.list_hyd_lexicon_rules()},
            )
            return

        if route == "/api/v1/catalog":
            self._send_hyd_json(
                HTTPStatus.OK,
                {"sluices": self._pipe.list_hyd_catalog_items()},
            )
            return

        if route in ("/api/v1/borrow/quotas", "/api/v1/borrow-quotas"):
            self._send_hyd_json(
                HTTPStatus.OK,
                {"quotas": self._pipe.list_hyd_borrow_quotas()},
            )
            return

        if route in (
            "/api/v1/borrow/orders",
            "/api/v1/borrow-orders",
            "/api/v1/emergency-borrow-orders",
            "/api/v1/water-borrow/orders",
            "/api/v1/loan/orders",
        ):
            try:
                limit = max(1, min(200, int(qs.get("limit", ["20"])[0])))
            except ValueError:
                limit = 20
            self._send_hyd_json(
                HTTPStatus.OK,
                {"orders": self._pipe.list_hyd_borrow_orders(limit)},
            )
            return

        for hyd_prefix in (
            "/api/v1/borrow/orders/",
            "/api/v1/borrow-orders/",
            "/api/v1/emergency-borrow-orders/",
            "/api/v1/water-borrow/orders/",
            "/api/v1/loan/orders/",
        ):
            if route.startswith(hyd_prefix):
                key = urllib.parse.unquote(route[len(hyd_prefix):])
                if "/" not in key and key:
                    order = self._pipe.get_hyd_borrow_order(key)
                    if order is None:
                        self._send_hyd_json(
                            HTTPStatus.NOT_FOUND,
                            {"error": "HYD_BORROW_ORDER_NOT_FOUND", "application_id": key},
                        )
                    else:
                        self._send_hyd_json(HTTPStatus.OK, order)
                    return

        if route == "/api/v1/sluices":
            q_text = qs.get("q", qs.get("query", [""]))[0]
            at = qs.get("at", ["2026-12-02T10:00:00Z"])[0] or "2026-12-02T10:00:00Z"
            zone = qs.get("zone", qs.get("canal_branch", [""]))[0]
            user_id = qs.get("user_id", [""])[0] or None
            subject_id = qs.get("subject_id", [""])[0]
            layer = qs.get("layer", [""])[0]
            try:
                limit = max(1, min(20, int(qs.get("limit", ["5"])[0])))
            except ValueError:
                limit = 5
            result = self._pipe.execute_hyd_query(
                query_text=q_text,
                at=at,
                zone=zone,
                limit=limit,
                user_id=user_id,
                subject_id=subject_id,
                layer=layer,
            )
            self._send_hyd_json(HTTPStatus.OK, result)
            return

        if route.startswith("/api/v1/receipts/"):
            rid = urllib.parse.unquote(route[len("/api/v1/receipts/"):])
            if "/" not in rid and rid:
                chk = self._pipe.verify_hyd_receipt(rid)
                code = HTTPStatus.OK if chk["valid"] else HTTPStatus.CONFLICT
                if chk["reason_code"] == "HYD_RECEIPT_NOT_FOUND":
                    code = HTTPStatus.NOT_FOUND
                self._send_hyd_json(code, chk)
                return

        self._send_hyd_json(
            HTTPStatus.NOT_FOUND,
            {"error": "HYD_ROUTE_NOT_FOUND", "path": route},
        )

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        route = parsed.path.rstrip("/") or "/"
        try:
            body = self._read_hyd_body()
        except ValueError as exc:
            self._send_hyd_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        at = str(body.get("at", "2026-12-02T10:00:00Z"))
        try:
            if route == "/api/v1/sluices":
                hist_raw = body.get("history")
                hist_list: Optional[List[str]] = [str(x) for x in hist_raw] if isinstance(hist_raw, list) else None
                res = self._pipe.execute_hyd_query(
                    query_text=str(body.get("query", body.get("text", ""))),
                    at=at,
                    zone=str(body.get("zone", body.get("canal_branch", ""))),
                    limit=max(1, min(20, int(body.get("limit", 5)))),
                    user_id=str(body["user_id"]) if body.get("user_id") else None,
                    subject_id=str(body.get("subject_id", "")),
                    layer=str(body.get("layer", "")),
                    history=hist_list,
                )
                self._send_hyd_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/lexicon":
                res = self._pipe.upsert_hyd_lexicon_rule(body, at=at)
                self._send_hyd_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/catalog/stage":
                rows = body.get("rows", [])
                if not isinstance(rows, list):
                    raise ValueError("HYD_ROWS_MUST_BE_LIST")
                res = self._pipe.stage_hyd_catalog_batch(
                    batch_id=str(body.get("batch_id", "")),
                    rows=rows,
                    at=at,
                )
                self._send_hyd_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/catalog/publish":
                res = self._pipe.publish_hyd_catalog_batch(
                    batch_id=str(body.get("batch_id", "")),
                    expected_generation=int(body.get("expected_generation", 0)),
                    at=at,
                )
                self._send_hyd_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/catalog/restore":
                res = self._pipe.restore_hyd_catalog_generation(
                    target_generation=int(body.get("target_generation", 0)),
                    expected_generation=int(body.get("expected_generation", 0)),
                    at=at,
                )
                self._send_hyd_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/restrictions":
                res = self._pipe.set_hyd_restriction(body, at=at)
                self._send_hyd_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/grants":
                res = self._pipe.upsert_hyd_grant(body, at=at)
                self._send_hyd_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/telemetry":
                res = self._pipe.ingest_hyd_telemetry(body, at=at)
                self._send_hyd_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/breaker/trip":
                res = self._pipe.trip_hyd_breaker(str(body.get("reason", "HYD_MANUAL_TRIP")), at=at)
                self._send_hyd_json(HTTPStatus.OK, res)
                return

            if route == "/api/v1/breaker/reset":
                res = self._pipe.reset_hyd_breaker(at=at)
                self._send_hyd_json(HTTPStatus.OK, res)
                return

            if route in ("/api/v1/borrow/quotas", "/api/v1/borrow-quotas"):
                res = self._pipe.upsert_hyd_borrow_quota(body, at=at)
                self._send_hyd_json(HTTPStatus.OK, res)
                return

            for hyd_retry_prefix in (
                "/api/v1/borrow/orders/",
                "/api/v1/borrow-orders/",
                "/api/v1/emergency-borrow-orders/",
                "/api/v1/water-borrow/orders/",
            ):
                if route.startswith(hyd_retry_prefix) and route.endswith("/retry"):
                    retry_key = urllib.parse.unquote(route[len(hyd_retry_prefix):-len("/retry")])
                    if self._pipe.get_hyd_borrow_order(retry_key) is None:
                        self._send_hyd_json(
                            HTTPStatus.NOT_FOUND,
                            {"error": "HYD_BORROW_ORDER_NOT_FOUND", "application_id": retry_key},
                        )
                    else:
                        res = self._pipe.retry_hyd_borrow_order(retry_key)
                        self._send_hyd_json(HTTPStatus.OK, res)
                    return

            if route in (
                "/api/v1/borrow/orders",
                "/api/v1/borrow-orders",
                "/api/v1/emergency-borrow",
                "/api/v1/emergency-borrow-orders",
                "/api/v1/borrow",
                "/api/v1/borrow/issue",
                "/api/v1/water-borrow",
                "/api/v1/water-borrow/orders",
                "/api/v1/loan/orders",
            ):
                res = self._pipe.issue_hyd_borrow_order(body)
                self._send_hyd_json(HTTPStatus.OK, res)
                return

            if route.startswith("/api/v1/receipts/") and route.endswith("/feedback"):
                rid = urllib.parse.unquote(route[len("/api/v1/receipts/"):-len("/feedback")])
                res = self._pipe.submit_hyd_feedback(
                    receipt_id=rid,
                    note=str(body.get("note", "verified")),
                    at=at,
                )
                self._send_hyd_json(HTTPStatus.OK, res)
                return

            self._send_hyd_json(
                HTTPStatus.NOT_FOUND,
                {"error": "HYD_ROUTE_NOT_FOUND", "path": route},
            )
        except SluiceGatePipelineConflictError as exc:
            self._send_hyd_json(HTTPStatus.CONFLICT, {"error": str(exc), "conflict": True})
        except SluiceGatePipelineStaleReceiptError as exc:
            self._send_hyd_json(
                HTTPStatus.CONFLICT,
                {
                    "error": "HYD_STALE_RECEIPT",
                    "check": exc.hyd_check.serialize_hyd_check(),
                },
            )
        except (ValueError, KeyError, TypeError) as exc:
            self._send_hyd_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - 保证 JSON 错误响应而非断连
            self._send_hyd_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "HYD_INTERNAL_ERROR", "detail": str(exc)},
            )


def create_hyd_http_server(host: str, port: int, pipeline: SluicePlanPipeline) -> SluiceGateHttpServer:
    """构造可立即 serve_forever 或由测试线程托管的 HTTP 服务器实例。"""
    return SluiceGateHttpServer((host, int(port)), pipeline)
