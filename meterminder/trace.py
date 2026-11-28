"""Run traces: one JSONL file per run recording what the agent saw, decided, called and got back.

Every event carries an actor: agent, llm, code, vtpass, telegram or human. Human actions
(approvals, /kill) are logged as such, so the trace never hides that a person stepped in.
Secrets are masked before anything is written.
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

SECRET_HINTS = ("api_key", "secret", "password", "bot_token", "authorization")


def mask(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            key = str(k).lower()
            if any(h in key for h in SECRET_HINTS):
                out[k] = "***"
            elif key == "token" and isinstance(v, str) and v:
                out[k] = "**** " + v.replace(" ", "")[-4:]
            else:
                out[k] = mask(v)
        return out
    if isinstance(value, (list, tuple)):
        return [mask(v) for v in value]
    return value


def new_run_id(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


class Trace:
    def __init__(self, directory: str | Path, run_id: str, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.path = Path(directory) / f"{run_id}.jsonl"
        self.run_id = run_id
        self.now = now
        self.seq = 0
        self.listeners: list[Callable[[dict[str, Any]], None]] = []
        self.cost = {"llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "ngn_spent": 0}
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def __call__(self, kind: str, actor: str, data: dict[str, Any]) -> None:
        self.event(kind, actor, data)

    def event(self, kind: str, actor: str, data: dict[str, Any]) -> dict[str, Any]:
        self.seq += 1
        event = {
            "run_id": self.run_id,
            "seq": self.seq,
            "ts": self.now().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "kind": kind,
            "actor": actor,
            "data": mask(data),
        }
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        for listener in self.listeners:
            try:
                listener(event)
            except Exception:  # a broken monitor must never stop the run
                pass
        return event

    def add_llm_usage(self, usage: dict[str, Any] | None) -> None:
        self.cost["llm_calls"] += 1
        if usage:
            self.cost["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
            self.cost["completion_tokens"] += int(usage.get("completion_tokens") or 0)


def view(path: str | Path) -> str:
    """Readable timeline of one run, for judges."""
    lines = []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        e = json.loads(raw)
        data = e.get("data", {})
        summary = "; ".join(f"{k}={v}" for k, v in data.items() if k != "rules_checked")
        if "rules_checked" in data:
            summary += f"; rules_checked={len(data['rules_checked'])}"
        summary = summary.replace("\n", " / ")
        lines.append(f"{e['ts'][11:19]}  #{e['seq']:<3} {e['kind']:<12} {e['actor']:<8} {summary}")
    return "\n".join(lines)
