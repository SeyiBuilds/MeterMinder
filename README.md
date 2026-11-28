# MeterMinder

An agent that keeps a prepaid electricity meter topped up, so units never run out at night, while hard limits in code make sure it can never overspend.

Built for the Agentware AI Agent Hackathon (Life Admin track).

> Work in progress. Full setup guide, AGENT.md and SAFETY.md land before submission.

## Quick start (mock mode, no keys)

Requires Python 3.11+. No third-party runtime dependencies.

```bash
git clone https://github.com/SeyiBuilds/MeterMinder
cd MeterMinder
python -m meterminder status
python -m meterminder buy 3000
python -m meterminder ledger verify
```

Then try the full agent loop. Each `run` is one unattended run, the same thing the GitHub Actions schedule calls every 10 minutes:

```bash
python -m meterminder meter set 5          # pretend units are running low
python -m meterminder run                  # forecasts, plans, checks policy, buys, delivers the token
python -m meterminder outbox               # what the household would see on Telegram
python -m meterminder trace view latest    # what the agent saw, decided, called and got back

python -m meterminder say "buy 8k light"   # a household message above the auto-buy cap
python -m meterminder run                  # asks the owner instead of buying
python -m meterminder tap approve          # owner taps Approve
python -m meterminder run                  # now it buys

python -m meterminder ingest path/to/trap_pack   # read hostile documents as untrusted input
```

Mock mode replays the VTpass sandbox test scenarios offline. Try a purchase whose reply times out after the money moved, and watch requery recover it without buying twice:

```bash
python -m meterminder --scenario timeout buy 2500
```

## Tests

```bash
pip install pytest
python -m pytest
```

## License

MIT
