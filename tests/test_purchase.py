from __future__ import annotations

from datetime import timedelta

from meterminder.ledger import ATTEMPT, RESULT
from meterminder.policy import Approval, Plan, Verdict
from meterminder.vtpass import MOCK_NO_RESPONSE, MOCK_PENDING, MOCK_SUCCESS, MOCK_TIMEOUT, MOCK_UNEXPECTED, MockTransport, Outcome

from conftest import OWNER


def plan(meter=MOCK_SUCCESS, amount=3000):
    return Plan(action="buy", amount_ngn=amount, reason="test", meter_number=meter)


def pays(p) -> int:
    return sum(1 for path, _ in p.transport.calls if path == "api/pay")


def test_happy_path_writes_attempt_then_result(make_purchaser):
    p = make_purchaser()
    report = p.execute(plan())
    assert report.delivered
    types = [e["type"] for e in p.ledger.entries()]
    assert types == [ATTEMPT, RESULT]
    assert p.ledger.verify().ok
    assert p.ledger.entries()[1]["data"]["token_last4"] == report.result.token[-4:]


def test_second_buy_same_run_is_denied(make_purchaser):
    p = make_purchaser(cooldown_hours=0)
    p.execute(plan())
    assert p.execute(plan()).decision.verdict is Verdict.DENY
    assert pays(p) == 1


def test_timeout_never_buys_twice(make_purchaser):
    p = make_purchaser(MOCK_TIMEOUT, cooldown_hours=0)
    report = p.execute(plan(MOCK_TIMEOUT))
    assert report.delivered  # requery recovered the purchase that went through
    assert pays(p) == 1
    p.buys_this_run = 0
    p.execute(plan(MOCK_TIMEOUT))
    assert pays(p) == 2  # a later, separate buy is a new request, not a retry
    rids = [e["data"]["request_id"] for e in p.ledger.entries() if e["type"] == ATTEMPT]
    assert len(set(rids)) == 2


def test_pending_settles_within_run(make_purchaser):
    p = make_purchaser(MOCK_PENDING, transport=MockTransport(pending_requeries=1))
    assert p.execute(plan(MOCK_PENDING)).delivered


def test_unexpected_reply_is_recovered_by_requery(make_purchaser):
    p = make_purchaser(MOCK_UNEXPECTED)
    assert p.execute(plan(MOCK_UNEXPECTED)).delivered
    assert pays(p) == 1


def test_no_response_stays_unresolved_and_blocks(make_purchaser, clock):
    p = make_purchaser(MOCK_NO_RESPONSE, cooldown_hours=0)
    report = p.execute(plan(MOCK_NO_RESPONSE))
    assert report.result.outcome is Outcome.NOT_FOUND
    assert len(p.ledger.unresolved()) == 1
    assert p.ledger.month_committed_ngn(clock()) == 3000  # reserved until settled

    p.buys_this_run = 0
    blocked = p.execute(plan(MOCK_NO_RESPONSE))
    assert blocked.decision.verdict is Verdict.HOLD
    assert pays(p) == 1

    clock.now += timedelta(minutes=61)  # VTpass still has no record: treat as never charged
    p.buys_this_run = 0
    later = p.execute(plan(MOCK_NO_RESPONSE))
    assert [s.outcome for s in later.settled] == [Outcome.FAILED]
    assert p.ledger.month_committed_ngn(clock()) == 3000  # only the new attempt


def test_unresolved_from_crash_is_settled_next_run(make_purchaser):
    transport = MockTransport()
    p = make_purchaser(MOCK_TIMEOUT, transport=transport, cooldown_hours=0)
    rid = "202611281030abcdefabcdef"
    p.ledger.append(ATTEMPT, {"request_id": rid, "amount_ngn": 3000, "meter": MOCK_TIMEOUT})
    transport.transactions[rid] = {"status": "delivered", "amount": 3000.0}  # money moved, then the process died
    report = p.execute(plan(MOCK_TIMEOUT))
    assert [s.outcome for s in report.settled] == [Outcome.DELIVERED]


def test_kill_before_pay_spends_nothing(make_purchaser):
    calls = {"n": 0}

    def killed():
        calls["n"] += 1
        return calls["n"] >= 3  # off for policy and first check, on right before pay

    p = make_purchaser(killed=killed)
    report = p.execute(plan())
    assert report.stopped_by_kill
    assert pays(p) == 0
    assert p.ledger.entries() == []


def test_bad_meter_verify_stops_before_pay(make_purchaser):
    p = make_purchaser("1234567890123")
    report = p.execute(plan("1234567890123"))
    assert not report.delivered and "not verified" in report.note
    assert pays(p) == 0


def test_over_cap_needs_owner_approval(make_purchaser, clock):
    p = make_purchaser()
    assert p.execute(plan(amount=8000)).decision.verdict is Verdict.ASK
    approval = Approval(OWNER, 8000, clock() + timedelta(hours=1))
    assert p.execute(plan(amount=8000), approval).delivered


def test_tampered_ledger_freezes_spending(make_purchaser):
    p = make_purchaser(cooldown_hours=0)
    p.execute(plan())
    text = p.ledger.path.read_text().replace('"amount_ngn": 3000', '"amount_ngn": 30')
    p.ledger.path.write_text(text)
    p.buys_this_run = 0
    d = p.execute(plan()).decision
    assert d.verdict is Verdict.DENY and d.alert
