# Incomplete features & known gaps — workflow integrity

Scope: the paths exercised by the systems-audit attempt of 2026-12-21
(`trace_ac4c635ce213`, `workflow_run_03013b52a45a`, `team_run_0862dc6ebcf3`):
agent manifests and capability grants, the workflow runners (v1 + v2 DAG),
team runs, ticket handoff/close, retry and rate-limit handling, event/audit
persistence, and channel (Telegram) error replies.

**Legend.** *Verified* = reproduced against a throwaway home or by a failing
test on `main` before the fix. *Hypothesis* = found by reading code; plausible,
not reproduced. Priority: P0 (false success / data loss), P1 (stuck or
misleading state), P2 (degraded diagnostics), P3 (cleanup).

Reproduce the headline failures on any checkout with
`python scripts/repro_workflow_integrity.py` (temp home, local fake 429 server,
no real model calls). Before/after output is quoted in the PR.

## A. Fixed in this PR

| # | Where | Behaviour on `main` | Status | Pri | Tests |
|---|-------|--------------------|--------|-----|-------|
| 1 | `examples/recipes/{development,seven-development}-team.md` — dev/test agents | `ship_a_change` runs `llm` nodes (`draft_with_model`) as dev and test; neither was granted it, so the first node always failed. This is what generated the live `engineering-team-dev.yaml`. | Verified (live run + repro A) | P0 | `test_every_bundled_team_recipe_grants_what_its_workflows_need`, `test_regression_trace_ac4c635ce213` |
| 2 | `workflow_engine.run_workflow_v2` | No preflight: a run started, then failed mid-graph on a grant the agent never had. | Verified | P1 | `test_missing_draft_with_model_blocks_before_any_node_or_model_call` |
| 3 | `workflow_engine.advance_run` sweep loop | Broke on the first sweep with no ready node even if skips were still propagating, so a run with a failed node finalized as `running` with downstream nodes `pending`; later heartbeats finished it (live: 45 s). | Verified (live run.json + repro A) | P1 | `test_a_failed_node_finalizes_the_run_in_the_same_pass` |
| 4 | `team.run_team` | No status on the record; always logged `team.run.completed` (status ok); `jigga team run` exited 0. | Verified (live events) | P0 | `test_team_run_status_is_the_worst_workflow_status`, `test_team_run_cli_exit_codes`, regression |
| 5 | `handlers._orchestration_handler` (`team.run`) | Read only `team_id`; the chief's brief was dropped, the coordination ticket was a bare title, and the workflow ran with no ticket. | Verified (live task `task_c2377f645441`) | P1 | `test_team_run_carries_the_brief_and_ticket_into_the_workflow`, `test_code_change_workflow_without_a_ticket_is_refused` |
| 6 | `workflow_engine._edges` | PyYAML reads unquoted `on:` as boolean `True`; `{on: error}` became a *success* edge — the error handler ran on success and the failure was unhandled. | Verified | P0 | `test_yaml_on_key_is_read_even_when_pyyaml_makes_it_true`, `test_error_edge_from_yaml_handles_a_runtime_failure` |
| 7 | `model_router._call_openai_compatible` | HTTP 429 → `ModelProviderError` (`provider`): breaker never tripped, `Retry-After` discarded. Connection errors were untyped (`unknown`). | Verified (repro B) | P1 | `test_openai_compatible_429_is_typed_with_retry_after`, `test_network_failure_is_typed_transient` |
| 8 | `model_router.call_model` breaker skip | An open circuit breaker produced an error with no category at all. | Verified (repro B after fix 9) | P2 | `test_open_circuit_breaker_is_still_reported_as_a_rate_limit` |
| 9 | `handlers._draft_with_model_handler` | Raised `RuntimeError`, so every model failure on a workflow node was `error_category: unknown`. | Verified (repro B) | P2 | `test_error_from_result_keeps_category_and_retry_after` |
| 10 | `workflow_engine._execute_node` | No retry: a transient 429 failed the node and the run immediately. | Verified | P1 | `test_429_schedules_a_durable_retry_honoring_retry_after`, `test_retries_exhaust_into_blocked_with_a_checkpoint`, `test_resume_after_exhaustion_runs_from_the_checkpoint` |
| 11 | `agent._run_agent` | A rate-limited chat task went straight to `failed`; no retry state, no structured record. | Verified | P1 | `test_rate_limited_task_is_retried_later_not_failed`, `test_retries_are_bounded_and_end_failed` |
| 12 | `agent._run_agent` | `agent.run.completed` was status ok regardless of task outcomes. | Verified | P2 | `test_rate_limited_task_is_retried_later_not_failed`, `test_successful_run_is_ok` |
| 13 | `channel_listener._FAILURE_REPLY` | Hard-coded "often a temporary rate limit" — sent for a permanent HTTP 400 `model_not_found` (42 such failures in the live logs). No correlation id. | Verified | P1 | `test_permanent_failure_is_not_retried_and_not_called_a_rate_limit`, `test_rate_limited_channel_task_says_when_it_will_retry` |
| 14 | `handlers._tickets_handler` handoff + `lanes.derive_lane` | When the loop guard redirected to the lead, the `test → lead` rule put a ticket QA had **failed** into `ready-for-pr`, one `tickets.close` from `completed`. | Verified (test) | P0 | `test_qa_loop_escalates_to_the_lead_without_entering_the_qa_passed_lane` |
| 15 | same | A ticket the loop guard blocked could be unblocked by either looping agent handing it on again. | Verified (test) | P1 | `test_the_loop_blocks_if_the_pair_loops_again_after_the_ruling` |
| 16 | same | The same handoff delivered twice counted twice; no idempotency key; fixed ceiling (6, per pair only — a 3-agent cycle was never caught). | Verified | P2 | `test_a_duplicate_handoff_is_counted_once`, `test_total_handoff_ceiling_catches_a_three_agent_cycle`, `test_handoff_limits_resolve_team_then_config_then_default` |
| 17 | `tickets.close`, `tasks.set_task_state` / `update_task` | Completion needed no evidence; closing twice raised. | Verified | P0 | `test_close_without_evidence_is_incomplete_never_complete`, `test_close_with_valid_evidence_completes`, `test_close_is_idempotent`, `test_task_store_refuses_to_complete_a_code_change_without_evidence`, `test_agent_completing_a_code_change_without_evidence_blocks_it` |
| 18 | `examples/recipes/*` `ship_a_change.record` | Writeback to `notes/status.md` (outside `workspaces/`) with an ignored `content:` key: the last node failed on every run, *after* the human approved. The workflow could never complete. | Verified (on `main`, grants added) | P1 | `test_shipped_ship_a_change_completes_after_approval` |
| 19 | `examples/recipes/*` `qa_verdict` prompt | `"… ${change_summary}"` inside a longer string is never interpolated (the resolver only substitutes whole-value refs); QA judged the literal text. | Verified | P1 | `test_cli_workflow_run_exits_nonzero_when_blocked_and_accepts_a_ticket` |
| 20 | `workflow._run_workflow` (v1) | A step that raised left `workflow.run.started` with no run record and no terminal event. | Verified (test) | P1 | `test_a_v1_step_that_raises_leaves_a_failed_record` |
| 21 | run/node/task state writes | Plain string assignment; nothing forbade `failed → completed`. Now `runtime/state_machine.py`. | Verified (by construction) | P1 | `test_failed_never_becomes_done_or_completed`, `test_a_failed_run_cannot_later_report_success`, `test_a_late_success_does_not_overwrite_a_failed_node` |

## B. Still open

| # | Where | Current behaviour | Status | Risk | Missing work | Pri | Coverage |
|---|-------|-------------------|--------|------|--------------|-----|----------|
| B1 | Live `~/.jigga/agents/engineering-team-{dev,test}.yaml` | Recipes are fixed for *new* scaffolds; existing installs still lack `draft_with_model`. Now refused at preflight with a remediation, and `jigga validate` warns. | Verified | Workflow stays BLOCKED until edited | Operator adds `draft_with_model` to both `tools:` lists (no recipe re-sync exists for live agents) | P0 (ops) | preflight tests |
| B2 | Live `~/.jigga/workflows/ship_a_change.yaml` | Still has the broken `record` writeback and embedded `${…}` prompts (A18/A19), and no `inputs.ticket`. | Verified | Run fails after approval; QA prompt is literal | Re-render from the fixed recipe or hand-edit | P1 (ops) | — |
| B3 | `human_approval` node prompt | `"QA said: ${qa}. Open the PR?"` is sent to the owner literally — approval prompts are not resolved. | Verified (by reading `_park_for_approval`) | Human approves without seeing the verdict | Resolve whole-value refs or append named outputs to the ask | P2 | none |
| B4 | `dispatcher.resolve_value` | Only whole-value `${name}` refs are substituted; embedded refs stay literal with no warning. | Verified | Silent template text in prompts/files | Either interpolate embedded refs (fail-closed) or flag them in `validate_graph` | P2 | none |
| B5 | Evidence checks (`runtime/completion.py`) | Shape-validated only: SHA format, URL format, non-empty test/QA text. It does not confirm the commit is on the remote or the PR exists/is open. | Hypothesis (risk) | A fabricated-but-well-formed claim passes | Optional `gh`/`git ls-remote` verification behind a capability | P2 | validator unit tests |
| B6 | Pinned per-agent models (`doctor`/`validate`) | Live logs: 42 `model.call.failed` HTTP 400 `model_not_found` for a pinned `gpt-5.5` on a ChatGPT account. Not detected at authoring time. | Verified (logs) | Every call by that agent fails | Probe/flag models the provider rejects | P2 | none |
| B7 | `handlers._calendar_handler`, `dry_run.generic`, `dry_run.summarization` | Return canned data tagged `source: capability.dry_run`; a workflow using them "completes". | Verified (code) | False success if wired into a real workflow | Mark outputs as dry-run in the run status, or refuse in non-demo homes | P2 | existing example tests |
| B8 | Agent tool-call failures | Fed back to the model as `{"error": …}` (by design) — not classified/retried by the new failure machinery. | Verified (code) | Transient tool failures depend on the model retrying | Classify tool errors; surface retryable ones | P3 | none |
| B9 | `state_machine.TASK_TRANSITIONS` | Deliberately permissive among live task states; strict only on `failed → completed` and leaving `completed`/`archived`. | Design choice | Odd but legal moves still possible | Tighten once all writers are audited | P3 | lifecycle unit tests |
| B10 | Metrics | Observability is the structured event log (`workflow.preflight.rejected`, `workflow.node.retry_scheduled` / `retry_exhausted`, `workflow.run.blocked`, `ticket.evidence.rejected`, `ticket.qa_loop.escalated` / `blocked`, `channel.failure_notify_error`, …). No counters/exporter. | Verified | Alarms must grep events | Derive counters in `audit_query` / telemetry | P3 | event assertions in tests |
| B11 | `agent.run.completed` event name | The event keeps its name for compatibility; its `status` is now `error` when tasks failed and `run_status` is `ok`/`partial`/`failed`. Consumers keyed on the name alone still read it as completion. | Verified | Dashboards counting the type overstate success | Audit consumers (`inference.py` mines `agent.task_completed`, not this) | P3 | `test_successful_run_is_ok` |
| B12 | Teams without a `lead` | The loop guard cannot escalate (no third party) and blocks at the limit. | Verified (existing behaviour) | Earlier blocking than teams with a lead | Optional `escalation_owner` per team | P3 | `test_handoff_ping_pong.py` |
| B13 | Retry vs. circuit breaker | An attempt that comes due while the provider's breaker is open is spent on an immediate refusal; the *next* attempt is floored at the cooldown end (the refusal carries `retry_after`). | Verified (repro B) | Under sustained 429s one attempt is consumed early | Floor `next_retry_at` at `cooldown_until` before re-executing | P3 | `test_open_circuit_breaker_is_still_reported_as_a_rate_limit` |
