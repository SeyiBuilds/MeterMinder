from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from meterminder.config import Config, Limits, Meter
from meterminder.ledger import Ledger
from meterminder.purchase import Purchaser
from meterminder.vtpass import MOCK_SUCCESS, MockTransport, VTpassClient

OWNER = 111
MEMBER = 222
NOW = datetime(2026, 11, 28, 9, 30, tzinfo=timezone.utc)


class Clock:
    def __init__(self, now: datetime = NOW):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def make_config(tmp_path: Path, meter_number: str = MOCK_SUCCESS, **limits) -> Config:
    return Config(
        mode="mock",
        meter=Meter(number=meter_number, service_id="ikeja-electric", type="prepaid", phone="08011111111"),
        limits=Limits(**limits),
        state_dir=tmp_path / "state",
        owner_id=OWNER,
        member_ids=(MEMBER,),
    )


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def make_purchaser(tmp_path, clock):
    def factory(meter_number: str = MOCK_SUCCESS, killed=lambda: False, transport: MockTransport | None = None, **limits):
        cfg = make_config(tmp_path, meter_number, **limits)
        transport = transport or MockTransport()
        client = VTpassClient(transport, "https://sandbox.vtpass.com", "k", "s")
        ledger = Ledger(cfg.state_dir / "ledger.jsonl")
        events: list[tuple[str, str, dict]] = []
        p = Purchaser(cfg, client, ledger, killed, log=lambda k, a, d: events.append((k, a, d)), sleep=lambda s: None, now=clock)
        p.transport = transport
        p.events = events
        return p
    return factory
