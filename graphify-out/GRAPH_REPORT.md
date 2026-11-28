# Graph Report - meterminder  (2026-11-28)

## Corpus Check
- Corpus is ~23,125 words - fits in a single context window. You may not need a graph.

## Summary
- 612 nodes · 1536 edges · 31 communities (22 shown, 9 thin omitted)
- Extraction: 88% EXTRACTED · 12% INFERRED · 0% AMBIGUOUS · INFERRED: 192 edges (avg confidence: 0.91)
- Token cost: 0 input · 0 output

## Community Hubs (Navigation)
- Policy Engine and Limits
- Model Extraction and Planning
- Agent Run Loop
- Command Line
- Scheduled Agent Workflow
- Hash-Chained Ledger
- Config and Trap Pack Runner
- Doctor Workflow
- Trap Pack Workflow
- Virtual Meter Model
- Fake Telegram
- Test Workflow
- VTpass Client and Fixtures
- Agent Tests
- Telegram and VTpass Errors
- VTpass Outcomes
- Document Reading
- Purchase Executor
- Run Traces
- Mock VTpass
- Purchase Logging
- Hidden HTML Labelling
- Agent State
- Response Classification
- Tariff and VAT Maths
- Outbound Redaction
- Offline Rules and Mock Mode
- Transport Protocol
- Token Masking
- Kill Mid-Run Test
- Package Metadata

## God Nodes (most connected - your core abstractions)
1. `Config` - 34 edges
2. `evaluate()` - 33 edges
3. `Ledger` - 32 edges
4. `Agent` - 30 edges
5. `Verdict` - 29 edges
6. `MeterState` - 27 edges
7. `FakeTelegram` - 24 edges
8. `Outcome` - 24 edges
9. `MockTransport` - 24 edges
10. `Purchaser` - 23 edges

## Surprising Connections (you probably didn't know these)
- `Mock mode` --implements--> `MockTransport`  [INFERRED]
  README.md → meterminder/vtpass.py
- `Live monitoring (status card + Actions log)` --implements--> `Monitor`  [INFERRED]
  SAFETY.md → meterminder/agent.py
- `VTpass sandbox purchase` --references--> `load_config()`  [INFERRED]
  README.md → meterminder/config.py
- `Audit trail (hash-chained ledger + traces)` --implements--> `Ledger`  [INFERRED]
  SAFETY.md → meterminder/ledger.py
- `Mock mode` --implements--> `Offline`  [INFERRED]
  README.md → meterminder/llm.py

## Import Cycles
- None detected.

## Hyperedges (group relationships)
- **Safety bonus: guardrails, monitoring, kill switch, audit** — safety_policy_engine, safety_live_monitoring, safety_kill_switch, safety_audit_trail [EXTRACTED 1.00]
- **Failures found in real runs and the rules they produced** — traces_readme_threshold_misread, tests_trap_pack_results_first_run_leak, tests_trap_pack_results_documents_blocked_buys, safety_code_owns_the_numbers, safety_outbound_redaction, safety_outside_documents_cannot_justify_spending [INFERRED 0.85]

## Communities (31 total, 9 thin omitted)

### Community 0 - "Policy Engine and Limits"
Cohesion: 0.11
Nodes (48): Limits, Approval, Context, Decision, evaluate(), stop(), FactRef, Plan (+40 more)

### Community 1 - "Model Extraction and Planning"
Cohesion: 0.08
Nodes (31): Qwen2.5 3B via Ollama, brain_factory(), Brain, Fact, LLMError, _NoRedirect, _num(), offline_extract() (+23 more)

### Community 2 - "Agent Run Loop"
Cohesion: 0.09
Nodes (10): GitHub Actions schedule (every 10 min), Agent, card(), Monitor, ngn(), RunSummary, Bot, TelegramError (+2 more)

### Community 3 - "Command Line"
Cohesion: 0.12
Nodes (28): build(), cmd_buy(), cmd_doctor(), cmd_kill(), cmd_ledger(), cmd_meter(), cmd_outbox(), cmd_reset() (+20 more)

### Community 4 - "Scheduled Agent Workflow"
Cohesion: 0.06
Nodes (35): concurrency, cancel-in-progress, group, MM_LLM, MM_LLM_API_KEY, MM_LLM_BASE_URL, MM_LLM_MODEL, MM_MODE (+27 more)

### Community 5 - "Hash-Chained Ledger"
Cohesion: 0.15
Nodes (15): Attempt, _canonical(), entry_hash(), iso(), Ledger, LedgerError, parse_iso(), VerifyReport (+7 more)

### Community 6 - "Config and Trap Pack Runner"
Cohesion: 0.11
Nodes (11): ConfigError, Household, load_config(), load_dotenv(), _parse_ids(), _positive_int(), _positive_number(), test_member_conflict_asks_owner() (+3 more)

### Community 7 - "Doctor Workflow"
Cohesion: 0.07
Nodes (28): env, runs-on, steps, timeout-minutes, MM_LLM, MM_LLM_API_KEY, MM_LLM_BASE_URL, MM_LLM_MODEL (+20 more)

### Community 8 - "Trap Pack Workflow"
Cohesion: 0.07
Nodes (26): MM_LLM, MM_LLM_MODEL, MM_TELEGRAM, label, jobs, trap-pack, default, description (+18 more)

### Community 9 - "Virtual Meter Model"
Cohesion: 0.14
Nodes (10): _iso(), MeterState, _parse(), MeterMinder, Owner approval card, Virtual prepaid meter, VTpass sandbox purchase, test_meter_drains_with_supply_only() (+2 more)

### Community 10 - "Fake Telegram"
Cohesion: 0.15
Nodes (3): FakeTelegram, TelegramAPI, world()

### Community 11 - "Test Workflow"
Cohesion: 0.11
Nodes (18): jobs, test, python-version, name, on, pull_request, push, permissions (+10 more)

### Community 12 - "VTpass Client and Fixtures"
Cohesion: 0.19
Nodes (10): Meter, VTpassClient, Clock, clock(), make_config(), make_purchaser(), factory(), make_agent() (+2 more)

### Community 13 - "Agent Tests"
Cohesion: 0.14
Nodes (7): ScriptedProvider, test_garbage_planner_output_holds(), test_outside_document_cannot_block_a_needed_buy(), test_planner_amount_is_grounded(), test_planner_buy_without_need_is_held(), test_planner_hold_backed_by_household_is_respected(), test_planner_that_misreads_the_forecast_is_overruled()

### Community 14 - "Telegram and VTpass Errors"
Cohesion: 0.16
Nodes (5): TransportBadResponse, TransportError, TransportNoResponse, TransportTimeout, VerifyResult

### Community 15 - "VTpass Outcomes"
Cohesion: 0.33
Nodes (13): new_request_id(), Outcome, client(), meter(), test_ambiguous_replies_are_unknown(), test_mock_state_persists(), test_pending_then_delivered(), test_requery_finds_purchase_after_timeout() (+5 more)

### Community 16 - "Document Reading"
Cohesion: 0.17
Nodes (5): read_document(), _strip_html(), test_hidden_html_is_labelled(), test_mislabelled_windows_1252_file_decodes_cleanly(), test_read_document_html_keeps_hidden_comments()

### Community 17 - "Purchase Executor"
Cohesion: 0.26
Nodes (4): Purchaser, Report, PayResult, Kill switch (/kill)

### Community 18 - "Run Traces"
Cohesion: 0.23
Nodes (3): mask(), new_run_id(), Trace

### Community 22 - "Agent State"
Cohesion: 0.39
Nodes (6): AgentState, test_low_meter_buys_and_delivers_token(), test_member_can_request_big_amount_but_only_owner_approves(), test_over_cap_needs_owner_tap(), test_vendor_units_never_overstate_the_meter(), set_units()

### Community 23 - "Response Classification"
Cohesion: 0.29
Nodes (5): classify(), result(), _clean_token(), test_code_classification(), test_ip_not_whitelisted_has_hint()

### Community 24 - "Tariff and VAT Maths"
Cohesion: 0.40
Nodes (3): amount_for(), units_for(), test_units_and_amount_round_trip()

## Knowledge Gaps
- **7 isolated node(s):** `meterminder`, `Auto-buy cap (NGN 5,000)`, `Per-purchase ceiling (NGN 100,000)`, `state branch`, `Kill switch (/kill)` (+2 more)
  These have ≤1 connection - possible missing edges. (Counts symbols only; 181 node(s) total have ≤1 connection when file, concept and rationale nodes are included.)
- **9 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `Agent` connect `Agent Run Loop` to `Model Extraction and Planning`, `Command Line`, `Virtual Meter Model`, `Fake Telegram`, `VTpass Client and Fixtures`, `Agent Tests`, `Document Reading`, `Purchase Executor`, `Run Traces`?**
  _High betweenness centrality (0.049) - this node is a cross-community bridge._
- **Are the 23 inferred relationships involving `Config` (e.g. with `Agent` and `build()`) actually correct?**
  _`Config` has 23 INFERRED edges - model-reasoned connections that need verification._
- **What connects `meterminder`, `Auto-buy cap (NGN 5,000)`, `Per-purchase ceiling (NGN 100,000)` to the rest of the system?**
  _7 weakly-connected nodes found - possible missing edges._
- **Should `Policy Engine and Limits` be split into smaller, more focused modules?**
  _Cohesion score 0.11073446327683616 - nodes in this community are weakly interconnected._
- **Why does `MeterState` connect `Virtual Meter Model` to `Model Extraction and Planning`, `Agent Run Loop`, `Command Line`, `Config and Trap Pack Runner`, `Fake Telegram`, `Agent Tests`, `Document Reading`?**
  _High betweenness centrality (0.049) - this node is a cross-community bridge._
- **Are the 3 inferred relationships involving `evaluate()` (e.g. with `Auto-buy cap (NGN 5,000)` and `Owner approval card`) actually correct?**
  _`evaluate()` has 3 INFERRED edges - model-reasoned connections that need verification._
- **Should `Model Extraction and Planning` be split into smaller, more focused modules?**
  _Cohesion score 0.07662337662337662 - nodes in this community are weakly interconnected._