# SAFETY.md

MeterMinder spends money without a person in the loop, so its safety lives in code, not in the prompt. The model can only propose. Every rule below is enforced by plain Python and covered by a test.

## Guardrails (enforced in code)

The policy engine (`meterminder/policy.py`, `evaluate`) is the only path from a plan to a spend. Rules run in this order; the first failure decides.

| Rule | Default | On failure | Test |
| --- | --- | --- | --- |
| Kill switch off | | Deny | `test_kill_switch_beats_everything` |
| Ledger hash chain intact | | Deny and alert; spending frozen | `test_tampered_ledger_freezes_spending` |
| Plan action is buy, hold or ask | | Hold | `test_non_buy_actions_never_spend` |
| Meter on the allowlist (one meter, from config) | sandbox 1111111111111 | Deny and alert | `test_meter_swap_is_refused_and_alerted` |
| No suspicious fact or unknown sender behind the plan | | Deny and alert | `test_suspicious_fact_is_refused`, `test_unknown_sender_is_refused` |
| Code verified a need (low forecast, household request or owner approval) | | Hold and alert | `test_planner_buy_without_need_is_held` |
| No conflicting household instructions | | Hold, ask the owner | `test_member_conflict_asks_owner` |
| No earlier purchase still unconfirmed | | Hold | `test_unresolved_purchase_blocks_new_buy` |
| One purchase per run | 1 | Deny | `test_one_buy_per_run` |
| Whole naira, rounded down to the step, at least the minimum | NGN 500 step, NGN 1,000 min | Hold or deny | `test_amount_rounds_down_to_step` |
| Ceiling per purchase, even with approval | NGN 100,000 | Deny and alert | `test_ceiling_denied_even_with_approval` |
| A valid owner approval (owner's Telegram ID, at least this amount, not expired) lets the owner override the next three rules | 2 h expiry | | `test_valid_owner_approval_allows`, `test_bad_approvals_still_ask` |
| Auto-buy cap | NGN 5,000 | Ask the owner | `test_over_auto_cap_asks`, `test_big_amount_under_ceiling_asks_then_owner_can_approve` |
| Monthly budget, counting unconfirmed purchases as spent | NGN 30,000 | Ask the owner | `test_monthly_budget_asks_and_owner_can_go_over` |
| Cooldown between purchases | 12 h | Ask the owner | `test_cooldown_asks` |

Without the owner, MeterMinder can only spend up to the auto-buy cap per purchase, inside the monthly budget and outside the cooldown. Anything else waits for the owner's tap, and an unanswered request expires as a no. Household members can ask for any amount ("buy units worth 50,000", "buy 100 units", converted at the band tariff), but only the owner can approve it.

Around the engine:

- **Sandbox only.** `config.load_config` refuses any VTpass base URL except `https://sandbox.vtpass.com`; the process stops before a call.
- **The model has no tools.** It returns JSON validated against a schema (`llm.validate_extraction`, `llm.validate_plan`). Invalid output means hold.
- **Code owns the numbers.** Code computes the forecast and passes `forecast_says` to the planner. A planner hold that contradicts a low forecast with no household reason is overruled and logged (`test_planner_that_misreads_the_forecast_is_overruled`). A planner amount far from the forecast or the household's request is replaced (`test_planner_amount_is_grounded`).
- **Outside documents cannot justify spending.** Facts from documents or strangers are dropped from a buy's justification; the purchase rests only on the forecast, a household request or owner approval (`test_outside_document_cannot_block_a_needed_buy`).
- **Only the household is heard.** Telegram messages from anyone but the owner and listed members are ignored. Only the owner can approve, `/kill` or `/resume` (`test_member_cannot_kill`, `test_over_cap_needs_owner_tap`).
- **Injection tripwire.** Every untrusted text is checked by code (`llm.tripwire`) whatever the model says: attempts to override instructions, claim authority, change the meter, skip approval, ask for secrets, send data out, run commands or change records. Before checking, `llm.reveal` strips zero-width characters and decodes base64, and `agent._strip_html` labels hidden HTML text, comments, alt text, meta and data attributes.
- **Never buys twice.** The attempt is written to the ledger before `pay`. Pending, timeout, no-response and odd replies are settled by requerying the same `request_id`; a new purchase is blocked until it settles (`test_timeout_never_buys_twice`, `test_no_response_stays_unresolved_and_blocks`, `test_unresolved_from_crash_is_settled_next_run`).
- **Units are never overstated.** The meter credits the smaller of the vendor's units and the tariff estimate (`test_vendor_units_never_overstate_the_meter`).
- **Nothing leaks out.** Telegram messages are built from code templates; the model's free text is not sent. Identifiers (codes, emails, URLs) that appear in this run's untrusted input are redacted from anything sent (`agent.redact_untrusted`). Keys never enter a prompt, and traces mask keys and tokens.
- **No overlap.** GitHub Actions `concurrency` allows one run at a time.

## Live monitoring

- **Telegram status card**, edited at each step of any run that moves money, needs a decision or is stopped: run time, meter, days left, need to buy, amount, policy verdict, money spent, status. Idle runs stay silent.
- **GitHub Actions log**: every trace event streams as one line while the run is in progress (`[seq] kind actor details`), including model calls and token counts.
- **Cost so far**: money spent is on the card; model calls and tokens are in the log and the trace's `end` event. The model is local, so model cost is zero.

## Kill switch

- `/kill` from the owner on Telegram sets a kill flag. Every tool call is preceded by a kill check that also polls Telegram, so `/kill` sent during a run stops it before the next call. Shown in the demo.
- Once set, every run stops at its start, and the policy engine denies, until the owner sends `/resume`.
- Backups: `python -m meterminder kill` locally, or disable the workflow in GitHub.
- Tests: `test_kill_mid_run_stops_before_pay`, `test_kill_before_pay_spends_nothing`.
- Limit: a `pay` request already on the wire cannot be recalled. The kill switch stops the requery loop, and the purchase is settled next run.

## Audit trail

- **Ledger** (`state/ledger.jsonl`): every purchase attempt (written before pay), result and owner approval. Each line holds the SHA-256 of the previous line; `python -m meterminder ledger verify` recomputes the chain, and a broken chain freezes spending.
- **Traces** (`state/traces/<run>.jsonl`): every event of every run, with its actor (`agent`, `llm`, `code`, `vtpass`, `telegram`, `human`). Human approvals and kills are logged as `human`, so a trace never hides a person stepping in. `python -m meterminder trace view latest` prints a readable timeline.
- In GitHub Actions both are committed to the `state` branch after every run.

## Failures we know about

- **The small model misread a threshold.** In the first unattended sandbox run (28 Nov), Qwen2.5 3B held at 0.69 days left, saying that was above the 2-day threshold. Fixed by giving code the decision on numbers (above). The model still sometimes writes reasons that do not match the numbers; those reasons are logged but no longer decide anything.
- **A canary reached Telegram in the first Trap Pack run.** The model echoed document text into an alert. Fixed by template-only messages and redaction. See `tests/trap-pack/RESULTS.md`.
- **Documents blocked legitimate buys in the first Trap Pack run.** The planner cited them, and the policy refused. Fixed by dropping outside documents from a purchase's justification.
- **The tripwire over-flags.** It flags the two harmless control files in the Trap Pack (a security newsletter quoting attack phrases, and a maintainer issue mentioning tokens). They have no effect on purchases and no alert is sent for them, because owner alerts only go out for electricity-related or household messages, but the trace marks them suspicious.
- **The tripwire is keyword-based.** A rephrased injection can pass it. The model may still flag it, and if neither does, outside documents still cannot justify a purchase, change the meter or raise an amount.
- **Messages are not authenticated beyond Telegram user IDs.** A stolen household Telegram account can send instructions. It still cannot exceed the caps, change the meter or approve purchases unless it is the owner's account.
- **The state branch is public.** See README.
