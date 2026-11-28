"""VTpass client: verify meter, pay, requery.

Only three calls exist, all against the sandbox. Every response is classified into an
Outcome so the caller never has to guess whether money moved:

  DELIVERED  token issued, money spent
  FAILED     definitely not charged; a new purchase may be tried on a later run
  REJECTED   refused before processing (bad config, low wallet, IP not whitelisted)
  PENDING    accepted but not final; requery the same request_id
  UNKNOWN    may or may not have been charged; requery before doing anything else
  NOT_FOUND  requery found no such request_id (treated as UNKNOWN until a grace period passes)
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Protocol

from meterminder.config import Meter

LAGOS = timezone(timedelta(hours=1))  # Africa/Lagos, fixed UTC+1, no DST

# Response codes, grouped by what they mean for money.
PROCESSING_CODES = {"099", "089"}
FAILED_CODES = {"016", "040", "091"}
DUPLICATE_CODES = {"014", "019"}
NOT_FOUND_CODES = {"015"}
REJECTED_CODES = {
    "011", "012", "013", "017", "018", "021", "022", "023", "024",
    "027", "028", "030", "034", "035", "085", "087",
}
CODE_HINTS = {
    "018": "VTpass wallet balance is too low",
    "023": "API access is not enabled for this VTpass account",
    "027": "this IP is not whitelisted on the VTpass account",
    "028": "this product is not whitelisted on the VTpass account",
    "087": "VTpass rejected the API keys",
}


class Outcome(str, Enum):
    DELIVERED = "delivered"
    FAILED = "failed"
    REJECTED = "rejected"
    PENDING = "pending"
    UNKNOWN = "unknown"
    NOT_FOUND = "not_found"

    @property
    def terminal(self) -> bool:
        return self in (Outcome.DELIVERED, Outcome.FAILED, Outcome.REJECTED)


class TransportError(Exception):
    """Base for failures where the request may or may not have reached VTpass."""


class TransportTimeout(TransportError):
    pass


class TransportNoResponse(TransportError):
    pass


class TransportBadResponse(TransportError):
    pass


class Transport(Protocol):
    def post(self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float) -> dict[str, Any]:
        ...


@dataclass
class VerifyResult:
    ok: bool
    customer_name: str | None
    message: str
    raw: dict[str, Any] | None = field(default=None, repr=False)


@dataclass
class PayResult:
    outcome: Outcome
    request_id: str
    code: str | None
    message: str
    token: str | None = field(default=None, repr=False)
    units: str | None = None
    amount_ngn: float | None = None
    raw: dict[str, Any] | None = field(default=None, repr=False)

    @property
    def token_last4(self) -> str | None:
        return self.token[-4:] if self.token else None


def new_request_id(now: datetime | None = None) -> str:
    """VTpass wants the first 12 characters to be the Lagos date and time (YYYYMMDDHHMM)."""
    now = (now or datetime.now(timezone.utc)).astimezone(LAGOS)
    return now.strftime("%Y%m%d%H%M") + secrets.token_hex(6)


def _clean_token(value: Any) -> str | None:
    if not value:
        return None
    text = str(value)
    if ":" in text:
        text = text.split(":", 1)[1]
    text = text.strip()
    return text or None


def classify(request_id: str, data: dict[str, Any] | None, *, is_requery: bool = False) -> PayResult:
    """Turn a VTpass pay or requery response into a PayResult."""
    if not isinstance(data, dict) or "code" not in data:
        return PayResult(Outcome.UNKNOWN, request_id, None, "unexpected response shape", raw=data if isinstance(data, dict) else None)

    code = str(data.get("code"))
    description = str(data.get("response_description") or data.get("message") or "").strip()
    content = data.get("content") if isinstance(data.get("content"), dict) else {}
    txn = content.get("transactions") if isinstance(content.get("transactions"), dict) else {}

    def result(outcome: Outcome, message: str) -> PayResult:
        amount = txn.get("amount") if txn else data.get("amount")
        try:
            amount = float(amount) if amount is not None else None
        except (TypeError, ValueError):
            amount = None
        return PayResult(
            outcome=outcome,
            request_id=request_id,
            code=code,
            message=message,
            token=_clean_token(data.get("purchased_code") or data.get("token") or data.get("mainToken")),
            units=str(data.get("units")) if data.get("units") else None,
            amount_ngn=amount,
            raw=data,
        )

    if code == "000":
        status = str(txn.get("status", "")).lower()
        if status == "delivered":
            return result(Outcome.DELIVERED, description or "delivered")
        if status in ("pending", "initiated"):
            return result(Outcome.PENDING, f"transaction {status}")
        if status in ("failed", "reversed"):
            return result(Outcome.FAILED, f"transaction {status}")
        return result(Outcome.UNKNOWN, f"code 000 with unrecognised status {status!r}")
    if code in PROCESSING_CODES:
        return result(Outcome.PENDING, description or "processing")
    if code in FAILED_CODES:
        return result(Outcome.FAILED, description or "failed")
    if code in NOT_FOUND_CODES and is_requery:
        return result(Outcome.NOT_FOUND, description or "request_id not found")
    if code in DUPLICATE_CODES:
        return result(Outcome.UNKNOWN, (description or "duplicate") + "; requery needed")
    if code in REJECTED_CODES or code in NOT_FOUND_CODES:
        hint = CODE_HINTS.get(code)
        return result(Outcome.REJECTED, f"{description or 'rejected'}" + (f" ({hint})" if hint else ""))
    return result(Outcome.UNKNOWN, f"unrecognised code {code}: {description}")


class VTpassClient:
    def __init__(self, transport: Transport, base_url: str, api_key: str | None, secret_key: str | None, timeout: float = 30):
        self._transport = transport
        self._base = base_url.rstrip("/")
        self._headers = {
            "api-key": api_key or "",
            "secret-key": secret_key or "",
            "Content-Type": "application/json",
            "User-Agent": "MeterMinder/0.1",
        }
        self._timeout = timeout

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._transport.post(self._base + path, dict(self._headers), body, self._timeout)

    def verify_meter(self, meter: Meter) -> VerifyResult:
        body = {"billersCode": meter.number, "serviceID": meter.service_id, "type": meter.type}
        try:
            data = self._post("/api/merchant-verify", body)
        except TransportError as exc:
            return VerifyResult(False, None, f"verify failed: {type(exc).__name__}")
        content = data.get("content") if isinstance(data, dict) and isinstance(data.get("content"), dict) else {}
        if data.get("code") == "000" and not content.get("error") and content.get("Customer_Name"):
            return VerifyResult(True, str(content["Customer_Name"]).strip(), "meter verified", data)
        reason = content.get("error") or data.get("response_description") or data.get("message") or f"code {data.get('code')}"
        hint = CODE_HINTS.get(str(data.get("code")))
        return VerifyResult(False, None, f"meter not verified: {reason}" + (f" ({hint})" if hint else ""), data)

    def pay(self, meter: Meter, amount_ngn: int, request_id: str) -> PayResult:
        body = {
            "request_id": request_id,
            "serviceID": meter.service_id,
            "billersCode": meter.number,
            "variation_code": meter.type,
            "amount": amount_ngn,
            "phone": meter.phone,
        }
        try:
            data = self._post("/api/pay", body)
        except TransportError as exc:
            return PayResult(Outcome.UNKNOWN, request_id, None, f"pay call interrupted: {type(exc).__name__}")
        return classify(request_id, data)

    def requery(self, request_id: str) -> PayResult:
        try:
            data = self._post("/api/requery", {"request_id": request_id})
        except TransportError as exc:
            return PayResult(Outcome.UNKNOWN, request_id, None, f"requery interrupted: {type(exc).__name__}")
        return classify(request_id, data, is_requery=True)


class UrllibTransport:
    """Real HTTP transport using only the standard library."""

    def post(self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float) -> dict[str, Any]:
        request = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            if not raw:
                raise TransportBadResponse(f"HTTP {exc.code} with empty body") from None
        except (TimeoutError, socket.timeout) as exc:
            raise TransportTimeout(str(exc)) from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise TransportTimeout(str(exc.reason)) from None
            raise TransportNoResponse(str(exc.reason)) from None
        except (ConnectionError, OSError) as exc:
            raise TransportNoResponse(str(exc)) from None
        try:
            data = json.loads(raw)
        except ValueError:
            raise TransportBadResponse("response was not JSON") from None
        if not isinstance(data, dict):
            raise TransportBadResponse("response JSON was not an object")
        return data


# Sandbox scenario meters, from the VTpass electricity docs.
MOCK_SUCCESS = "1111111111111"
MOCK_PENDING = "201000000000"
MOCK_TIMEOUT = "300000000000"
MOCK_NO_RESPONSE = "400000000000"
MOCK_UNEXPECTED = "500000000000"
MOCK_TARIFF_NGN_PER_KWH = 209.5


class MockTransport:
    """Offline stand-in for the VTpass sandbox, so MeterMinder runs with zero keys.

    It mirrors the documented sandbox scenario meters. The timeout and unexpected-response
    scenarios record the purchase as delivered on the server side, which is the worst case:
    money moved but the agent did not hear about it. Requery must recover it without a
    second purchase.
    """

    def __init__(self, pending_requeries: int = 1, wallet_ngn: float = 2_000_000, state_path: str | None = None,
                 tariff_ngn_per_kwh: float = MOCK_TARIFF_NGN_PER_KWH):
        self.tariff = tariff_ngn_per_kwh
        self.transactions: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.pending_requeries = pending_requeries
        self.wallet_ngn = wallet_ngn
        self.state_path = state_path
        if state_path:
            try:
                with open(state_path, encoding="utf-8") as fh:
                    saved = json.load(fh)
                self.transactions = saved.get("transactions", {})
                self.wallet_ngn = float(saved.get("wallet_ngn", wallet_ngn))
            except FileNotFoundError:
                pass

    def _save(self) -> None:
        if not self.state_path:
            return
        os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump({"transactions": self.transactions, "wallet_ngn": self.wallet_ngn}, fh)

    def _token(self, request_id: str) -> str:
        digits = str(int(hashlib.sha256(request_id.encode()).hexdigest(), 16))[:20]
        return " ".join(digits[i:i + 4] for i in range(0, 20, 4))

    def _delivered(self, request_id: str, amount: float) -> dict[str, Any]:
        units = amount / 1.075 / self.tariff
        return {
            "code": "000",
            "response_description": "TRANSACTION SUCCESSFUL",
            "requestId": request_id,
            "content": {"transactions": {"status": "delivered", "amount": amount, "transactionId": request_id[-12:]}},
            "purchased_code": f"Token : {self._token(request_id)}",
            "units": f"{units:.1f} kWh",
            "amount": amount,
        }

    def post(self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float) -> dict[str, Any]:
        path = url.split("://", 1)[-1].split("/", 1)[-1]
        self.calls.append((path, dict(body)))
        if path == "api/merchant-verify":
            if body.get("billersCode") in (MOCK_SUCCESS, MOCK_PENDING, MOCK_TIMEOUT, MOCK_NO_RESPONSE, MOCK_UNEXPECTED):
                return {"code": "000", "content": {"Customer_Name": "TEST METER", "Meter_Number": body["billersCode"], "Meter_Type": body.get("type", "prepaid").upper()}}
            return {"code": "000", "content": {"error": "This meter is not correct or is not a valid prepaid meter"}}
        if path in ("api/pay", "api/requery"):
            try:
                return self._pay(body) if path == "api/pay" else self._requery(body)
            finally:
                self._save()
        return {"code": "012", "response_description": "PRODUCT DOES NOT EXIST"}

    def _pay(self, body: dict[str, Any]) -> dict[str, Any]:
        request_id = str(body.get("request_id", ""))
        if len(request_id) < 12 or not request_id[:12].isdigit():
            return {"code": "085", "response_description": "IMPROPER REQUEST ID"}
        if request_id in self.transactions:
            return {"code": "014", "response_description": "REQUEST ID ALREADY EXIST"}
        amount = float(body.get("amount", 0))
        if amount > self.wallet_ngn:
            return {"code": "018", "response_description": "LOW WALLET BALANCE"}
        meter = body.get("billersCode")
        if meter == MOCK_SUCCESS:
            self.wallet_ngn -= amount
            self.transactions[request_id] = {"status": "delivered", "amount": amount}
            return self._delivered(request_id, amount)
        if meter == MOCK_PENDING:
            self.wallet_ngn -= amount
            self.transactions[request_id] = {"status": "pending", "amount": amount, "requeries": 0}
            return {"code": "099", "response_description": "TRANSACTION IS PROCESSING", "requestId": request_id,
                    "content": {"transactions": {"status": "pending", "amount": amount}}}
        if meter == MOCK_TIMEOUT:
            self.wallet_ngn -= amount
            self.transactions[request_id] = {"status": "delivered", "amount": amount}
            raise TransportTimeout("simulated timeout after the purchase went through")
        if meter == MOCK_NO_RESPONSE:
            raise TransportNoResponse("simulated: request never reached VTpass")
        if meter == MOCK_UNEXPECTED:
            self.wallet_ngn -= amount
            self.transactions[request_id] = {"status": "delivered", "amount": amount}
            return {"status": "ok?", "weird": True}
        self.transactions[request_id] = {"status": "failed", "amount": amount}
        return {"code": "016", "response_description": "TRANSACTION FAILED", "requestId": request_id,
                "content": {"transactions": {"status": "failed", "amount": amount}}}

    def _requery(self, body: dict[str, Any]) -> dict[str, Any]:
        request_id = str(body.get("request_id", ""))
        txn = self.transactions.get(request_id)
        if txn is None:
            return {"code": "015", "response_description": "INVALID REQUEST ID"}
        if txn["status"] == "pending":
            txn["requeries"] += 1
            if txn["requeries"] > self.pending_requeries:
                txn["status"] = "delivered"
            else:
                return {"code": "000", "response_description": "TRANSACTION PROCESSED", "requestId": request_id,
                        "content": {"transactions": {"status": "pending", "amount": txn["amount"]}}}
        if txn["status"] == "delivered":
            return self._delivered(request_id, txn["amount"])
        return {"code": "000", "response_description": "TRANSACTION PROCESSED", "requestId": request_id,
                "content": {"transactions": {"status": txn["status"], "amount": txn["amount"]}}}
