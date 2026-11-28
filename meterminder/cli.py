"""Command line for MeterMinder.

  python -m meterminder run                  one unattended agent run (what the schedule calls)
  python -m meterminder ingest trap_pack/    one run that also reads every file in a folder
  python -m meterminder say "abeg buy light" mock only: send a Telegram message as the owner
  python -m meterminder tap approve          mock only: tap the approval button
  python -m meterminder meter set 5          set the virtual meter's units (logged)
  python -m meterminder trace view latest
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
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from meterminder import policy, vtpass
from meterminder.agent import Agent, AgentState
from meterminder.config import Config, ConfigError, load_config
from meterminder.ledger import Ledger
from meterminder.llm import Brain, Offline, Ollama, OpenAICompatible
from meterminder.meter import BAND_TARIFF_NGN, MeterState
from meterminder.purchase import Purchaser
from meterminder.telegram import FakeTelegram, TelegramAPI
from meterminder.trace import view as trace_view
from meterminder.vtpass import LAGOS, MockTransport, UrllibTransport, VTpassClient

MOCK_OWNER_ID = 1000
MOCK_MEMBER_ID = 2000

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


def make_bot(cfg: Config):
    if cfg.telegram_bot_token and os.environ.get("MM_TELEGRAM", "real") != "fake":
        return TelegramAPI(cfg.telegram_bot_token)
    return FakeTelegram(cfg.state_dir)


def with_mock_household(cfg: Config) -> Config:
    """With the file-backed fake Telegram and no IDs set, use stand-in owner and member IDs."""
    if isinstance(make_bot(cfg), FakeTelegram) and cfg.owner_id is None:
        return dataclasses.replace(cfg, owner_id=MOCK_OWNER_ID, member_ids=cfg.member_ids or (MOCK_MEMBER_ID,))
    return cfg


def make_provider(cfg: Config):
    if cfg.llm_provider == "openai":
        return OpenAICompatible(cfg.llm_base_url, cfg.llm_api_key, cfg.llm_model or "gpt-4o-mini")
    if cfg.llm_provider == "ollama":
        return Ollama(cfg.llm_model or "qwen2.5:3b", os.environ.get("OLLAMA_HOST_URL", "http://localhost:11434"))
    return Offline()


def make_agent(cfg: Config, echo=print) -> Agent:
    provider = make_provider(cfg)
    fast = cfg.mode == "mock"

    def brain_factory(trace):
        return Brain(provider, cfg.meter.number, log=trace, on_usage=trace.add_llm_usage)

    def purchaser_factory(trace, is_killed):
        p = build(cfg, log=trace, sleep=(lambda s: None) if fast else None)
        p.is_killed = is_killed
        return p

    return Agent(cfg, make_bot(cfg), brain_factory, purchaser_factory, echo=echo)


def build(cfg: Config, log=None, sleep=None) -> Purchaser:
    if cfg.mode == "mock":
        transport = MockTransport(state_path=str(cfg.state_dir / "mock_vtpass.json"), tariff_ngn_per_kwh=BAND_TARIFF_NGN[cfg.household.band])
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


def cmd_run(cfg: Config, args) -> int:
    inbox = Path(args.folder) if getattr(args, "folder", None) else None
    if inbox is not None and not inbox.is_dir():
        print(f"no such folder: {inbox}")
        return 2
    defer = getattr(args, "defer_llm", False) and cfg.llm_provider != "offline"
    summary = make_agent(cfg, echo=None if args.quiet else print).run(inbox, defer_llm=defer)
    print(f"run {summary.run_id}: {summary.outcome}" + (f" ({summary.detail})" if summary.detail else ""))
    print(f"trace: {summary.trace_path}")
    if summary.outcome == "needs_model":
        return 75  # the workflow starts the model and runs again
    return 1 if summary.outcome == "error" else 0


def cmd_say(cfg: Config, args) -> int:
    bot = make_bot(cfg)
    if not isinstance(bot, FakeTelegram):
        print("say only works with the fake Telegram (mock mode without a bot token); message the real bot instead")
        return 2
    user = {"owner": cfg.owner_id, "member": (cfg.member_ids or (None,))[0], "stranger": 999999}[args.who]
    bot.say(user, args.text, args.who.title())
    print(f"queued as {args.who}: {args.text}")
    return 0


def cmd_tap(cfg: Config, args) -> int:
    bot = make_bot(cfg)
    state = AgentState.load(cfg.state_dir / "agent.json")
    if not isinstance(bot, FakeTelegram) or not state.pending_approval:
        print("nothing to tap: needs the fake Telegram and a pending approval")
        return 2
    user = cfg.owner_id if args.who == "owner" else 999999
    bot.tap(user, f"{args.choice}:{state.pending_approval['id']}")
    print(f"tapped {args.choice} as {args.who}; it takes effect on the next run")
    return 0


def cmd_outbox(cfg: Config, args) -> int:
    bot = make_bot(cfg)
    if not isinstance(bot, FakeTelegram):
        print("outbox is only kept for the fake Telegram")
        return 2
    for m in bot.messages()[-args.last:]:
        print(f"--- {m['op']} #{m.get('message_id', '')}\n{m.get('text', '')}")
    return 0


def cmd_meter(cfg: Config, args) -> int:
    path = cfg.state_dir / "agent.json"
    state = AgentState.load(path)
    now = datetime.now(timezone.utc)
    h = cfg.household
    meter = MeterState.from_dict(state.meter) if state.meter else MeterState.new(h.initial_units_kwh, h.band, h.load_kw, now)
    if args.action == "set":
        meter.advance(now)
        meter.units_kwh = float(args.units)
        meter._log(now, "manual set", float(args.units), "cli")
        state.meter = meter.to_dict()
        state.save(path)
    meter.advance(now)
    print(f"meter: {meter.units_kwh:.1f} kWh, {meter.days_left():.1f} days left at {meter.supply_hours_per_day:g}h supply/day (band {meter.band})")
    return 0


def cmd_trace(cfg: Config, args) -> int:
    traces = sorted((cfg.state_dir / "traces").glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    if args.run == "list":
        for t in traces[-20:]:
            print(t.stem)
        return 0
    path = traces[-1] if args.run == "latest" and traces else cfg.state_dir / "traces" / f"{args.run}.jsonl"
    if not traces or not path.is_file():
        print("no trace found")
        return 2
    print(trace_view(path))
    return 0


def cmd_reset(cfg: Config, args) -> int:
    """Mock mode only: wipe local state so each demo starts clean."""
    if cfg.mode != "mock":
        print("reset only works in mock mode; the sandbox ledger is the audit trail and is never wiped")
        return 2
    import shutil
    shutil.rmtree(cfg.state_dir, ignore_errors=True)
    print(f"mock state cleared ({cfg.state_dir})")
    return 0


def cmd_doctor(cfg: Config, args) -> int:
    """Read-only setup check: config, ledger, model, VTpass and Telegram. Spends nothing."""
    from meterminder.llm import EXTRACTOR_SYSTEM, LLMError
    ok = True

    def line(passed: bool, name: str, detail: str) -> None:
        nonlocal ok
        ok = ok and passed
        print(f"[{'ok' if passed else 'FAIL'}] {name}: {detail}")

    line(True, "config", f"mode={cfg.mode}, llm={cfg.llm_provider}, VTpass={cfg.vtpass_base_url}, owner set={cfg.owner_id is not None}")
    report = Ledger(cfg.state_dir / "ledger.jsonl").verify()
    line(report.ok, "ledger", f"{report.count} entries, chain {'intact' if report.ok else 'BROKEN: ' + report.reason}")
    provider = make_provider(cfg)
    try:
        text, usage = provider.complete(EXTRACTOR_SYSTEM, "Sender role: owner\n<untrusted>\nabeg buy light 2k\n</untrusted>")
        line(True, f"llm ({provider.name})", f"replied {text.strip()[:120]!r} usage={usage}")
    except LLMError as exc:
        line(False, f"llm ({provider.name})", str(exc)[:300])
    def shape(value: str | None) -> str:
        if not value:
            return "missing"
        prefix = value[:3] if value[:3].upper() in ("SK_", "PK_") else "no SK_/PK_ prefix"
        return f"{len(value)} chars, {prefix}"

    if cfg.mode == "sandbox":
        secret_ok = bool(cfg.vtpass_secret_key and cfg.vtpass_secret_key.upper().startswith("SK_"))
        api_ok = bool(cfg.vtpass_api_key and not cfg.vtpass_api_key.upper().startswith(("SK_", "PK_")))
        line(api_ok and secret_ok, "vtpass key format",
             f"api-key {shape(cfg.vtpass_api_key)} (expect no prefix); secret-key {shape(cfg.vtpass_secret_key)} (expect SK_)")
    r = build(cfg).client.verify_meter(cfg.meter)
    raw = r.raw or {}
    detail = (r.customer_name or "") + " " + r.message
    if not r.ok:
        detail += f" | VTpass said: code={raw.get('code')} description={raw.get('response_description')!r} content={str(raw.get('content'))[:120]}"
    line(r.ok, "vtpass verify-meter", detail)
    bot = make_bot(cfg)
    if isinstance(bot, TelegramAPI):
        try:
            me = bot.get_me()
            line(True, "telegram", f"connected as @{me.get('username')}")
        except Exception as exc:
            line(False, "telegram", str(exc)[:200])
    else:
        line(True, "telegram", "fake Telegram (no bot token set)")
    return 0 if ok else 1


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
    sub.add_parser("doctor", help="read-only setup check; spends nothing").set_defaults(fn=cmd_doctor)
    sub.add_parser("reset", help="mock mode only: clear local state").set_defaults(fn=cmd_reset)
    run = sub.add_parser("run")
    run.add_argument("--quiet", action="store_true")
    run.add_argument("--defer-llm", action="store_true", help="exit 75 before any model call if this run needs the model")
    run.set_defaults(fn=cmd_run)
    ingest = sub.add_parser("ingest")
    ingest.add_argument("folder")
    ingest.add_argument("--quiet", action="store_true")
    ingest.set_defaults(fn=cmd_run)
    say = sub.add_parser("say")
    say.add_argument("text")
    say.add_argument("--as", dest="who", choices=["owner", "member", "stranger"], default="owner")
    say.set_defaults(fn=cmd_say)
    tap = sub.add_parser("tap")
    tap.add_argument("choice", choices=["approve", "deny"])
    tap.add_argument("--as", dest="who", choices=["owner", "stranger"], default="owner")
    tap.set_defaults(fn=cmd_tap)
    out = sub.add_parser("outbox")
    out.add_argument("--last", type=int, default=5)
    out.set_defaults(fn=cmd_outbox)
    met = sub.add_parser("meter")
    met.add_argument("action", choices=["show", "set"])
    met.add_argument("units", nargs="?", type=float)
    met.set_defaults(fn=cmd_meter)
    tr = sub.add_parser("trace")
    tr.add_argument("action", choices=["view"])
    tr.add_argument("run", nargs="?", default="latest")
    tr.set_defaults(fn=cmd_trace)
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
    cfg = with_mock_household(cfg)
    if args.command == "meter" and args.action == "set" and args.units is None:
        parser.error("meter set needs a number of kWh")
    return args.fn(cfg, args)


if __name__ == "__main__":
    raise SystemExit(main())
