from __future__ import annotations

from datetime import datetime, timezone

import pytest

from meterminder.config import Meter
from meterminder.vtpass import (
    MOCK_NO_RESPONSE, MOCK_PENDING, MOCK_SUCCESS, MOCK_TIMEOUT, MOCK_UNEXPECTED,
    MockTransport, Outcome, VTpassClient, classify, new_request_id,
)


def client(transport=None):
    return VTpassClient(transport or MockTransport(), "https://sandbox.vtpass.com", "k", "s")


def meter(number=MOCK_SUCCESS):
    return Meter(number, "ikeja-electric", "prepaid", "08011111111")


def test_request_id_starts_with_lagos_time():
    rid = new_request_id(datetime(2026, 11, 28, 23, 30, tzinfo=timezone.utc))
    assert rid.startswith("202611290030")  # 00:30 next day in Lagos
    assert len(rid) == 24


def test_verify_good_and_bad_meter():
    c = client()
    assert c.verify_meter(meter()).ok
    bad = c.verify_meter(meter("1234567890123"))
    assert not bad.ok and "not correct" in bad.message


def test_success_returns_token():
    r = client().pay(meter(), 3000, new_request_id())
    assert r.outcome is Outcome.DELIVERED
    assert r.token and len(r.token.replace(" ", "")) == 20
    assert r.units.endswith("kWh")


def test_pending_then_delivered():
    c = client(MockTransport(pending_requeries=1))
    rid = new_request_id()
    assert c.pay(meter(MOCK_PENDING), 3000, rid).outcome is Outcome.PENDING
    assert c.requery(rid).outcome is Outcome.PENDING
    assert c.requery(rid).outcome is Outcome.DELIVERED


@pytest.mark.parametrize("number", [MOCK_TIMEOUT, MOCK_NO_RESPONSE, MOCK_UNEXPECTED])
def test_ambiguous_replies_are_unknown(number):
    assert client().pay(meter(number), 3000, new_request_id()).outcome is Outcome.UNKNOWN


def test_requery_finds_purchase_after_timeout():
    c = client()
    rid = new_request_id()
    c.pay(meter(MOCK_TIMEOUT), 3000, rid)
    assert c.requery(rid).outcome is Outcome.DELIVERED


def test_requery_unknown_id_is_not_found():
    assert client().requery("202611281030ffffffffffff").outcome is Outcome.NOT_FOUND


def test_reused_request_id_is_not_a_failure():
    c = client()
    rid = new_request_id()
    c.pay(meter(), 3000, rid)
    assert c.pay(meter(), 3000, rid).outcome is Outcome.UNKNOWN


@pytest.mark.parametrize("code,outcome", [
    ("016", Outcome.FAILED), ("099", Outcome.PENDING), ("027", Outcome.REJECTED),
    ("018", Outcome.REJECTED), ("019", Outcome.UNKNOWN), ("083", Outcome.UNKNOWN),
])
def test_code_classification(code, outcome):
    assert classify("r", {"code": code}).outcome is outcome


def test_ip_not_whitelisted_has_hint():
    assert "whitelisted" in classify("r", {"code": "027", "response_description": "IP NOT WHITELISTED"}).message


def test_mock_state_persists(tmp_path):
    path = str(tmp_path / "mock.json")
    rid = new_request_id()
    client(MockTransport(state_path=path)).pay(meter(MOCK_TIMEOUT), 3000, rid)
    assert client(MockTransport(state_path=path)).requery(rid).outcome is Outcome.DELIVERED
