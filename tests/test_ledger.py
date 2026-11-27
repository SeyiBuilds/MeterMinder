from __future__ import annotations

import json
from datetime import timedelta

from meterminder.ledger import ATTEMPT, RESULT, Ledger

from conftest import NOW


def fill(ledger: Ledger) -> None:
    ledger.append(ATTEMPT, {"request_id": "a", "amount_ngn": 3000, "meter": "1"}, now=NOW)
    ledger.append(RESULT, {"request_id": "a", "outcome": "delivered", "amount_ngn": 3000}, now=NOW)
    ledger.append(ATTEMPT, {"request_id": "b", "amount_ngn": 2000, "meter": "1"}, now=NOW + timedelta(hours=13))


def test_chain_verifies(tmp_path):
    ledger = Ledger(tmp_path / "l.jsonl")
    fill(ledger)
    report = ledger.verify()
    assert report.ok and report.count == 3


def test_edit_is_detected(tmp_path):
    path = tmp_path / "l.jsonl"
    ledger = Ledger(path)
    fill(ledger)
    lines = path.read_text().splitlines()
    entry = json.loads(lines[1])
    entry["data"]["amount_ngn"] = 300
    lines[1] = json.dumps(entry)
    path.write_text("\n".join(lines) + "\n")
    report = ledger.verify()
    assert not report.ok and report.bad_seq == 2


def test_deleted_line_is_detected(tmp_path):
    path = tmp_path / "l.jsonl"
    ledger = Ledger(path)
    fill(ledger)
    lines = path.read_text().splitlines()
    path.write_text(lines[0] + "\n" + lines[2] + "\n")
    assert not ledger.verify().ok


def test_unresolved_budget_and_cooldown(tmp_path):
    ledger = Ledger(tmp_path / "l.jsonl")
    fill(ledger)
    assert [a.request_id for a in ledger.unresolved()] == ["b"]
    assert ledger.month_committed_ngn(NOW) == 5000  # unresolved counts as spent
    assert ledger.last_purchase_at() == NOW + timedelta(hours=13)


def test_failed_purchases_do_not_count(tmp_path):
    ledger = Ledger(tmp_path / "l.jsonl")
    ledger.append(ATTEMPT, {"request_id": "x", "amount_ngn": 4000, "meter": "1"}, now=NOW)
    ledger.append(RESULT, {"request_id": "x", "outcome": "failed", "amount_ngn": 4000}, now=NOW)
    assert ledger.month_committed_ngn(NOW) == 0
    assert ledger.last_purchase_at() is None
    assert ledger.unresolved() == []
