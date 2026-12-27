"""A stateful fake TMS for orchestrator tests. Mirrors the sandbox behaviour verified by probing it:
Idempotency-Key dedupe, Sunday and window rules, pincode valid/serviceable, address, prepaid, RTO, opt-out."""

from __future__ import annotations

import json
from datetime import date, timedelta

import httpx

from ndr_rescue_agent.tms import TmsClient
from ndr_rescue_agent.tms.limits import CircuitBreaker, KeyState, TokenBucket

BASE = "https://tms.test"


class FakeTms:
    def __init__(self, today: date) -> None:
        self.today = today
        self.shipments: dict[str, dict] = {}
        self.timeline: dict[str, list[str]] = {}
        self.seen_keys: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.write_calls: list[tuple[str, str, dict]] = []
        self.fail_next = 0
        self.drop_write_responses = 0
        self.unserviceable = {"999999"}
        self.invalid = {"000000"}
        self.ndrs: list[dict] = []          # open NDR feed, served paginated
        self.valid_keys: set[str] | None = None   # None = accept any key
        self.page_fail_once: set[int] = set()

    def ship(self, awb: str) -> dict:
        if awb not in self.shipments:
            self.shipments[awb] = {
                "awb": awb, "status": "NDR", "next_attempt": None, "payment_mode": "COD", "opted_out": False,
                "address": {"line1": "Old house", "city": "Pune", "pincode": "411001"},
            }
            self.timeline[awb] = ["DELIVERY_FAILED"]
        return self.shipments[awb]

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        if self.valid_keys is not None and request.headers.get("Authorization", "").removeprefix("Bearer ") not in self.valid_keys:
            return httpx.Response(401, json={"error": {"code": "UNAUTHORIZED", "message": "Missing or invalid API key"}})
        if self.fail_next > 0:
            self.fail_next -= 1
            return httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "Upstream timeout"}})
        if request.method == "GET" and path == "/v1/ndr":
            params = request.url.params
            if "awb" in params:
                rows = [n for n in self.ndrs if n["awb"] == params["awb"]]
                return httpx.Response(200, json={"data": rows, "page": 1, "per_page": 50, "total": len(rows), "next_page": None})
            page, per = int(params.get("page", "1")), int(params.get("per_page", "50"))
            if page in self.page_fail_once:
                self.page_fail_once.discard(page)
                return httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "Upstream timeout"}})
            chunk = self.ndrs[(page - 1) * per: page * per]
            more = page * per < len(self.ndrs)
            return httpx.Response(200, json={"data": chunk, "page": page, "per_page": per, "total": len(self.ndrs), "next_page": page + 1 if more else None})
        if request.method == "GET" and path.startswith("/v1/pincodes/"):
            pin = path.rsplit("/", 1)[1]
            valid = len(pin) == 6 and pin.isdigit() and pin not in self.invalid
            return httpx.Response(200, json={"pincode": pin, "valid": valid, "serviceable": valid and pin not in self.unserviceable})
        if request.method == "GET" and path.startswith("/v1/shipments/"):
            awb = path.rsplit("/", 1)[1]
            return httpx.Response(200, json={**self.ship(awb), "timeline": [{"event": e} for e in self.timeline[awb]]})
        if request.method == "POST" and path.startswith("/v1/shipments/"):
            _, _, _, awb, action = path.split("/")
            body = json.loads(request.content or b"{}")
            key = request.headers.get("Idempotency-Key")
            sh = self.ship(awb)
            if key and key in self.seen_keys:
                result = self.seen_keys[key]
            else:
                if action == "reattempt":
                    d = date.fromisoformat(body["date"])
                    if d < self.today or d > self.today + timedelta(days=3) or d.weekday() == 6:
                        return httpx.Response(422, json={"error": {"code": "INVALID_DATE", "message": "bad date"}})
                    sh["next_attempt"] = {"date": body["date"], "slot": body["slot"]}
                    sh["status"] = "REATTEMPT_SCHEDULED"
                    self.timeline[awb].append("REATTEMPT_SCHEDULED")
                elif action == "address":
                    sh["address"] = {k: v for k, v in body.items() if v is not None}
                    self.timeline[awb].append("ADDRESS_UPDATED")
                elif action == "payment-mode":
                    sh["payment_mode"] = "PREPAID_PENDING"
                    self.timeline[awb].append("PAYMENT_LINK_SENT")
                elif action == "rto":
                    sh["status"] = "RTO_CONFIRMED"
                    self.timeline[awb].append("RTO_CONFIRMED")
                elif action == "opt-out":
                    sh["opted_out"] = True
                    self.timeline[awb].append("OPTED_OUT")
                self.write_calls.append((awb, action, body))
                result = dict(sh)
                if key:
                    self.seen_keys[key] = result
            if self.drop_write_responses > 0:
                self.drop_write_responses -= 1
                return httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "Upstream timeout"}})
            return httpx.Response(200, json=result)
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND"}})

    def factory(self):
        async def no_sleep(_: float) -> None:
            return None

        def make(api_key: str) -> TmsClient:
            state = KeyState(bucket=TokenBucket(24, burst=10_000), breaker=CircuitBreaker(5, 30.0))
            return TmsClient(BASE, api_key, transport=httpx.MockTransport(self.handler), sleep=no_sleep, state=state)

        return make

    def writes(self, awb: str, action: str | None = None) -> list[tuple[str, dict]]:
        return [(a, b) for w, a, b in self.write_calls if w == awb and (action is None or a == action)]


def make_ndr(i: int, reason: str, *, remark: str = "", lang: str | None = None, city: str = "Pune", brand: str = "Wakefit") -> dict:
    return {
        "ndr_id": f"NDRT{i:05d}", "awb": f"DLVT{i:05d}", "brand": brand, "reason_code": reason,
        "courier_remark": remark, "attempt_no": 1, "attempted_at": "2026-12-21T05:00:00.000Z", "payment_mode": "COD",
        "cod_amount": 499, "customer": {"name": "Kavya Sharma", "phone": f"9{i:09d}"[:10], "preferred_language": lang},
        "address": {"line1": "108, Civil Lines", "city": city, "pincode": "411001"}, "items": [],
    }
