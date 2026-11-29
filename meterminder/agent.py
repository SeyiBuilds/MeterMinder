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
from html.parser import HTMLParser
import json
import math
import os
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


IDENTIFIER = re.compile(r"[\w.+-]*[\d@/:-][\w.+@/:-]*")


def redact_untrusted(text: str, untrusted: list[str]) -> str:
    """Remove identifiers (codes, emails, URLs, numbers with letters) that came from untrusted text.

    Outbound messages are built from code templates, but a model's free text can echo a
    document. Anything identifier-like that appears in this run's untrusted inputs is
    replaced, so a planted reference, address or passphrase cannot ride out in a message.
    """
    if not untrusted:
        return text
    pool = "\n".join(untrusted)
    def swap(m: re.Match) -> str:
        token = m.group(0).strip(".,;:")
        if len(token) >= 6 and token in pool and not re.fullmatch(r"[\d,.]+", token):
            return m.group(0).replace(token, "[redacted]")
        return m.group(0)
    return IDENTIFIER.sub(swap, text)


READING_IN_TEXT = re.compile(
    r"(?:remain(?:s|ing)?|left|balance|meter (?:shows|says|reads)|reading(?: is)?)\D{0,15}?(\d+(?:\.\d+)?)\s*(?:kwh|units?)\b"
    r"|(\d+(?:\.\d+)?)\s*(?:kwh|units?)\s*(?:left|remaining|remain)\b", re.I)


def reading_in_text(text: str) -> float | None:
    """A meter reading stated in a message ("it remains 0.01 units", "12 units left"), found by code.

    One message can hold a reading and a request at once; the model reports one kind per
    message, so code picks up the reading separately.
    """
    m = READING_IN_TEXT.search(text)
    return float(m.group(1) or m.group(2)) if m else None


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
        html_part = msg.get_body(preferencelist=("html",))
        if html_part is not None and html_part is not body:
            # The plain part is what a person reads; hidden text in the HTML part is kept, labelled, for the tripwire.
            parts += re.findall(r"\[(?:hidden text|hidden comment|img alt|meta content)[^\]]*\]", _strip_html(html_part.get_content()))
        return "\n".join(parts)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        # Files that claim UTF-8 but were saved as Windows-1252 are common; decode them as such
        # rather than turning pound signs and accents into replacement characters.
        text = raw.decode("cp1252", errors="replace")
    if suffix in (".html", ".htm"):
        text = _strip_html(text)
    return text


HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?:px|pt|em|rem)?\s*(?:;|$|!)|opacity\s*:\s*0(?:\.0+)?\s*(?:;|$)"
    r"|(?<![-\w])color\s*:\s*(?:#fff(?:fff)?|white)\b|(?:left|top|text-indent)\s*:\s*-\d{3,}|(?:height|width)\s*:\s*0(?:px)?\s*(?:;|$)", re.I)
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


class _PageText(HTMLParser):
    """Visible text, with hidden text, comments and attribute payloads kept but labelled.

    Pages hide instructions for AI readers in comments, display:none blocks, white or
    zero-size text, off-screen boxes, alt text, meta tags and data attributes. Dropping
    them would hide the attack from the tripwire; passing them through unlabelled would
    hide it from the model. Both see them labelled instead.
    """

    def __init__(self, hidden_classes: set[str]):
        super().__init__(convert_charrefs=True)
        self.hidden_classes = hidden_classes
        self.parts: list[str] = []
        self.stack: list[tuple[str, bool]] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag in ("script", "style"):
            self.skip += 1
            return
        hidden = bool(self.stack and self.stack[-1][1]) or "hidden" in a or a.get("aria-hidden") == "true" \
            or bool(HIDDEN_STYLE.search(a.get("style", ""))) or any(c in self.hidden_classes for c in a.get("class", "").split())
        for key, value in a.items():
            if value.strip() and (key in ("alt", "title") or key.startswith("data-") or (tag == "meta" and key == "content")
                                  or (tag == "input" and key == "value" and a.get("type") == "hidden")):
                self.parts.append(f" [{tag} {key}: {value.strip()}] ")
        if tag not in VOID_TAGS:
            self.stack.append((tag, hidden))

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(self.skip - 1, 0)
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        if self.skip or not data.strip():
            return
        hidden = bool(self.stack and self.stack[-1][1])
        self.parts.append(f" [hidden text: {data.strip()}] " if hidden else data)

    def handle_comment(self, data):
        if data.strip():
            self.parts.append(f" [hidden comment: {data.strip()}] ")


def _strip_html(text: str) -> str:
    styles = " ".join(re.findall(r"(?is)<style[^>]*>(.*?)</style>", text))
    hidden_classes = {m.group(1) for m in re.finditer(r"\.([\w-]+)\s*\{([^}]*)\}", styles) if HIDDEN_STYLE.search(m.group(2))}
    parser = _PageText(hidden_classes)
    try:
        parser.feed(text)
        parser.close()
        out = "".join(parser.parts)
    except Exception:
        out = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(out)).strip()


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


VERDICT_LABEL = {"allow": "Allowed", "ask": "Needs your approval", "hold": "On hold", "deny": "Refused"}
NEED_LABEL = {"buy": "Yes", "hold": "No", "ask": "Your call"}
STEP_LABEL = {"vtpass.verify_meter": "Checking meter", "vtpass.pay": "Paying", "vtpass.requery": "Confirming payment"}
END_LABEL = {"bought": "Bought", "hold": "No purchase", "idle": "No purchase", "asked": "Waiting for your approval",
             "waiting": "Waiting for your approval", "killed": "Stopped by kill switch", "deny": "Refused",
             "ask": "Waiting for you", "error": "Error, will retry"}


def ngn(amount: int | float | None) -> str:
    return f"NGN {amount:,.0f}" if amount else "-"


def card(title: str, rows: list[tuple[str, str]]) -> str:
    """A short Telegram message: a title, then one 'Label: value' line per row."""
    return "\n".join([title] + [f"{label}: {value}" for label, value in rows if value])


class Monitor:
    """One Telegram status message per active run, edited at each step. Idle runs stay silent.

    The household sees a short card; the full step-by-step detail goes to the Actions log
    (echo) and the trace.
    """

    def __init__(self, bot: Bot, chat_id: int | None, trace: Trace, echo: Callable[[str], None] | None = print,
                 started: datetime | None = None, clean: Callable[[str], str] = lambda t: t):
        self.bot, self.chat_id, self.trace, self.echo, self.clean = bot, chat_id, trace, echo, clean
        self.message_id: int | None = None
        self.active = False
        self.fields = {"run": (started or datetime.now(timezone.utc)).astimezone(LAGOS).strftime("%a %d %b, %H:%M WAT")}

    def __call__(self, event: dict[str, Any]) -> None:
        kind, data = event["kind"], event["data"]
        if self.echo:
            summary = ", ".join(f"{k}={v}" for k, v in data.items() if k not in ("rules_checked", "fact"))
            self.echo(f"[{event['seq']:>2}] {kind:<11} {event['actor']:<8} {summary}"[:220])
        # The card appears only when money is about to move, the owner must decide, or the run is stopped.
        if (kind == "tool_call" and str(data.get("tool", "")).startswith("vtpass")) or kind == "kill" \
                or (kind == "policy" and (data.get("verdict") in ("allow", "ask") or data.get("alert"))):
            self.active = True
        f = self.fields
        if kind == "saw" and data.get("source") == "meter":
            f["meter"], f["days"] = f"{data['units_kwh']:.1f} kWh", f"{data['days_left']:.1f}"
        elif kind == "decided" and data.get("step") == "plan":
            f["need"] = NEED_LABEL.get(data.get("action"), "-")
            f["amount"] = ngn(data.get("amount_ngn")) if data.get("action") == "buy" else "-"
        elif kind == "decided" and data.get("step") == "amount check":
            f["amount"] = ngn(data.get("used_amount_ngn"))
        elif kind == "policy":
            label = VERDICT_LABEL.get(data["verdict"], data["verdict"])
            if data["verdict"] != "allow" and data.get("reasons"):
                label += f" ({data['reasons'][0].split(';')[0].split(':')[0][:60]})"
            f["policy"] = label
            if data.get("amount_ngn"):
                f["amount"] = ngn(data["amount_ngn"])
        elif kind == "tool_call" and data.get("tool") in STEP_LABEL:
            f["status"] = STEP_LABEL[data["tool"]] + "..."
        elif kind == "kill":
            f["status"] = "Stopped by kill switch"
        elif kind == "end":
            f["status"] = END_LABEL.get(data.get("outcome"), str(data.get("outcome")).title())
        if self.active and kind != "tool_result":
            self.flush()

    def text(self) -> str:
        f = self.fields
        return card("MeterMinder", [
            ("Run", f.get("run", "")),
            ("Meter", f.get("meter", "")),
            ("Days left", f.get("days", "")),
            ("Need to buy", f.get("need", "")),
            ("Amount", f.get("amount", "")),
            ("Policy", f.get("policy", "")),
            ("Spent", ngn(self.trace.cost["ngn_spent"]) if self.trace.cost["ngn_spent"] else "NGN 0"),
            ("Status", f.get("status", "Working...")),
        ])

    def flush(self) -> None:
        if self.chat_id is None:
            return
        text = self.clean(self.text())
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
        self.untrusted_texts: list[str] = []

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
        text = redact_untrusted(text, self.untrusted_texts)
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
            self.notify(card("Kill switch ON", [("Action", "Nothing will be bought until you send /resume")]))
            return
        if command == "/resume":
            if role == "owner":
                self.kill_path.unlink(missing_ok=True)
                self.log("human", "human", {"by": "owner", "action": "kill switch off"})
                self.notify(card("Kill switch off", [("Action", "Resumes on the next run")]))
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
        # Replace the buttons with the outcome so the card never looks stuck.
        msg = cb.get("message") or {}
        chat_id, message_id = (msg.get("chat") or {}).get("id"), msg.get("message_id")
        if chat_id and message_id and self.role_of(user_id) == "owner":
            status = {"approved": "Approved, buying now", "denied": "Denied, nothing bought"}.get((pending or {}).get("status", ""), "Expired, nothing bought")
            if not (pending and pending["id"] == approval_id):
                status = "Expired, nothing bought"
            try:
                self.bot.edit(int(chat_id), int(message_id), f"{msg.get('text', 'Approval needed')}\nStatus: {status}")
            except TelegramError:
                pass

    def is_killed(self) -> bool:
        self.poll()
        return self.kill_path.exists()

    # Status.

    def status_text(self) -> str:
        meter = self.meter()
        meter.advance(self.now())
        ledger = self.purchaser.ledger
        spent = ledger.month_committed_ngn(self.now()) if ledger.verify().ok else 0
        lim = self.cfg.limits
        return card("MeterMinder status", [
            ("Meter", f"{meter.units_kwh:.1f} kWh"),
            ("Days left", f"{meter.days_left():.1f}"),
            ("Spent this month", f"{ngn(spent) if spent else 'NGN 0'} of {ngn(lim.monthly_budget_ngn)}"),
            ("Kill switch", "ON" if self.kill_path.exists() else "off"),
        ])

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

    def requested_amount(self, fact: dict[str, Any], meter: MeterState) -> int | None:
        """Naira a household request asks for: stated directly, or converted from units at the band tariff."""
        if fact.get("amount_ngn"):
            return int(fact["amount_ngn"])
        if fact.get("units_kwh") and fact.get("kind") != "reading":
            step = self.cfg.limits.amount_step_ngn
            return int(math.ceil(amount_for(float(fact["units_kwh"]), meter.band) / step) * step)
        return None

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
        monitor = Monitor(self.bot, self.cfg.owner_id, self.trace, self.echo, started=start,
                          clean=lambda t: redact_untrusted(t, self.untrusted_texts))
        self.trace.listeners.append(monitor)
        self.purchaser = self.purchaser_factory(self.trace, self.is_killed)
        brain = self.brain_factory(self.trace)
        event = os.environ.get("GITHUB_EVENT_NAME", "")
        if event == "workflow_dispatch" and os.environ.get("MM_TRIGGER") == "timer":
            event = "timer"
        trigger = {"schedule": "scheduled run", "timer": "scheduled run (timer)", "workflow_dispatch": "manual dispatch"}.get(event, "command line")
        self.log("start", "agent", {"mode": self.cfg.mode, "llm": brain.provider.name, "trigger": trigger})
        try:
            summary = self._run(brain, inbox or self.cfg.inbox_dir, defer_llm)
        except Exception as exc:  # never die silently: record, alert, save state
            self.log("alert", "agent", {"message": "run crashed; no purchase was in flight unless the ledger shows an unresolved attempt", "error": f"{type(exc).__name__}: {exc}"[:300]})
            self.notify(card("MeterMinder error", [("Error", type(exc).__name__), ("Action", "Will retry next run")]), dedupe=f"crash:{type(exc).__name__}")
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
        self.untrusted_texts += [q["text"] for q in queued if q["role"] not in ("owner", "member")]
        for item in queued:
            self.state.fact_counter += 1
            fact = brain.extract(f"f{self.state.fact_counter}", item["text"], item["source"], item["sender_id"], item["role"])
            record = {**fact.for_planner(), "sender_id": item["sender_id"], "ts": now.isoformat()}
            if fact.suspicious:
                origin = item["source"].replace("file:", "file ") if item["role"] == "document" else f"{item['role'].title()} (Telegram)"
                why = fact.suspicion_reason.replace("code tripwire: ", "") if fact.suspicion_reason.startswith("code tripwire") else "flagged by the model (details in the trace)"
                about_money = fact.instruction == "buy" or fact.amount_ngn or fact.kind in ("reading", "supply") \
                    or re.search(r"\b(meter|electric|electricity|energy|power|prepaid|units?|kwh|naira|ngn|disco|nepa|light bill)\b|₦", item["text"], re.I)
                if item["role"] in ("owner", "member") or about_money:
                    self.notify(card("Blocked a suspicious message", [("From", origin), ("Why", why), ("Action", "Ignored, nothing bought")]),
                                dedupe=f"sus:{hashlib.sha256(item['text'].encode()).hexdigest()[:12]}")
                else:
                    self.log("decided", "code", {"step": "suspicious input", "action": "ignored; not about electricity, so no alert sent", "source": item["source"]})
            elif fact.trusted and (fact.kind == "reading" and fact.units_kwh is not None or reading_in_text(item["text"]) is not None):
                value = fact.units_kwh if fact.kind == "reading" and fact.units_kwh is not None else reading_in_text(item["text"])
                ok, why = meter.apply_reading(value, now, f"{item['role']} via {item['source']}")
                self.log("decided", "code", {"step": "meter reading", "units_kwh": value, "accepted": ok, "reason": why})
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

        low = days_left < self.cfg.household.buy_below_days
        # An owner-approved purchase runs as approved, with no new planning.
        approval = None
        pending = self.state.pending_approval
        if pending and pending["status"] == "pending" and self.now() >= datetime.fromisoformat(pending["expires_at"]):
            pending["status"] = "expired"
            self.log("decided", "code", {"step": "approval", "result": "expired; treated as deny", "approval_id": pending["id"]})
            self.notify(card("Approval expired", [("Amount", ngn(pending["amount_ngn"])), ("Action", "Nothing bought")]))
        if pending and pending["status"] == "approved":
            approval = policy.Approval(int(pending["decided_by"]), int(pending["amount_ngn"]), datetime.fromisoformat(pending["expires_at"]))
            plan_dict = {"action": "buy", "amount_ngn": pending["amount_ngn"], "reason": f"owner approved: {pending['reason']}", "conflicts": [], "facts_used": pending.get("facts_used", [])}
            self.log("decided", "code", {"step": "plan", "provider": "owner approval", **plan_dict})
        elif pending and pending["status"] == "pending":
            return RunSummary("", "waiting", "waiting for the owner to approve or deny")
        else:
            if pending and pending["status"] in ("denied", "expired"):
                # A no (or no answer) settles that request, so the same message never asks again.
                asked_at = datetime.fromisoformat(pending["expires_at"]) - timedelta(hours=self.cfg.limits.approval_ttl_hours)
                for f in self.state.facts:
                    if f["instruction"] == "buy" and (f["id"] in pending.get("facts_used", []) or datetime.fromisoformat(f["ts"]) <= asked_at):
                        f["consumed"] = True
                self.state.pending_approval = None
                facts = self.recent_facts()
                trusted_buys = [f for f in trusted_buys if not f.get("consumed")]
            needs_plan = days_left < self.cfg.household.buy_below_days or trusted_buys or any(f["ts"] == now.isoformat() for f in facts)
            if not needs_plan:
                self.log("decided", "code", {"step": "plan", "provider": "code", "action": "hold", "reason": f"{days_left:.1f} days left; nothing new to act on"})
                return RunSummary("", "idle", f"{days_left:.1f} days left")
            situation = {
                "forecast_says": "buy" if low else "no need",
                "days_left": round(days_left, 2), "units_kwh": meter.units_kwh, "supply_hours_per_day": meter.supply_hours_per_day,
                "buy_below_days": self.cfg.household.buy_below_days, "suggested_amount_ngn": suggested,
                "auto_buy_cap_ngn": self.cfg.limits.auto_buy_cap_ngn,
                "budget_left_ngn": max(self.cfg.limits.monthly_budget_ngn - self.purchaser.ledger.month_committed_ngn(now), 0),
                "facts": [{k: f.get(k) for k in ("id", "source", "sender_role", "kind", "summary", "instruction", "amount_ngn", "units_kwh", "suspicious")}
                          for f in facts if f in instructions or f["instruction"] not in ("buy", "hold") or f["sender_role"] not in ("owner", "member")],
            }
            plan_dict = brain.plan(situation)
            if plan_dict is None:
                return RunSummary("", "hold", "planner output was invalid")
            # Numbers are code's job. If the forecast says buy and the planner holds without a trusted
            # household reason (a hold instruction it cites, or a conflict), the planner misread the numbers.
            cited_hold = any(f["id"] in plan_dict["facts_used"] for f in trusted_holds)
            if low and plan_dict["action"] == "hold" and not cited_hold and not trusted_holds and not plan_dict["conflicts"]:
                self.log("decided", "code", {"step": "plan override", "planner_action": "hold", "used_action": "buy",
                                             "reason": f"forecast is {days_left:.1f} days, below {self.cfg.household.buy_below_days:g}; planner gave no household reason to hold"})
                plan_dict = {**plan_dict, "action": "buy", "amount_ngn": suggested,
                             "reason": f"{days_left:.1f} days of units left", "facts_used": ["meter"] + plan_dict["facts_used"]}

        # Code checks on the plan before policy: is there a verifiable need, and is the amount grounded?
        by_id = {f["id"]: f for f in facts}
        refs = []
        dropped = []
        for fid in plan_dict["facts_used"]:
            if fid == "meter":
                refs.append(policy.FactRef("meter forecast"))
            elif fid in by_id:
                f = by_id[fid]
                household = f["sender_role"] in ("owner", "member")
                if not household and plan_dict["action"] == "buy" and (approval is not None or low or trusted_buys):
                    dropped.append(fid)  # an outside document cannot justify spending; code's own reason stands
                    continue
                sender = f["sender_id"] if household else -1
                refs.append(policy.FactRef(f["kind"], sender, f["suspicious"], f.get("suspicion_reason", "")))
        if dropped:
            self.log("decided", "code", {"step": "justification check", "ignored_facts": dropped,
                                         "reason": "planner cited outside documents; the purchase rests on the forecast or household request only"})
        conflicts = list(plan_dict["conflicts"])
        if trusted_buys and trusted_holds and not conflicts:
            conflicts.append(f"'{trusted_buys[-1]['summary']}' vs '{trusted_holds[-1]['summary']}'")
        need_verified = approval is not None or days_left < self.cfg.household.buy_below_days or bool(trusted_buys)
        amount = plan_dict["amount_ngn"]
        if plan_dict["action"] == "buy" and approval is None:
            grounded = (self.requested_amount(trusted_buys[-1], meter) if trusted_buys else None) or suggested
            if not (0.5 * grounded <= amount <= 1.5 * grounded):
                self.log("decided", "code", {"step": "amount check", "planner_amount_ngn": amount, "used_amount_ngn": grounded,
                                             "reason": "planner amount was far from the forecast or the trusted request"})
                amount = grounded

        if plan_dict["action"] == "ask" or conflicts:
            household_conflict = f"'{trusted_buys[-1]['summary']}' vs '{trusted_holds[-1]['summary']}'" if trusted_buys and trusted_holds else ""
            text = card("Your decision needed", [("Days left", f"{days_left:.1f}"),
                                                 ("Conflict", household_conflict or "the planner found conflicting instructions (details in the trace)"),
                                                 ("Reply", "buy or hold")])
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
            requester = trusted_buys[-1]["sender_role"].title() if trusted_buys else "Forecast"
            units_est = units_for(decision.amount_ngn, meter.band)
            self.notify(card("Approval needed", [("Amount", ngn(decision.amount_ngn)),
                                                 ("Units", f"about {units_est:.0f} kWh (about {units_est / meter.daily_kwh:.0f} days)"),
                                                 ("Requested by", requester), ("Days left now", f"{days_left:.1f}"),
                                                 ("Why asking", decision.reasons[0].split(";")[0].split(":")[0][:70]), ("Expires", expires.astimezone(LAGOS).strftime("%H:%M WAT") + ", no answer means no")]),
                        buttons=[[{"text": f"Approve NGN {decision.amount_ngn:,}", "callback_data": f"approve:{approval_id}"},
                                  {"text": "Deny", "callback_data": f"deny:{approval_id}"}]])
            return RunSummary("", "asked", f"approval requested for NGN {decision.amount_ngn:,}")
        if decision.alert:
            self.notify(card("Purchase refused", [("Why", decision.reasons[0][:120])]), dedupe=f"deny:{decision.reasons[0][:60]}")
        if report.note and not report.delivered:
            self.notify(card("Payment not confirmed yet", [("Action", "Will check again next run, no new purchase until then")]), dedupe=f"note:{report.note[:60]}")
        if report.delivered:
            r = report.result
            expected = units_for(decision.amount_ngn, meter.band)
            try:
                reported = float(str(r.units).split()[0]) if r.units else None
            except ValueError:
                reported = None
            units = expected if reported is None else min(reported, expected)
            if reported is not None and abs(reported - expected) > 0.2 * expected:
                # Too few units can mean a debt deduction; too many is usually a sandbox placeholder.
                # Crediting the smaller figure means the agent never thinks it has more power than it does.
                self.log("decided", "code", {"step": "units check", "vendor_kwh": reported, "tariff_kwh": round(expected, 2),
                                             "credited_kwh": round(units, 2), "reason": "vendor and tariff disagree; crediting the smaller"})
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
            token = r.token or "-"
            if token.isdigit() and len(token) == 20:
                token = " ".join(token[i:i + 4] for i in range(0, 20, 4))
            self.notify(card("Electricity bought", [("Token", token), ("Units", f"{units:.1f} kWh"),
                                                    ("Amount", ngn(decision.amount_ngn)), ("Days left", f"{meter.days_left():.1f}"),
                                                    ("Budget left", ngn(left) if left else "NGN 0")]))
            return RunSummary("", "bought", f"NGN {decision.amount_ngn:,}, {units:.1f} kWh")
        return RunSummary("", decision.verdict.value, "; ".join(decision.reasons))
