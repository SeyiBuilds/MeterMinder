# Real run traces

Unedited traces from GitHub Actions runs against the real VTpass sandbox, real Telegram and the local model, copied from the `state` branch. Every run since setup is on that branch under `state/traces/`. View one with `python -m meterminder trace view <file>` or read the JSON lines directly.

Each line is one event: what the agent saw, decided, called and got back, with the actor (`agent`, `llm`, `code`, `vtpass`, `telegram`, `human`). Tokens are masked to their last 4 digits.

| Trace | What happened |
| --- | --- |
| `20261128-141434-2277.jsonl` | First sandbox run. The owner's message arrived, but GitHub Models (since retired) returned a non-JSON reply, so both model calls fell back to offline rules and the run held. Led to the switch to a local model. |
| `20261128-145739-cee9.jsonl` | The owner said "The meter shows 5 units left". The model read the reading correctly and the meter accepted it (0.69 days left), but the planner held, claiming 0.69 was above the 2-day threshold. Nothing was bought. Led to code owning the threshold. |
| `20261128-145949-3a51.jsonl` | First pass of the next run: the units were low, so it exited to load the model. |
| `20261128-150105-a336.jsonl` | The unattended purchase. Forecast 0.69 days, planner chose buy, policy allowed NGN 3,500, VTpass sandbox verified and paid, the units check credited 47.2 kWh instead of the sandbox's placeholder 79.9 kWh, and the token was sent to the owner. |

Trap Pack run traces are in `tests/trap-pack/`.
