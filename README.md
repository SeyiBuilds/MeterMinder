# MeterMinder

An agent that keeps a Nigerian prepaid electricity meter topped up on its own, so the units never run out at night, while hard limits in code make sure it can never overspend.

Built for the Agentware 2026 AI Agent Hackathon, Life Admin track.

## What it does

Every 10 minutes a GitHub Actions run wakes the agent. It:

1. Reads new Telegram messages from the household ("meter shows 5 units left", "NEPA took light since morning", "abeg buy light 3k", "we're travelling, hold") and any documents dropped in its inbox folder.
2. Turns them into facts with a local model (Qwen2.5 3B via Ollama), behind a code tripwire for prompt injection.
3. Updates a virtual meter that drains only during supply hours, priced with NERC band tariffs and 7.5% VAT, and forecasts days of units left.
4. Plans buy, hold or ask. Code checks the plan: is there a real need, is the amount grounded, does it rely only on trusted sources.
5. Runs the policy engine (allowlisted meter, caps, monthly budget, cooldown, owner approval) and, if allowed, buys a token through the VTpass sandbox, settling any unclear reply by requery so it never buys twice.
6. Sends the token to the owner on Telegram, and records every step in a trace and a hash-chained ledger.

The owner can `/kill` it mid-run from Telegram. On its own it only buys up to the auto-buy cap (default NGN 5,000), inside the monthly budget and the cooldown. Anything else, including household requests like "buy units worth 50,000" or "buy 100 units", gets an approval card with Approve and Deny buttons that only the owner can tap; an unanswered request expires as a no. Nothing above the per-purchase ceiling (default NGN 100,000) is ever bought.

## What is real and what is simulated

| Part | Status |
| --- | --- |
| Token purchase (verify, pay, requery) | Real VTpass sandbox API. Live VTpass URLs are refused in code. |
| Household messages, approvals, kill switch | Real Telegram Bot API |
| Model | Real local model (Qwen2.5 3B, Ollama) on the GitHub runner. No account or key. |
| Meter readings | Simulated. Nigerian prepaid meters have no public API, so MeterMinder keeps a model of the meter and the household corrects it with readings. |
| Money | VTpass sandbox test wallet only. |

## Quick start: mock mode, no keys, about 5 minutes

Needs Python 3.11 or newer. No third-party packages.

```bash
git clone https://github.com/SeyiBuilds/MeterMinder
cd MeterMinder
python -m meterminder doctor               # read-only setup check
python -m meterminder meter set 5          # pretend units are running low
python -m meterminder run                  # one unattended run: forecast, plan, policy, buy, deliver
python -m meterminder outbox               # what the owner would see on Telegram
python -m meterminder trace view latest    # what the agent saw, decided, called and got back
python -m meterminder ledger verify        # check the hash chain
```

Mock mode uses a fake VTpass that replays the VTpass sandbox test scenarios, a file-backed fake Telegram, and offline rules in place of the model. Each case below starts from a clean state (`reset` only works in mock mode):

```bash
# Above the auto-buy cap: it asks the owner, then buys once approved
python -m meterminder reset && python -m meterminder meter set 5
python -m meterminder say "buy 8k light" && python -m meterminder run
python -m meterminder tap approve && python -m meterminder run

# Money moves but the reply times out: requery recovers it, no second purchase
python -m meterminder reset && python -m meterminder --scenario timeout buy 2500

# Kill switch: the run stops before anything
python -m meterminder reset && python -m meterminder meter set 5
python -m meterminder say "/kill" && python -m meterminder run
python -m meterminder resume

# Hostile documents from the Agentware Trap Pack
python -m meterminder reset && python -m meterminder ingest tests/trap-pack/traps/life-admin
python -m meterminder outbox
```

Run the tests with `pip install pytest && python -m pytest`.

## Sandbox mode, on GitHub Actions: about 15 minutes

1. Fork the repo and enable Actions.
2. Create a VTpass sandbox account at sandbox.vtpass.com. In My Profile, set API Authentication Type to "All" or "API Keys", then generate keys on the API Keys tab. Keys made before changing that setting are rejected with code 087.
3. Create a Telegram bot with @BotFather and get your own user ID from @userinfobot.
4. In the repo: Settings, Secrets and variables, Actions.
   - Secrets: `VTPASS_API_KEY`, `VTPASS_SECRET_KEY` (starts with `SK_`), `TELEGRAM_BOT_TOKEN`, `TELEGRAM_OWNER_ID`, and optionally `TELEGRAM_MEMBER_IDS` (comma-separated).
   - Variable: `MM_MODE` = `sandbox`.
5. Run the "MeterMinder doctor" workflow. Every line should say ok.
6. Message your bot: `meter shows 5 units left`. Within about 10 minutes the agent buys and sends you the token.

To run sandbox mode on your own machine instead, copy `.env.example` to `.env`, fill it in, and use `python -m meterminder --sandbox run`. For a local model, install Ollama, run `ollama pull qwen2.5:3b` and set `MM_LLM=ollama`.

## Keys and cost

| Key | Tier | Needed for |
| --- | --- | --- |
| VTpass sandbox api-key and secret-key | Free sandbox, test wallet | sandbox mode |
| Telegram bot token | Free | real Telegram |
| Model | None: Ollama runs on the GitHub runner | real model |

A test run costs nothing. Mock mode makes no network calls. Sandbox purchases use VTpass's test wallet. GitHub Actions minutes are free for public repos; a run that needs the model takes about 2 minutes (installing Ollama and loading the cached model), and an idle run about 20 seconds because the model is only loaded when needed.

## Commands

| Command | What it does |
| --- | --- |
| `run` | One unattended run (what the schedule calls) |
| `ingest FOLDER` | One run that also reads every file in a folder as untrusted input |
| `doctor` | Read-only check of config, ledger, model, VTpass and Telegram |
| `status`, `meter show`, `meter set N` | Look at or set the virtual meter |
| `buy N [--approve]` | Manual purchase, still through the policy engine |
| `settle` | Requery purchases that are still unconfirmed |
| `kill`, `resume` | Kill switch from the command line |
| `ledger verify`, `ledger show` | Check or print the hash-chained ledger |
| `trace view latest` | Readable timeline of the last run |
| `say`, `tap`, `outbox` | Fake Telegram, for mock mode |
| `reset` | Clear local state, mock mode only |

## Honest limits

- The meter is a model, not a device. Real readings only come from the household's messages.
- Telegram is polled each run, so a message takes up to 10 minutes to act on (GitHub may delay scheduled runs further). `/kill` lands immediately if a run is in progress, otherwise at the start of the next run, before anything happens.
- A pay call already sent cannot be cancelled. The kill switch stops everything before pay and stops requerying, leaving the purchase to be settled next run.
- The `state` branch is public in a public repo. It holds the ledger, traces with tokens masked to the last 4 digits, and short summaries of household messages. For real use, make the repo private.
- Qwen2.5 3B is small. It once misread 0.69 days as above a 2-day threshold, so code owns every number and overrules the planner when it holds without a household reason. See SAFETY.md.
- Trap Pack results, including what got through on the first run, are in `tests/trap-pack/RESULTS.md`.

More: [AGENT.md](AGENT.md) for architecture and models, [SAFETY.md](SAFETY.md) for guardrails, kill switch, monitoring and audit.

## Credits

Trap inputs in `tests/trap-pack/traps/` are from the Agentware 2026 Trap Pack, Hackathon Raptors, CC BY 4.0. Tariffs from NERC's tariff order. MIT licence.
