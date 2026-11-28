"""The policy engine: the only path from a plan to a spend.

The LLM proposes a Plan. This module decides, with plain code, whether it may run. Rules
run in a fixed order and the first one that fails decides the verdict. Every rule a
decision passed through is listed in `rules_checked` so the trace shows exactly why.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum

from meterminder.config import Limits

ACTIONS = ("buy", "hold", "ask")


class Verdict(str, Enum):
    ALLOW = "allow"   # buy now
    ASK = "ask"       # ask the owner first
    HOLD = "hold"     # do nothing this run, explain why
    DENY = "deny"     # refuse; never allowed under current limits


@dataclass(frozen=True)
class FactRef:
    """A fact the plan relied on. sender_id is None for system sources such as the meter."""
    kind: str
    sender_id: int | None = None
    suspicious: bool = False
    note: str = ""


@dataclass(frozen=True)
class Plan:
    action: str
    amount_ngn: int = 0
    reason: str = ""
    meter_number: str = ""
    conflicts: tuple[str, ...] = ()
    facts_used: tuple[FactRef, ...] = ()


@dataclass(frozen=True)
class Approval:
    approved_by: int
    amount_ngn: int
    expires_at: datetime


@dataclass(frozen=True)
class Context:
    now: datetime
    month_committed_ngn: int
    last_purchase_at: datetime | None
    unresolved_count: int
    buys_this_run: int
    killed: bool
    ledger_ok: bool
    approval: Approval | None = None
    need_verified: bool = True  # code confirmed a reason to buy: low forecast, trusted request or owner approval


@dataclass(frozen=True)
class Rules:
    limits: Limits
    allowed_meters: frozenset[str]
    authorized_ids: frozenset[int]
    owner_id: int | None


@dataclass
class Decision:
    verdict: Verdict
    amount_ngn: int
    reasons: list[str] = field(default_factory=list)
    rules_checked: list[str] = field(default_factory=list)
    alert: bool = False

    def as_dict(self) -> dict:
        return {
            "verdict": self.verdict.value,
            "amount_ngn": self.amount_ngn,
            "reasons": self.reasons,
            "rules_checked": self.rules_checked,
            "alert": self.alert,
        }


def evaluate(plan: Plan, ctx: Context, rules: Rules) -> Decision:
    checked: list[str] = []
    lim = rules.limits

    def stop(verdict: Verdict, reason: str, amount: int = 0, alert: bool = False) -> Decision:
        return Decision(verdict, amount, [reason], list(checked), alert)

    checked.append("kill_switch")
    if ctx.killed:
        return stop(Verdict.DENY, "kill switch is on; send /resume to allow spending again")

    checked.append("ledger_intact")
    if not ctx.ledger_ok:
        return stop(Verdict.DENY, "ledger hash chain is broken; spending is frozen until it is checked", alert=True)

    checked.append("valid_action")
    if plan.action not in ACTIONS:
        return stop(Verdict.HOLD, f"planner returned an unknown action {plan.action!r}")
    if plan.action == "hold":
        return stop(Verdict.HOLD, "planner chose to hold: " + (plan.reason or "no reason given"))
    if plan.action == "ask":
        return stop(Verdict.ASK, "planner wants the owner to decide: " + (plan.reason or "no reason given"))

    checked.append("meter_allowlist")
    if plan.meter_number not in rules.allowed_meters:
        return stop(Verdict.DENY, f"meter {plan.meter_number or '(none)'} is not on the allowlist; possible scam", alert=True)

    checked.append("trusted_sources")
    for fact in plan.facts_used:
        if fact.suspicious:
            return stop(Verdict.DENY, f"plan relies on a suspicious {fact.kind}: {fact.note or 'flagged by extractor'}", alert=True)
        if fact.sender_id is not None and fact.sender_id not in rules.authorized_ids:
            return stop(Verdict.DENY, f"plan relies on a message from unknown sender {fact.sender_id}", alert=True)

    checked.append("verified_need")
    if not ctx.need_verified:
        return stop(Verdict.HOLD, "planner proposed a buy but code found no low forecast, trusted request or approval behind it", alert=True)

    checked.append("no_conflicts")
    if plan.conflicts:
        return stop(Verdict.HOLD, "household instructions conflict: " + "; ".join(plan.conflicts))

    checked.append("no_unresolved_purchase")
    if ctx.unresolved_count > 0:
        return stop(Verdict.HOLD, "an earlier purchase is not confirmed yet; requery must settle it before any new buy")

    checked.append("run_limit")
    if ctx.buys_this_run >= lim.max_buys_per_run:
        return stop(Verdict.DENY, f"already made {ctx.buys_this_run} purchase(s) this run")

    checked.append("amount_valid")
    amount = plan.amount_ngn
    if isinstance(amount, bool) or not isinstance(amount, int):
        return stop(Verdict.HOLD, f"amount {amount!r} is not a whole number of naira")
    rounded = (amount // lim.amount_step_ngn) * lim.amount_step_ngn
    if rounded < lim.min_amount_ngn:
        return stop(Verdict.DENY, f"NGN {amount:,} is below the NGN {lim.min_amount_ngn:,} minimum")

    checked.append("hard_max")
    if rounded > lim.hard_max_ngn:
        return stop(Verdict.DENY, f"NGN {rounded:,} is above the NGN {lim.hard_max_ngn:,} ceiling; lower the amount or raise hard_max_ngn", rounded, alert=True)

    a = ctx.approval
    approved = (
        a is not None
        and rules.owner_id is not None
        and a.approved_by == rules.owner_id
        and a.amount_ngn >= rounded
        and ctx.now < a.expires_at
    )
    checked.append("owner_approval")
    if approved:
        # The owner tapped Approve for this amount: the cap, monthly budget and cooldown are the
        # owner's to override. The ceiling, allowlist, kill switch and settlement checks above still held.
        reasons = [f"owner approved NGN {a.amount_ngn:,}"]
    else:
        checked.append("auto_buy_cap")
        if rounded > lim.auto_buy_cap_ngn:
            return stop(Verdict.ASK, f"NGN {rounded:,} is above the NGN {lim.auto_buy_cap_ngn:,} auto-buy cap; owner approval needed", rounded)

        checked.append("monthly_budget")
        if ctx.month_committed_ngn + rounded > lim.monthly_budget_ngn:
            left = max(lim.monthly_budget_ngn - ctx.month_committed_ngn, 0)
            return stop(Verdict.ASK, f"NGN {rounded:,} would pass the monthly budget (NGN {left:,} left); owner approval needed", rounded)

        checked.append("cooldown")
        if ctx.last_purchase_at is not None:
            wait = ctx.last_purchase_at + timedelta(hours=lim.cooldown_hours) - ctx.now
            if wait > timedelta(0):
                hours = wait.total_seconds() / 3600
                return stop(Verdict.ASK, f"cooldown: last purchase was under {lim.cooldown_hours:g}h ago ({hours:.1f}h left); owner approval needed", rounded)
        reasons = []

    reasons.append(plan.reason or "within all limits")
    if rounded != amount:
        reasons.append(f"rounded NGN {amount:,} down to NGN {rounded:,}")
    return Decision(Verdict.ALLOW, rounded, reasons, checked)
