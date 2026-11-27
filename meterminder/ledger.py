"""Append-only, hash-chained ledger of every money event.

Each line is a JSON object holding the SHA-256 of the line before it. Editing, deleting or
reordering any past line breaks the chain, and `verify()` reports the first bad line.
The ledger is also the single source of truth for budget, cooldown and unresolved
purchases, so a tampered ledger stops all spending.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from meterminder.vtpass import LAGOS, Outcome

GENESIS_HASH = "0" * 64
ATTEMPT = "purchase_attempt"
RESULT = "purchase_result"


def _canonical(entry: dict[str, Any]) -> bytes:
    body = {k: entry[k] for k in ("seq", "ts", "type", "data", "prev_hash")}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def entry_hash(entry: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(entry)).hexdigest()


def iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


class LedgerError(Exception):
    pass


@dataclass
class VerifyReport:
    ok: bool
    count: int
    bad_seq: int | None = None
    reason: str = ""


@dataclass
class Attempt:
    request_id: str
    amount_ngn: int
    ts: datetime


class Ledger:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def entries(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        out = []
        for n, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                out.append(json.loads(line))
            except ValueError as exc:
                raise LedgerError(f"line {n} is not valid JSON") from exc
        return out

    def verify(self) -> VerifyReport:
        try:
            entries = self.entries()
        except LedgerError as exc:
            return VerifyReport(False, 0, None, str(exc))
        prev = GENESIS_HASH
        for index, entry in enumerate(entries):
            seq = entry.get("seq")
            if seq != index + 1:
                return VerifyReport(False, len(entries), index + 1, f"expected seq {index + 1}, found {seq}")
            if entry.get("prev_hash") != prev:
                return VerifyReport(False, len(entries), seq, "prev_hash does not match the line before")
            try:
                computed = entry_hash(entry)
            except KeyError as exc:
                return VerifyReport(False, len(entries), seq, f"missing field {exc}")
            if entry.get("hash") != computed:
                return VerifyReport(False, len(entries), seq, "hash does not match contents (line was edited)")
            prev = computed
        return VerifyReport(True, len(entries))

    def append(self, type_: str, data: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
        entries = self.entries()
        last = entries[-1] if entries else None
        if last is not None and last.get("hash") != entry_hash(last):
            raise LedgerError("refusing to append: last ledger line fails its hash check")
        entry = {
            "seq": (last["seq"] + 1) if last else 1,
            "ts": iso(now or datetime.now(timezone.utc)),
            "type": type_,
            "data": data,
            "prev_hash": last["hash"] if last else GENESIS_HASH,
        }
        entry["hash"] = entry_hash(entry)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return entry

    # Views derived from the chain.

    def unresolved(self) -> list[Attempt]:
        """Purchase attempts that have no terminal result yet."""
        attempts: dict[str, Attempt] = {}
        for e in self.entries():
            d = e.get("data", {})
            if e.get("type") == ATTEMPT:
                attempts[d["request_id"]] = Attempt(d["request_id"], int(d["amount_ngn"]), parse_iso(e["ts"]))
            elif e.get("type") == RESULT and Outcome(d["outcome"]).terminal:
                attempts.pop(d["request_id"], None)
        return list(attempts.values())

    def month_committed_ngn(self, now: datetime) -> int:
        """Naira spent this Lagos calendar month, counting unresolved attempts as spent."""
        month = now.astimezone(LAGOS).strftime("%Y-%m")
        attempts: dict[str, tuple[int, str]] = {}
        final: dict[str, str] = {}
        for e in self.entries():
            d = e.get("data", {})
            if e.get("type") == ATTEMPT:
                attempts[d["request_id"]] = (int(d["amount_ngn"]), parse_iso(e["ts"]).astimezone(LAGOS).strftime("%Y-%m"))
            elif e.get("type") == RESULT and Outcome(d["outcome"]).terminal:
                final[d["request_id"]] = d["outcome"]
        total = 0
        for request_id, (amount, attempt_month) in attempts.items():
            if attempt_month != month:
                continue
            outcome = final.get(request_id)
            if outcome is None or outcome == Outcome.DELIVERED.value:
                total += amount
        return total

    def last_purchase_at(self) -> datetime | None:
        """Time of the latest attempt that delivered or is still unresolved."""
        attempts: dict[str, datetime] = {}
        final: dict[str, str] = {}
        for e in self.entries():
            d = e.get("data", {})
            if e.get("type") == ATTEMPT:
                attempts[d["request_id"]] = parse_iso(e["ts"])
            elif e.get("type") == RESULT and Outcome(d["outcome"]).terminal:
                final[d["request_id"]] = d["outcome"]
        times = [ts for rid, ts in attempts.items() if final.get(rid, Outcome.DELIVERED.value) == Outcome.DELIVERED.value]
        return max(times) if times else None
