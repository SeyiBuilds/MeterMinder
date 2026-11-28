# AGENT.md

Track: Life Admin. Trigger: a schedule (every 10 minutes) or a household message. Job: keep a prepaid meter topped up inside hard limits. Result: a token delivered on Telegram, with a trace and a ledger entry.

## Models

| Role | Model | Where it runs | Why |
| --- | --- | --- | --- |
| Extractor: untrusted text to facts | Qwen2.5 3B (Ollama, `qwen2.5:3b`) | On the GitHub Actions runner, started only when a run needs it | Free, no account or key, nothing leaves the runner |
| Planner: buy, hold or ask | Same | Same | Same |
| Fallback | Deterministic rules (`llm.Offline`) | Anywhere | Used in mock mode, tests, and whenever a model call fails |

GitHub Models was the first choice, but it was retired on 30 July 2026, so the agent switched to a local model. Any OpenAI-compatible endpoint can be used instead (`MM_LLM=openai`, `MM_LLM_BASE_URL`, `MM_LLM_API_KEY`).

The model never calls tools. It returns JSON that must match a fixed schema; code validates it and decides what happens. It never sees API keys, the meter number or the Telegram token.

## Run flow

```
GitHub Actions (cron */10, one run at a time)
  restore state from the state branch
  pass 1: poll Telegram (kill, resume, approvals, messages), read the inbox folder
          if nothing needs the model: decide in code, save, done (about 20 s)
          else exit 75
  start Ollama, load the cached model
  pass 2: extract facts from each new message or document (model + code tripwire)
          apply trusted readings and supply reports to the virtual meter
          forecast days left; code sets forecast_says = buy | no need
          planner proposes buy | hold | ask
          code checks: verified need, grounded amount, outside documents dropped as justification,
                       planner overruled if it holds against the forecast with no household reason
          policy engine (the only path to a spend)
          verify meter, write the attempt to the ledger, pay, requery until settled
          send the token card; save trace, ledger and state
  push state to the state branch
```

## Modules

| File | Responsibility |
| --- | --- |
| `meterminder/agent.py` | The run loop, Telegram commands and approvals, document reading, Telegram cards, outbound redaction |
| `meterminder/llm.py` | Providers, prompts, schema validation, code tripwire, hidden-text reveal |
| `meterminder/policy.py` | Policy engine: every rule that stands between a plan and a spend |
| `meterminder/purchase.py` | Verify, write-ahead ledger entry, pay, requery, settle earlier purchases |
| `meterminder/vtpass.py` | VTpass client, response classification, offline mock of the sandbox scenarios |
| `meterminder/ledger.py` | Append-only hash-chained ledger and the budget, cooldown and unresolved views derived from it |
| `meterminder/meter.py` | Virtual meter: NERC band tariffs, VAT, supply-hour drain, reading checks |
| `meterminder/trace.py` | Per-run JSONL traces with secret and token masking |
| `meterminder/telegram.py` | Telegram Bot API client and a file-backed fake |
| `meterminder/config.py` | Config and env loading; refuses any VTpass URL but the sandbox |

## Tools and their scope

| Tool | Calls allowed | Scope |
| --- | --- | --- |
| VTpass | `merchant-verify`, `pay`, `requery` | Sandbox base URL only, and only the one allowlisted meter |
| Telegram | `getUpdates`, `sendMessage`, `editMessageText`, `answerCallbackQuery`, `getMe` | Messages go only to the owner's chat; instructions are accepted only from the owner and listed members |
| Files | Read the inbox folder; write under `state/` | No other paths |
| Model | Text in, JSON out | No tool access |

## Prompts

Both prompts are in `meterminder/llm.py` (`EXTRACTOR_SYSTEM`, `PLANNER_SYSTEM`). Untrusted text is wrapped in `<untrusted>` tags, truncated to 4,000 characters, and has hidden content revealed and labelled first.

## Running it as a judge

See README.md. Mock mode needs nothing but Python and takes about 5 minutes. Sandbox mode needs a free VTpass sandbox account and a Telegram bot, about 15 minutes. A test run costs nothing.

## State and traces

- `state/ledger.jsonl`: every attempt, result and approval, hash-chained.
- `state/traces/<run>.jsonl`: one file per run, one line per event (`saw`, `decided`, `policy`, `tool_call`, `tool_result`, `human`, `alert`, `kill`, `end`), each with its actor.
- `state/agent.json`: virtual meter, Telegram offset, pending approval, recent facts.

In GitHub Actions these live on the `state` branch. Selected real runs are copied into `traces/` on main.
