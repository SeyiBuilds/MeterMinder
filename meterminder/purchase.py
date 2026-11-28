"""Executes an approved plan: verify, pay, settle. Never buys twice.

Order of operations for a buy:
  1. Settle any earlier purchase that is still unresolved (requery only, no new spend).
  2. Run the policy engine. Anything but ALLOW stops here.
  3. Check the kill switch, verify the meter, check the kill switch again.
  4. Write the attempt to the ledger BEFORE calling pay (write-ahead). If the process
     dies mid-call, the next run finds the attempt and requeries it instead of buying again.
  5. Pay with a fresh request_id. On pending, timeout or an odd reply, requery that same
     request_id with backoff. Only a terminal answer is written as the result.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from meterminder import ledger as ledger_mod
from meterminder import policy
from meterminder.config import Config
from meterminder.ledger import Ledger
from meterminder.vtpass import Outcome, PayResult, VTpassClient, new_request_id

Log = Callable[[str, str, dict[str, Any]], None]  # (kind, actor, data)


def _no_log(kind: str, actor: str, data: dict[str, Any]) -> None:
    return None


@dataclass
class Report:
    decision: policy.Decision | None = None
    result: PayResult | None = None
    settled: list[PayResult] = field(default_factory=list)
    stopped_by_kill: bool = False
    note: str = ""

    @property
    def delivered(self) -> bool:
        return self.result is not None and self.result.outcome is Outcome.DELIVERED


class Purchaser:
    def __init__(
        self,
        cfg: Config,
        client: VTpassClient,
        ledger: Ledger,
        is_killed: Callable[[], bool],
        log: Log = _no_log,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        requery_delays: tuple[float, ...] = (2, 4, 8),
        not_found_grace: timedelta = timedelta(minutes=60),
    ):
        self.cfg = cfg
        self.client = client
        self.ledger = ledger
        self.is_killed = is_killed
        self.log = log
        self.sleep = sleep
        self.now = now
        self.requery_delays = requery_delays
        self.not_found_grace = not_found_grace
        self.buys_this_run = 0

    # Settling earlier purchases.

    def _record_result(self, r: PayResult, amount_ngn: int) -> None:
        self.ledger.append(
            ledger_mod.RESULT,
            {
                "request_id": r.request_id,
                "outcome": r.outcome.value,
                "amount_ngn": amount_ngn,
                "code": r.code,
                "units": r.units,
                "token_last4": r.token_last4,
                "message": r.message,
            },
            now=self.now(),
        )

    def settle_unresolved(self) -> list[PayResult]:
        settled = []
        for attempt in self.ledger.unresolved():
            self.log("tool_call", "agent", {"tool": "vtpass.requery", "request_id": attempt.request_id, "why": "unresolved from earlier"})
            r = self.client.requery(attempt.request_id)
            self.log("tool_result", "vtpass", {"tool": "vtpass.requery", "outcome": r.outcome.value, "code": r.code, "message": r.message})
            if r.outcome is Outcome.NOT_FOUND and self.now() - attempt.ts >= self.not_found_grace:
                r = PayResult(Outcome.FAILED, r.request_id, r.code, f"VTpass has no record after {self.not_found_grace}; treated as never charged")
            if r.outcome.terminal:
                self._record_result(r, attempt.amount_ngn)
                settled.append(r)
        return settled

    # Policy context.

    def context(self, approval: policy.Approval | None = None, need_verified: bool = True) -> policy.Context:
        now = self.now()
        report = self.ledger.verify()
        ok = report.ok
        return policy.Context(
            now=now,
            month_committed_ngn=self.ledger.month_committed_ngn(now) if ok else 0,
            last_purchase_at=self.ledger.last_purchase_at() if ok else None,
            unresolved_count=len(self.ledger.unresolved()) if ok else 0,
            buys_this_run=self.buys_this_run,
            killed=self.is_killed(),
            ledger_ok=ok,
            approval=approval,
            need_verified=need_verified,
        )

    def rules(self) -> policy.Rules:
        return policy.Rules(
            limits=self.cfg.limits,
            allowed_meters=self.cfg.allowed_meters,
            authorized_ids=self.cfg.authorized_ids,
            owner_id=self.cfg.owner_id,
        )

    # The buy path.

    def execute(self, plan: policy.Plan, approval: policy.Approval | None = None, need_verified: bool = True) -> Report:
        report = Report()
        if self.ledger.verify().ok:
            report.settled = self.settle_unresolved()

        decision = policy.evaluate(plan, self.context(approval, need_verified), self.rules())
        report.decision = decision
        self.log("policy", "code", decision.as_dict())
        if decision.verdict is not policy.Verdict.ALLOW:
            return report

        if self.is_killed():
            report.stopped_by_kill = True
            self.log("kill", "human", {"stage": "before verify"})
            return report

        meter = self.cfg.meter
        self.log("tool_call", "agent", {"tool": "vtpass.verify_meter", "meter": meter.number})
        verify = self.client.verify_meter(meter)
        self.log("tool_result", "vtpass", {"tool": "vtpass.verify_meter", "ok": verify.ok, "message": verify.message})
        if not verify.ok:
            report.note = verify.message
            return report

        if self.is_killed():
            report.stopped_by_kill = True
            self.log("kill", "human", {"stage": "before pay"})
            return report

        amount = decision.amount_ngn
        request_id = new_request_id(self.now())
        self.ledger.append(
            ledger_mod.ATTEMPT,
            {"request_id": request_id, "amount_ngn": amount, "meter": meter.number, "reason": plan.reason},
            now=self.now(),
        )
        self.buys_this_run += 1
        self.log("tool_call", "agent", {"tool": "vtpass.pay", "request_id": request_id, "amount_ngn": amount})
        result = self.client.pay(meter, amount, request_id)
        self.log("tool_result", "vtpass", {"tool": "vtpass.pay", "outcome": result.outcome.value, "code": result.code, "message": result.message})

        for delay in self.requery_delays:
            if result.outcome.terminal:
                break
            if self.is_killed():
                report.stopped_by_kill = True
                self.log("kill", "human", {"stage": "during requery; purchase left unresolved for the next run to settle"})
                break
            self.sleep(delay)
            self.log("tool_call", "agent", {"tool": "vtpass.requery", "request_id": request_id, "after_s": delay})
            result = self.client.requery(request_id)
            self.log("tool_result", "vtpass", {"tool": "vtpass.requery", "outcome": result.outcome.value, "code": result.code, "message": result.message})

        if result.outcome.terminal:
            self._record_result(result, amount)
        else:
            report.note = "purchase not confirmed yet; it stays unresolved and will be requeried next run, no new buy until then"
            self.log("alert", "agent", {"message": report.note, "request_id": request_id})
        report.result = result
        return report
