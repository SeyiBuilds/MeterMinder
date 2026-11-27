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
