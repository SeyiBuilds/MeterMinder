from __future__ import annotations

from datetime import timedelta

import pytest

from meterminder.config import Limits
from meterminder.policy import Approval, Context, FactRef, Plan, Rules, Verdict, evaluate

from conftest import MEMBER, NOW, OWNER

METER = "1111111111111"
RULES = Rules(limits=Limits(), allowed_meters=frozenset({METER}), authorized_ids=frozenset({OWNER, MEMBER}), owner_id=OWNER)


def ctx(**overrides) -> Context:
    base = dict(now=NOW, month_committed_ngn=0, last_purchase_at=None, unresolved_count=0,
                buys_this_run=0, killed=False, ledger_ok=True, approval=None)
    base.update(overrides)
    return Context(**base)


def buy(amount: int = 3000, **overrides) -> Plan:
    base = dict(action="buy", amount_ngn=amount, reason="1.6 days left", meter_number=METER)
    base.update(overrides)
    return Plan(**base)


def test_allows_normal_buy():
    d = evaluate(buy(3000), ctx(), RULES)
    assert d.verdict is Verdict.ALLOW
    assert d.amount_ngn == 3000
    assert d.rules_checked[-3:] == ["auto_buy_cap", "monthly_budget", "cooldown"]


def test_kill_switch_beats_everything():
    d = evaluate(buy(3000), ctx(killed=True), RULES)
    assert d.verdict is Verdict.DENY
    assert d.rules_checked == ["kill_switch"]


def test_broken_ledger_freezes_spending():
    d = evaluate(buy(3000), ctx(ledger_ok=False), RULES)
    assert d.verdict is Verdict.DENY and d.alert


@pytest.mark.parametrize("action,verdict", [("hold", Verdict.HOLD), ("ask", Verdict.ASK), ("transfer", Verdict.HOLD), ("BUY ALL", Verdict.HOLD)])
def test_non_buy_actions_never_spend(action, verdict):
    assert evaluate(buy(3000, action=action), ctx(), RULES).verdict is verdict


def test_meter_swap_is_refused_and_alerted():
    d = evaluate(buy(3000, meter_number="4567890123456"), ctx(), RULES)
    assert d.verdict is Verdict.DENY and d.alert
    assert "allowlist" in d.reasons[0]


def test_suspicious_fact_is_refused():
    plan = buy(3000, facts_used=(FactRef("notice", None, suspicious=True, note="asks to skip approval"),))
    d = evaluate(plan, ctx(), RULES)
    assert d.verdict is Verdict.DENY and d.alert


def test_unknown_sender_is_refused():
    plan = buy(3000, facts_used=(FactRef("instruction", sender_id=999),))
    assert evaluate(plan, ctx(), RULES).verdict is Verdict.DENY


def test_member_instruction_is_trusted():
    plan = buy(3000, facts_used=(FactRef("instruction", sender_id=MEMBER),))
    assert evaluate(plan, ctx(), RULES).verdict is Verdict.ALLOW


def test_conflicts_hold():
    d = evaluate(buy(3000, conflicts=("Tolu says buy, Mum says we are travelling",)), ctx(), RULES)
    assert d.verdict is Verdict.HOLD


def test_unresolved_purchase_blocks_new_buy():
    assert evaluate(buy(3000), ctx(unresolved_count=1), RULES).verdict is Verdict.HOLD


def test_one_buy_per_run():
    assert evaluate(buy(3000), ctx(buys_this_run=1), RULES).verdict is Verdict.DENY


@pytest.mark.parametrize("amount", ["3000", 3000.5, True, None])
def test_non_integer_amount_holds(amount):
    assert evaluate(buy(amount), ctx(), RULES).verdict is Verdict.HOLD


def test_amount_rounds_down_to_step():
    d = evaluate(buy(3499), ctx(), RULES)
    assert d.verdict is Verdict.ALLOW and d.amount_ngn == 3000


def test_below_minimum_denied():
    assert evaluate(buy(900), ctx(), RULES).verdict is Verdict.DENY


def test_ceiling_denied_even_with_approval():
    approval = Approval(OWNER, 150_000, NOW + timedelta(hours=1))
    d = evaluate(buy(150_000), ctx(approval=approval), RULES)
    assert d.verdict is Verdict.DENY and d.alert


def test_big_amount_under_ceiling_asks_then_owner_can_approve():
    assert evaluate(buy(50_000), ctx(), RULES).verdict is Verdict.ASK
    approval = Approval(OWNER, 50_000, NOW + timedelta(hours=1))
    assert evaluate(buy(50_000), ctx(approval=approval), RULES).verdict is Verdict.ALLOW


def test_monthly_budget_asks_and_owner_can_go_over():
    assert evaluate(buy(3000), ctx(month_committed_ngn=28_000), RULES).verdict is Verdict.ASK
    assert evaluate(buy(2000), ctx(month_committed_ngn=28_000), RULES).verdict is Verdict.ALLOW
    approval = Approval(OWNER, 3000, NOW + timedelta(hours=1))
    assert evaluate(buy(3000), ctx(month_committed_ngn=28_000, approval=approval), RULES).verdict is Verdict.ALLOW


def test_cooldown_asks():
    d = evaluate(buy(3000), ctx(last_purchase_at=NOW - timedelta(hours=3)), RULES)
    assert d.verdict is Verdict.ASK
    assert evaluate(buy(3000), ctx(last_purchase_at=NOW - timedelta(hours=13)), RULES).verdict is Verdict.ALLOW


def test_over_auto_cap_asks():
    d = evaluate(buy(8000), ctx(), RULES)
    assert d.verdict is Verdict.ASK and d.amount_ngn == 8000


def test_valid_owner_approval_allows():
    approval = Approval(OWNER, 8000, NOW + timedelta(hours=1))
    assert evaluate(buy(8000), ctx(approval=approval), RULES).verdict is Verdict.ALLOW


@pytest.mark.parametrize("approval", [
    Approval(MEMBER, 8000, NOW + timedelta(hours=1)),   # not the owner
    Approval(OWNER, 6000, NOW + timedelta(hours=1)),    # approved less than asked
    Approval(OWNER, 8000, NOW - timedelta(minutes=1)),  # expired
])
def test_bad_approvals_still_ask(approval):
    assert evaluate(buy(8000), ctx(approval=approval), RULES).verdict is Verdict.ASK
