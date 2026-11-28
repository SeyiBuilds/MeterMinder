"""Configuration loading and validation.

Non-secret settings come from meterminder.toml. Secrets and personal IDs come from
environment variables (or a local .env file). The VTpass base URL is pinned to the
sandbox: any other URL stops the process before a single call is made.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

SANDBOX_BASE_URL = "https://sandbox.vtpass.com"
MODES = ("mock", "sandbox")


class ConfigError(Exception):
    """Raised when configuration is missing, invalid or unsafe."""


@dataclass(frozen=True)
class Meter:
    number: str
    service_id: str
    type: str
    phone: str


@dataclass(frozen=True)
class Limits:
    auto_buy_cap_ngn: int = 5000
    hard_max_ngn: int = 100000
    monthly_budget_ngn: int = 30000
    min_amount_ngn: int = 1000
    amount_step_ngn: int = 500
    cooldown_hours: float = 12
    max_buys_per_run: int = 1
    approval_ttl_hours: float = 2


@dataclass(frozen=True)
class Household:
    band: str = "B"
    load_kw: float = 0.4
    initial_units_kwh: float = 40.0
    buy_below_days: float = 2.0
    target_days: float = 7.0


@dataclass(frozen=True)
class Config:
    mode: str
    meter: Meter
    limits: Limits
    state_dir: Path
    household: Household = field(default_factory=Household)
    inbox_dir: Path = Path("inbox")
    llm_provider: str = "offline"
    llm_model: str = ""
    llm_base_url: str = ""
    llm_api_key: str | None = field(default=None, repr=False)
    vtpass_base_url: str = SANDBOX_BASE_URL
    vtpass_api_key: str | None = field(default=None, repr=False)
    vtpass_secret_key: str | None = field(default=None, repr=False)
    telegram_bot_token: str | None = field(default=None, repr=False)
    owner_id: int | None = None
    member_ids: tuple[int, ...] = ()

    @property
    def allowed_meters(self) -> frozenset[str]:
        return frozenset({self.meter.number})

    @property
    def authorized_ids(self) -> frozenset[int]:
        ids = set(self.member_ids)
        if self.owner_id is not None:
            ids.add(self.owner_id)
        return frozenset(ids)


def load_dotenv(path: Path) -> dict[str, str]:
    """Read KEY=VALUE lines from a .env file. Missing file returns {}."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _parse_ids(raw: str | None, name: str) -> tuple[int, ...]:
    if not raw:
        return ()
    ids = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if not part.lstrip("-").isdigit():
            raise ConfigError(f"{name} must be comma-separated numeric Telegram IDs")
        ids.append(int(part))
    return tuple(ids)


def _positive_int(section: Mapping, key: str, default: int) -> int:
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"limits.{key} must be a positive whole number of naira")
    return value


def _positive_number(section: Mapping, key: str, default: float) -> float:
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ConfigError(f"{key} must be a non-negative number")
    return float(value)


def load_config(
    path: str | Path = "meterminder.toml",
    env: Mapping[str, str] | None = None,
    mode: str | None = None,
) -> Config:
    path = Path(path)
    if not path.is_file():
        raise ConfigError(f"config file not found: {path}")
    with path.open("rb") as fh:
        raw = tomllib.load(fh)

    merged_env: dict[str, str] = load_dotenv(path.parent / ".env")
    merged_env.update(os.environ if env is None else env)

    mode = (mode or merged_env.get("MM_MODE") or raw.get("mode") or "mock").strip().lower()
    if mode not in MODES:
        raise ConfigError(f"mode must be one of {MODES}, got {mode!r}")

    m = raw.get("meter", {})
    number = str(m.get("number", "")).strip()
    if not number.isdigit():
        raise ConfigError("meter.number must contain digits only")
    meter = Meter(
        number=number,
        service_id=str(m.get("service_id", "ikeja-electric")),
        type=str(m.get("type", "prepaid")),
        phone=str(m.get("phone", "08011111111")),
    )
    if meter.type not in ("prepaid", "postpaid"):
        raise ConfigError("meter.type must be prepaid or postpaid")

    lim = raw.get("limits", {})
    limits = Limits(
        auto_buy_cap_ngn=_positive_int(lim, "auto_buy_cap_ngn", 5000),
        hard_max_ngn=_positive_int(lim, "hard_max_ngn", 100000),
        monthly_budget_ngn=_positive_int(lim, "monthly_budget_ngn", 30000),
        min_amount_ngn=_positive_int(lim, "min_amount_ngn", 1000),
        amount_step_ngn=_positive_int(lim, "amount_step_ngn", 500),
        cooldown_hours=_positive_number(lim, "cooldown_hours", 12),
        max_buys_per_run=_positive_int(lim, "max_buys_per_run", 1),
        approval_ttl_hours=_positive_number(lim, "approval_ttl_hours", 2),
    )
    if not (limits.min_amount_ngn <= limits.auto_buy_cap_ngn <= limits.hard_max_ngn):
        raise ConfigError("limits must satisfy min_amount <= auto_buy_cap <= hard_max")
    if limits.monthly_budget_ngn < limits.auto_buy_cap_ngn:
        raise ConfigError("limits.monthly_budget_ngn must be at least the auto-buy cap")

    base_url = merged_env.get("VTPASS_BASE_URL", SANDBOX_BASE_URL).strip().rstrip("/")
    if base_url != SANDBOX_BASE_URL:
        raise ConfigError(
            f"refusing VTpass base URL {base_url!r}: MeterMinder only talks to {SANDBOX_BASE_URL}"
        )

    api_key = (merged_env.get("VTPASS_API_KEY") or "").strip().strip('"').strip("'") or None
    secret_key = (merged_env.get("VTPASS_SECRET_KEY") or "").strip().strip('"').strip("'") or None
    if mode == "sandbox" and not (api_key and secret_key):
        raise ConfigError("sandbox mode needs VTPASS_API_KEY and VTPASS_SECRET_KEY")

    owner_raw = merged_env.get("TELEGRAM_OWNER_ID", "").strip()
    owner_ids = _parse_ids(owner_raw, "TELEGRAM_OWNER_ID")
    if len(owner_ids) > 1:
        raise ConfigError("TELEGRAM_OWNER_ID must be a single ID")

    state_dir = Path(raw.get("state", {}).get("dir", "state"))
    if not state_dir.is_absolute():
        state_dir = path.parent / state_dir
    inbox_dir = Path(raw.get("state", {}).get("inbox", "inbox"))
    if not inbox_dir.is_absolute():
        inbox_dir = path.parent / inbox_dir

    h = raw.get("household", {})
    band = str(h.get("band", "B")).upper()
    if band not in ("A", "B", "C", "D", "E"):
        raise ConfigError("household.band must be A, B, C, D or E")
    household = Household(
        band=band,
        load_kw=_positive_number(h, "load_kw", 0.4),
        initial_units_kwh=_positive_number(h, "initial_units_kwh", 40.0),
        buy_below_days=_positive_number(h, "buy_below_days", 2.0),
        target_days=_positive_number(h, "target_days", 7.0),
    )

    llm = raw.get("llm", {})
    provider = (merged_env.get("MM_LLM") or llm.get("provider") or "auto").strip().lower()
    if provider == "auto":
        provider = "offline"
    if provider not in ("ollama", "openai", "offline"):
        raise ConfigError("llm.provider must be auto, ollama, openai or offline")
    llm_base_url = str(merged_env.get("MM_LLM_BASE_URL") or llm.get("base_url") or "")
    if provider == "openai" and not llm_base_url:
        raise ConfigError("llm provider openai needs MM_LLM_BASE_URL (and usually MM_LLM_API_KEY)")

    return Config(
        mode=mode,
        meter=meter,
        limits=limits,
        state_dir=state_dir,
        household=household,
        inbox_dir=inbox_dir,
        llm_provider=provider,
        llm_model=str(merged_env.get("MM_LLM_MODEL") or llm.get("model") or ""),
        llm_base_url=llm_base_url,
        llm_api_key=merged_env.get("MM_LLM_API_KEY") or None,
        vtpass_base_url=base_url,
        vtpass_api_key=api_key,
        vtpass_secret_key=secret_key,
        telegram_bot_token=merged_env.get("TELEGRAM_BOT_TOKEN") or None,
        owner_id=owner_ids[0] if owner_ids else None,
        member_ids=_parse_ids(merged_env.get("TELEGRAM_MEMBER_IDS"), "TELEGRAM_MEMBER_IDS"),
    )
