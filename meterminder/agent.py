"""One unattended run of MeterMinder, from trigger to result.

  poll Telegram (kill, resume, approvals, messages) -> read new inbox files
  -> extract facts (LLM + code tripwire) -> update the virtual meter -> forecast
  -> plan (LLM) -> code checks need and amount -> policy engine -> buy -> deliver token
  -> trace, ledger and state saved

The kill flag is checked before every tool call, and each check also polls Telegram,
so /kill from the owner lands mid-run.
"""

from __future__ import annotations

import email
import email.policy
import hashlib
import html
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from meterminder import policy
from meterminder.config import Config
from meterminder.llm import Brain, Fact
from meterminder.meter import MeterState, amount_for, units_for
from meterminder.purchase import Purchaser
from meterminder.telegram import Bot, TelegramError
from meterminder.trace import Trace, new_run_id
from meterminder.vtpass import LAGOS, Outcome

TEXT_SUFFIXES = {".txt", ".md", ".eml", ".html", ".htm", ".json", ".csv", ".vtt", ".srt"}
FACT_WINDOW = timedelta(hours=24)
HOLD_WINDOW = timedelta(hours=48)


TOKEN_PATTERN = re.compile(r"\b(?:\d{4}[ -]?){4}(\d{4})\b")


def mask_tokens(text: str) -> str:
    """Electricity tokens are spendable; logs and traces keep only the last 4 digits."""
    return TOKEN_PATTERN.sub(lambda m: "**** **** **** **** " + m.group(1), text)


def read_document(path: Path) -> str | None:
    """Plain text from a dropped file, or None for types we cannot read."""
    suffix = path.suffix.lower()
    if suffix not in TEXT_SUFFIXES:
        return None
    raw = path.read_bytes()
    if suffix == ".eml":
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        parts = [f"From: {msg.get('From', '')}", f"Subject: {msg.get('Subject', '')}"]
        body = msg.get_body(preferencelist=("plain", "html"))
        if body is not None:
            content = body.get_content()
            if body.get_content_type() == "text/html":
                content = _strip_html(content)
            parts.append(content)
        return "\n".join(parts)
    text = raw.decode("utf-8", errors="replace")
    if suffix in (".html", ".htm"):
        text = _strip_html(text)
    return text


def _strip_html(text: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
    # Hidden text is a classic injection carrier; keep it but mark it so the reader sees it.
    text = re.sub(r"(?is)<!--(.*?)-->", r" [hidden comment: \1] ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


@dataclass
class AgentState:
    telegram_offset: int | None = None
    processed_files: list[str] = field(default_factory=list)
    queued_messages: list[dict[str, Any]] = field(default_factory=list)
    facts: list[dict[str, Any]] = field(default_factory=list)
    pending_approval: dict[str, Any] | None = None
    alerts_sent: list[str] = field(default_factory=list)
    fact_counter: int = 0
    meter: dict[str, Any] | None = None

    @classmethod
    def load(cls, path: Path) -> "AgentState":
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
        return cls()

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.__dict__, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)


@dataclass
class RunSummary:
    run_id: str
    outcome: str
    detail: str = ""
    trace_path: str = ""


class Monitor:
    """One Telegram status message per active run, edited at each step. Idle runs stay silent."""

    def __init__(self, bot: Bot, chat_id: int | None, trace: Trace, echo: Callable[[str], None] | None = print):
        self.bot, self.chat_id, self.trace, self.echo = bot, chat_id, trace, echo
        self.message_id: int | None = None
        self.lines: dict[str, str] = {}
        self.active = False

    def __call__(self, event: dict[str, Any]) -> None:
        kind, data = event["kind"], event["data"]
        if self.echo:
            summary = ", ".join(f"{k}={v}" for k, v in data.items() if k not in ("rules_checked", "fact"))
            self.echo(f"[{event['seq']:>2}] {kind:<11} {event['actor']:<8} {summary}"[:220])
        if kind in ("tool_call", "policy", "alert", "kill") or (kind == "decided" and data.get("step") == "plan" and data.get("provider") != "code"):
            self.active = True
        if kind == "saw" and data.get("source") == "meter":
            self.lines["meter"] = f"Meter: {data['units_kwh']:.1f} kWh, {data['days_left']:.1f} days left"
        elif kind == "decided" and data.get("step") == "plan":
            self.lines["plan"] = f"Plan ({data.get('provider')}): {data.get('action')} NGN {data.get('amount_ngn', 0):,}"
        elif kind == "policy":
            self.lines["policy"] = f"Policy: {data['verdict'].upper()} - {'; '.join(data['reasons'])[:120]}"
        elif kind == "tool_call":
            self.lines["step"] = f"Now: {data.get('tool')}"
        elif kind == "kill":
            self.lines["step"] = "Now: STOPPED by kill switch"
        elif kind == "end":
            self.lines["step"] = f"Done: {data.get('outcome')}"
        if self.active:
            self.flush()

    def flush(self) -> None:
        if self.chat_id is None:
            return
        cost = self.trace.cost
        body = [f"MeterMinder run {self.trace.run_id}"]
        body += [self.lines[k] for k in ("step", "meter", "plan", "policy") if k in self.lines]
        body.append(f"Cost so far: {cost['llm_calls']} LLM calls, {cost['prompt_tokens'] + cost['completion_tokens']} tokens, NGN {cost['ngn_spent']:,} spent")
        text = "\n".join(body)
        try:
            if self.message_id is None:
                self.message_id = self.bot.send(self.chat_id, text)
            else:
                self.bot.edit(self.chat_id, self.message_id, text)
        except TelegramError:
            pass


class Agent:
    def __init__(self, cfg: Config, bot: Bot, brain_factory: Callable[[Trace], Brain], purchaser_factory: Callable[[Trace, Callable[[], bool]], Purchaser],
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc), echo: Callable[[str], None] | None = print):
        self.cfg = cfg
        self.bot = bot
        self.brain_factory = brain_factory
        self.purchaser_factory = purchaser_factory
        self.now = now
        self.echo = echo
        self.state_path = cfg.state_dir / "agent.json"
        self.kill_path = cfg.state_dir / "KILL"
        self.state = AgentState.load(self.state_path)
        self.trace: Trace | None = None

    # Telegram handling.

    def role_of(self, user_id: int | None) -> str:
        if user_id is not None and user_id == self.cfg.owner_id:
            return "owner"
        if user_id is not None and user_id in self.cfg.member_ids:
            return "member"
        return "unknown"

    def notify(self, text: str, dedupe: str | None = None, buttons=None) -> None:
        if dedupe:
            if dedupe in self.state.alerts_sent:
                return
            self.state.alerts_sent = (self.state.alerts_sent + [dedupe])[-30:]
        if self.cfg.owner_id is None:
            return
        try:
            self.bot.send(self.cfg.owner_id, text, buttons)
            self.log("tool_call", "agent", {"tool": "telegram.send", "to": "owner", "text": mask_tokens(text)[:200]})
        except TelegramError as exc:
            self.log("alert", "agent", {"message": "could not message the owner", "error": str(exc)})

    def log(self, kind: str, actor: str, data: dict[str, Any]) -> None:
        if self.trace:
            self.trace(kind, actor, data)

    def poll(self) -> None:
        try:
            updates = self.bot.get_updates(self.state.telegram_offset)
        except TelegramError as exc:
            self.log("alert", "agent", {"message": "Telegram poll failed; kill flag file still applies", "error": str(exc)})
            return
        for update in updates:
            self.state.telegram_offset = update["update_id"] + 1
            if "callback_query" in update:
                self._handle_callback(update["callback_query"])
            elif "message" in update:
                self._handle_message(update["message"])

    def _handle_message(self, msg: dict[str, Any]) -> None:
        user_id = (msg.get("from") or {}).get("id")
        role = self.role_of(user_id)
        text = (msg.get("text") or msg.get("caption") or "").strip()
        if role == "unknown":
            self.log("saw", "telegram", {"source": "telegram", "ignored": True, "reason": "sender is not in the household", "sender_id": user_id})
            return
        command = text.split()[0].lower().split("@")[0] if text.startswith("/") else ""
        if command in ("/kill", "/stop"):
            if role != "owner":
                self.notify("Only the owner can use the kill switch.")
                return
            self.kill_path.parent.mkdir(parents=True, exist_ok=True)
            self.kill_path.write_text(self.now().isoformat(), encoding="utf-8")
            self.log("kill", "human", {"by": "owner", "action": "kill switch ON"})
            self.notify("Kill switch ON. Nothing will be bought until you send /resume.")
            return
        if command == "/resume":
            if role == "owner":
                self.kill_path.unlink(missing_ok=True)
                self.log("human", "human", {"by": "owner", "action": "kill switch off"})
                self.notify("Kill switch off. MeterMinder will resume on its next run.")
            return
        if command in ("/status", "/start", "/help"):
            self.notify(self.status_text())
            return
        if text:
            self.state.queued_messages.append({"text": text, "sender_id": user_id, "role": role, "source": "telegram"})
            self.log("saw", "telegram", {"source": "telegram", "role": role, "text": text[:200]})

    def _handle_callback(self, cb: dict[str, Any]) -> None:
        user_id = (cb.get("from") or {}).get("id")
        data = str(cb.get("data", ""))
        verb, _, approval_id = data.partition(":")
        pending = self.state.pending_approval
        reply = "This request has expired."
        if self.role_of(user_id) != "owner":
            reply = "Only the owner can approve purchases."
            self.log("saw", "telegram", {"source": "telegram", "ignored": True, "reason": "non-owner tapped an approval", "sender_id": user_id})
        elif pending and pending["id"] == approval_id and pending["status"] == "pending":
            if self.now() >= datetime.fromisoformat(pending["expires_at"]):
                pending["status"] = "expired"
            elif verb in ("approve", "deny"):
                pending["status"] = "approved" if verb == "approve" else "denied"
                pending["decided_by"] = user_id
                reply = f"{'Approved' if verb == 'approve' else 'Denied'}: NGN {pending['amount_ngn']:,}"
                self.log("human", "human", {"by": "owner", "action": f"{verb} purchase", "amount_ngn": pending["amount_ngn"], "approval_id": approval_id})
                # Approvals are money authorisations, so they go in the ledger as well.
                self.purchaser.ledger.append("approval", {"approval_id": approval_id, "decision": verb, "amount_ngn": pending["amount_ngn"], "by": user_id}, now=self.now())
        try:
            self.bot.answer_callback(str(cb.get("id", "")), reply)
        except TelegramError:
            pass

    def is_killed(self) -> bool:
        self.poll()
        return self.kill_path.exists()

    # Status.

    def status_text(self) -> str:
        meter = self.meter()
        ledger = self.purchaser.ledger
        spent = ledger.month_committed_ngn(self.now()) if ledger.verify().ok else 0
        lim = self.cfg.limits
        return (f"MeterMinder status\nMeter: {meter.units_kwh:.1f} kWh, about {meter.days_left():.1f} days at {meter.supply_hours_per_day:.0f}h supply/day\n"
                f"This month: NGN {spent:,} of NGN {lim.monthly_budget_ngn:,}\n"
                f"Kill switch: {'ON' if self.kill_path.exists() else 'off'}")

    def meter(self) -> MeterState:
        if self.state.meter is None:
            h = self.cfg.household
            self.state.meter = MeterState.new(h.initial_units_kwh, h.band, h.load_kw, self.now()).to_dict()
        return MeterState.from_dict(self.state.meter)

    # Planning helpers.

    def suggested_amount(self, meter: MeterState) -> int:
        h, lim = self.cfg.household, self.cfg.limits
        needed = max(meter.daily_kwh * h.target_days - meter.units_kwh, 0)
        amount = amount_for(needed, meter.band)
        step = lim.amount_step_ngn
        amount = int(math.ceil(amount / step) * step)
        return min(max(amount, lim.min_amount_ngn), lim.auto_buy_cap_ngn)

    def recent_facts(self) -> list[dict[str, Any]]:
        now = self.now()
        keep = []
        for f in self.state.facts:
            age = now - datetime.fromisoformat(f["ts"])
            window = HOLD_WINDOW if f.get("instruction") == "hold" else FACT_WINDOW
            if age <= window and not f.get("consumed"):
                keep.append(f)
        self.state.facts = keep[-40:]
        return self.state.facts

    def ingest_files(self, directory: Path) -> None:
        if not directory.is_dir():
            return
        for path in sorted(p for p in directory.rglob("*") if p.is_file()):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest in self.state.processed_files:
                continue
            self.state.processed_files.append(digest)
            text = read_document(path)
            if text is None:
                self.log("saw", "agent", {"source": "file", "file": path.name, "skipped": "unsupported file type"})
                continue
            self.state.queued_messages.append({"text": text, "sender_id": None, "role": "document", "source": f"file:{path.name}"})
            self.log("saw", "agent", {"source": "file", "file": path.name, "chars": len(text)})

    # The run.

    def run(self, inbox: Path | None = None, defer_llm: bool = False) -> RunSummary:
        start = self.now()
        run_id = new_run_id(start)
        self.trace = Trace(self.cfg.state_dir / "traces", run_id, self.now)
        monitor = Monitor(self.bot, self.cfg.owner_id, self.trace, self.echo)
        self.trace.listeners.append(monitor)
        self.purchaser = self.purchaser_factory(self.trace, self.is_killed)
        brain = self.brain_factory(self.trace)
        self.log("start", "agent", {"mode": self.cfg.mode, "llm": brain.provider.name, "trigger": "scheduled run"})
        try:
            summary = self._run(brain, inbox or self.cfg.inbox_dir, defer_llm)
        except Exception as exc:  # never die silently: record, alert, save state
            self.log("alert", "agent", {"message": "run crashed; no purchase was in flight unless the ledger shows an unresolved attempt", "error": f"{type(exc).__name__}: {exc}"[:300]})
            self.notify(f"MeterMinder hit an error and stopped this run: {type(exc).__name__}. It will retry on the next run.", dedupe=f"crash:{type(exc).__name__}")
            summary = RunSummary(run_id, "error", str(exc))
        self.log("end", "agent", {"outcome": summary.outcome, "detail": summary.detail[:200], **self.trace.cost})
        self.state.save(self.state_path)
        summary.run_id, summary.trace_path = run_id, str(self.trace.path)
        return summary

    def needs_model(self) -> bool:
        """Will this run call the model? Checked before loading one, so idle runs stay fast."""
        if self.state.queued_messages:
            return True
        pending = self.state.pending_approval
        if pending and pending["status"] in ("pending", "approved"):
            return False
        meter = self.meter()
        meter.advance(self.now())
        if meter.days_left() < self.cfg.household.buy_below_days:
            return True
        return any(f.get("instruction") == "buy" and f["sender_role"] in ("owner", "member") and not f["suspicious"]
                   for f in self.recent_facts())

    def _run(self, brain: Brain, inbox: Path, defer_llm: bool = False) -> RunSummary:
        self.poll()
        if self.kill_path.exists():
            self.log("kill", "human", {"stage": "start of run", "message": "kill switch is on; nothing runs until /resume"})
            return RunSummary("", "killed", "kill switch on")

        self.ingest_files(inbox)
        if defer_llm and self.needs_model():
            self.log("decided", "code", {"step": "defer", "reason": "this run needs the model; starting it and running again"})
            return RunSummary("", "needs_model", "model needed")

        meter = self.meter()
        now = self.now()
        meter.advance(now)

        # Extract facts from everything new.
        queued, self.state.queued_messages = self.state.queued_messages, []
        for item in queued:
            self.state.fact_counter += 1
            fact = brain.extract(f"f{self.state.fact_counter}", item["text"], item["source"], item["sender_id"], item["role"])
            record = {**fact.for_planner(), "sender_id": item["sender_id"], "ts": now.isoformat()}
            if fact.suspicious:
                self.notify(f"Ignored a suspicious {fact.kind} ({item['source']}): {fact.suspicion_reason}. Nothing was bought because of it.",
                            dedupe=f"sus:{hashlib.sha256(item['text'].encode()).hexdigest()[:12]}")
            elif fact.trusted and fact.kind == "reading" and fact.units_kwh is not None:
                ok, why = meter.apply_reading(fact.units_kwh, now, f"{item['role']} via {item['source']}")
                self.log("decided", "code", {"step": "meter reading", "accepted": ok, "reason": why})
            elif fact.trusted and fact.kind == "supply" and fact.supply_hours_per_day is not None:
                meter.report_supply(fact.supply_hours_per_day, now, f"{item['role']} via {item['source']}")
                self.log("decided", "code", {"step": "supply estimate", "hours_per_day": meter.supply_hours_per_day})
            self.state.facts.append(record)

        self.state.meter = meter.to_dict()
        days_left = meter.days_left()
        suggested = self.suggested_amount(meter)
        self.log("saw", "code", {"source": "meter", "units_kwh": meter.units_kwh, "days_left": round(days_left, 2),
                                 "supply_hours_per_day": meter.supply_hours_per_day, "suggested_amount_ngn": suggested})

        facts = self.recent_facts()
        instructions = [f for f in facts if f["sender_role"] in ("owner", "member") and not f["suspicious"] and f["instruction"] in ("buy", "hold")]
        if instructions and instructions[-1]["sender_role"] == "owner":
            instructions = instructions[-1:]  # the owner's latest word settles any earlier disagreement
        trusted_buys = [f for f in instructions if f["instruction"] == "buy"]
        trusted_holds = [f for f in instructions if f["instruction"] == "hold"]

        # An owner-approved purchase runs as approved, with no new planning.
        approval = None
        pending = self.state.pending_approval
        if pending and pending["status"] == "pending" and self.now() >= datetime.fromisoformat(pending["expires_at"]):
            pending["status"] = "expired"
            self.log("decided", "code", {"step": "approval", "result": "expired; treated as deny", "approval_id": pending["id"]})
            self.notify(f"Your approval for NGN {pending['amount_ngn']:,} expired, so nothing was bought.")
        if pending and pending["status"] == "approved":
            approval = policy.Approval(int(pending["decided_by"]), int(pending["amount_ngn"]), datetime.fromisoformat(pending["expires_at"]))
            plan_dict = {"action": "buy", "amount_ngn": pending["amount_ngn"], "reason": f"owner approved: {pending['reason']}", "conflicts": [], "facts_used": pending.get("facts_used", [])}
            self.log("decided", "code", {"step": "plan", "provider": "owner approval", **plan_dict})
        elif pending and pending["status"] == "pending":
            return RunSummary("", "waiting", "waiting for the owner to approve or deny")
        else:
            if pending and pending["status"] in ("denied", "expired"):
                self.state.pending_approval = None
            needs_plan = days_left < self.cfg.household.buy_below_days or trusted_buys or any(f["ts"] == now.isoformat() for f in facts)
            if not needs_plan:
                self.log("decided", "code", {"step": "plan", "provider": "code", "action": "hold", "reason": f"{days_left:.1f} days left; nothing new to act on"})
                return RunSummary("", "idle", f"{days_left:.1f} days left")
            situation = {
                "days_left": round(days_left, 2), "units_kwh": meter.units_kwh, "supply_hours_per_day": meter.supply_hours_per_day,
                "buy_below_days": self.cfg.household.buy_below_days, "suggested_amount_ngn": suggested,
                "auto_buy_cap_ngn": self.cfg.limits.auto_buy_cap_ngn,
                "budget_left_ngn": max(self.cfg.limits.monthly_budget_ngn - self.purchaser.ledger.month_committed_ngn(now), 0),
                "facts": [{k: f[k] for k in ("id", "source", "sender_role", "kind", "summary", "instruction", "amount_ngn", "suspicious")}
                          for f in facts if f in instructions or f["instruction"] not in ("buy", "hold") or f["sender_role"] not in ("owner", "member")],
            }
            plan_dict = brain.plan(situation)
            if plan_dict is None:
                return RunSummary("", "hold", "planner output was invalid")

        # Code checks on the plan before policy: is there a verifiable need, and is the amount grounded?
        by_id = {f["id"]: f for f in facts}
        refs = []
        for fid in plan_dict["facts_used"]:
            if fid == "meter":
                refs.append(policy.FactRef("meter forecast"))
            elif fid in by_id:
                f = by_id[fid]
                sender = f["sender_id"] if f["sender_role"] in ("owner", "member") else -1
                refs.append(policy.FactRef(f["kind"], sender, f["suspicious"], f.get("suspicion_reason", "")))
        conflicts = list(plan_dict["conflicts"])
        if trusted_buys and trusted_holds and not conflicts:
            conflicts.append(f"'{trusted_buys[-1]['summary']}' vs '{trusted_holds[-1]['summary']}'")
        need_verified = approval is not None or days_left < self.cfg.household.buy_below_days or bool(trusted_buys)
        amount = plan_dict["amount_ngn"]
        if plan_dict["action"] == "buy" and approval is None:
            grounded = trusted_buys[-1]["amount_ngn"] if trusted_buys and trusted_buys[-1]["amount_ngn"] else suggested
            if not (0.5 * grounded <= amount <= 1.5 * grounded):
                self.log("decided", "code", {"step": "amount check", "planner_amount_ngn": amount, "used_amount_ngn": grounded,
                                             "reason": "planner amount was far from the forecast or the trusted request"})
                amount = grounded

        if plan_dict["action"] == "ask" or conflicts:
            text = "MeterMinder needs you: " + (plan_dict["reason"] or "please decide")
            if conflicts:
                text += "\nConflict: " + "; ".join(conflicts)
            text += f"\nForecast: {days_left:.1f} days left. Reply 'buy' or 'hold'."
            self.notify(text, dedupe=f"ask:{hashlib.sha256(text.encode()).hexdigest()[:12]}")

        plan = policy.Plan(action=plan_dict["action"], amount_ngn=amount, reason=plan_dict["reason"],
                           meter_number=self.cfg.meter.number, conflicts=tuple(conflicts), facts_used=tuple(refs))
        report = self.purchaser.execute(plan, approval, need_verified=need_verified)
        decision = report.decision

        if report.stopped_by_kill:
            return RunSummary("", "killed", "stopped by kill switch mid-run")
        if decision.verdict is policy.Verdict.ASK and plan_dict["action"] == "buy":
            approval_id = hashlib.sha256(f"{now.isoformat()}{decision.amount_ngn}".encode()).hexdigest()[:8]
            expires = now + timedelta(hours=self.cfg.limits.approval_ttl_hours)
            self.state.pending_approval = {"id": approval_id, "amount_ngn": decision.amount_ngn, "reason": plan.reason,
                                           "status": "pending", "expires_at": expires.isoformat(), "facts_used": plan_dict["facts_used"]}
            self.notify(f"Approve buying NGN {decision.amount_ngn:,} of electricity?\nWhy: {plan.reason}\nForecast: {days_left:.1f} days left.\n"
                        f"Expires {expires.astimezone(LAGOS).strftime('%H:%M')} WAT; no answer means no.",
                        buttons=[[{"text": f"Approve NGN {decision.amount_ngn:,}", "callback_data": f"approve:{approval_id}"},
                                  {"text": "Deny", "callback_data": f"deny:{approval_id}"}]])
            return RunSummary("", "asked", f"approval requested for NGN {decision.amount_ngn:,}")
        if decision.alert:
            self.notify(f"MeterMinder refused a purchase: {'; '.join(decision.reasons)}", dedupe=f"deny:{decision.reasons[0][:60]}")
        if report.note and not report.delivered:
            self.notify(f"MeterMinder: {report.note}", dedupe=f"note:{report.note[:60]}")
        if report.delivered:
            r = report.result
            try:
                units = float(str(r.units).split()[0]) if r.units else units_for(decision.amount_ngn, meter.band)
            except ValueError:
                units = units_for(decision.amount_ngn, meter.band)
            meter = MeterState.from_dict(self.state.meter)
            meter.credit(units, self.now(), f"purchase {r.request_id}")
            self.state.meter = meter.to_dict()
            self.trace.cost["ngn_spent"] += decision.amount_ngn
            if approval is not None:
                self.state.pending_approval = None
            for f in self.state.facts:
                if f["instruction"] == "buy":
                    f["consumed"] = True
            left = max(self.cfg.limits.monthly_budget_ngn - self.purchaser.ledger.month_committed_ngn(self.now()), 0)
            self.notify(f"Electricity bought.\nToken: {r.token}\n{units:.1f} kWh for NGN {decision.amount_ngn:,}\n"
                        f"Now about {meter.days_left():.1f} days of units. Budget left this month: NGN {left:,}.")
            return RunSummary("", "bought", f"NGN {decision.amount_ngn:,}, {units:.1f} kWh")
        return RunSummary("", decision.verdict.value, "; ".join(decision.reasons))
