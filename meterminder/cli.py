"""Command line for MeterMinder.

  python -m meterminder status
  python -m meterminder verify-meter
  python -m meterminder buy 2000
  python -m meterminder buy 8000 --approve
  python -m meterminder settle
  python -m meterminder kill | resume
  python -m meterminder ledger verify | show

Add --sandbox to use the real VTpass sandbox (needs keys in .env). Default is mock mode.
Add --scenario pending|timeout|no-response|unexpected|bad-meter to replay a VTpass sandbox
test case on its scenario meter.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from meterminder import policy, vtpass
from meterminder.config import Config, ConfigError, load_config
from meterminder.ledger import Ledger
from meterminder.purchase import Purchaser
from meterminder.vtpass import LAGOS, MockTransport, UrllibTransport, VTpassClient

SCENARIOS = {
    "success": vtpass.MOCK_SUCCESS,
    "pending": vtpass.MOCK_PENDING,
    "timeout": vtpass.MOCK_TIMEOUT,
    "no-response": vtpass.MOCK_NO_RESPONSE,
    "unexpected": vtpass.MOCK_UNEXPECTED,
    "bad-meter": "1234567890123",
}


def kill_path(cfg: Config) -> Path:
    return cfg.state_dir / "KILL"


def build(cfg: Config, log=None, sleep=None) -> Purchaser:
    if cfg.mode == "mock":
        transport = MockTransport(state_path=str(cfg.state_dir / "mock_vtpass.json"))
    else:
        transport = UrllibTransport()
    client = VTpassClient(transport, cfg.vtpass_base_url, cfg.vtpass_api_key, cfg.vtpass_secret_key)
    kwargs = {}
    if log:
        kwargs["log"] = log
    if sleep:
        kwargs["sleep"] = sleep
    return Purchaser(cfg, client, Ledger(cfg.state_dir / "ledger.jsonl"), lambda: kill_path(cfg).exists(), **kwargs)


def _print_log(kind: str, actor: str, data: dict) -> None:
    summary = ", ".join(f"{k}={v}" for k, v in data.items() if k not in ("rules_checked",))
    print(f"  [{kind}/{actor}] {summary}")


def cmd_status(cfg: Config, args) -> int:
    p = build(cfg)
    ledger = p.ledger
    report = ledger.verify()
    now = datetime.now(timezone.utc)
    lim = cfg.limits
    print(f"mode: {cfg.mode}   meter: {cfg.meter.number} ({cfg.meter.service_id})")
    print(f"kill switch: {'ON' if kill_path(cfg).exists() else 'off'}")
    print(f"ledger: {'intact' if report.ok else 'BROKEN at line ' + str(report.bad_seq) + ': ' + report.reason} ({report.count} entries)")
    if report.ok:
        spent = ledger.month_committed_ngn(now)
        last = ledger.last_purchase_at()
        print(f"this month: NGN {spent:,} of NGN {lim.monthly_budget_ngn:,} (NGN {max(lim.monthly_budget_ngn - spent, 0):,} left)")
        print(f"last purchase: {last.astimezone(LAGOS).strftime('%a %d %b %H:%M WAT') if last else 'none'}")
        print(f"unresolved purchases: {len(ledger.unresolved())}")
    print(f"limits: auto-buy up to NGN {lim.auto_buy_cap_ngn:,}, hard max NGN {lim.hard_max_ngn:,}, cooldown {lim.cooldown_hours:g}h")
    return 0


def cmd_verify_meter(cfg: Config, args) -> int:
    r = build(cfg).client.verify_meter(cfg.meter)
    print(("OK: " if r.ok else "FAILED: ") + (f"{r.customer_name}, " if r.customer_name else "") + r.message)
    return 0 if r.ok else 1


def cmd_buy(cfg: Config, args) -> int:
    p = build(cfg, log=_print_log, sleep=(lambda s: None) if cfg.mode == "mock" else None)
    approval = None
    if args.approve:
        if cfg.owner_id is None:
            print("--approve needs TELEGRAM_OWNER_ID set, so the approval is tied to the owner")
            return 2
        approval = policy.Approval(cfg.owner_id, args.amount, datetime.now(timezone.utc) + timedelta(hours=cfg.limits.approval_ttl_hours))
    plan = policy.Plan(
        action="buy",
        amount_ngn=args.amount,
        reason="manual buy from the command line",
        meter_number=cfg.meter.number,
        facts_used=(policy.FactRef(kind="cli_command", sender_id=cfg.owner_id),) if cfg.owner_id else (),
    )
    report = p.execute(plan, approval)
    for s in report.settled:
        print(f"settled earlier purchase {s.request_id}: {s.outcome.value}")
    d = report.decision
    print(f"policy: {d.verdict.value.upper()}, " + "; ".join(d.reasons))
    if report.stopped_by_kill:
        print("stopped: kill switch turned on mid-run, nothing was paid")
        return 1
    if report.result:
        r = report.result
        if r.token:
            print(f"DELIVERED: token {r.token}, {r.units or '?'}, NGN {d.amount_ngn:,}")
        else:
            print(f"result: {r.outcome.value} ({r.message})")
    if report.note:
        print(report.note)
    return 0 if report.delivered or d.verdict is not policy.Verdict.ALLOW else 1


def cmd_settle(cfg: Config, args) -> int:
    p = build(cfg, log=_print_log)
    pending = p.ledger.unresolved()
    if not pending:
        print("nothing unresolved")
        return 0
    settled = p.settle_unresolved()
    print(f"settled {len(settled)} of {len(pending)}; {len(p.ledger.unresolved())} still unresolved")
    return 0


def cmd_kill(cfg: Config, args) -> int:
    path = kill_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(datetime.now(timezone.utc).isoformat(), encoding="utf-8")
    print("kill switch ON: no purchase will start until you run resume")
    return 0


def cmd_resume(cfg: Config, args) -> int:
    kill_path(cfg).unlink(missing_ok=True)
    print("kill switch off")
    return 0


def cmd_ledger(cfg: Config, args) -> int:
    ledger = Ledger(cfg.state_dir / "ledger.jsonl")
    if args.action == "verify":
        r = ledger.verify()
        print(f"ledger OK: {r.count} entries, hash chain intact" if r.ok else f"ledger BROKEN at line {r.bad_seq}: {r.reason}")
        return 0 if r.ok else 1
    for e in ledger.entries():
        print(json.dumps({k: e[k] for k in ("seq", "ts", "type", "data")}, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="meterminder", description="Keeps a prepaid meter topped up inside hard limits.")
    parser.add_argument("--config", default="meterminder.toml")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--mock", dest="mode", action="store_const", const="mock")
    mode.add_argument("--sandbox", dest="mode", action="store_const", const="sandbox")
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), help="use a VTpass sandbox test meter")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("verify-meter").set_defaults(fn=cmd_verify_meter)
    buy = sub.add_parser("buy")
    buy.add_argument("amount", type=int)
    buy.add_argument("--approve", action="store_true", help="owner approves this amount (needed above the auto-buy cap)")
    buy.set_defaults(fn=cmd_buy)
    sub.add_parser("settle").set_defaults(fn=cmd_settle)
    sub.add_parser("kill").set_defaults(fn=cmd_kill)
    sub.add_parser("resume").set_defaults(fn=cmd_resume)
    led = sub.add_parser("ledger")
    led.add_argument("action", choices=["verify", "show"])
    led.set_defaults(fn=cmd_ledger)
    args = parser.parse_args(argv)

    try:
        cfg = load_config(args.config, mode=args.mode)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    if args.scenario:
        cfg = dataclasses.replace(cfg, meter=dataclasses.replace(cfg.meter, number=SCENARIOS[args.scenario]))
    return args.fn(cfg, args)


if __name__ == "__main__":
    raise SystemExit(main())
