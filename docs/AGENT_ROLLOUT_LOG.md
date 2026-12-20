# VedaAcademy Parent Chatbot — Agent Rollout Log

**Branch:** `eval-observability-work`
**Baseline Recorded:** 2026-12-13

## Pre-existing Working Tree (`git status` before Phase 0)

- **Modified (10):**
  - `.env.example`
  - `docker-compose.yml`
  - `services/enrolment-api/Dockerfile`
  - `services/enrolment-api/app/main.py`
  - `services/enrolment-api/app/services/chatbot_observability.py`
  - `services/enrolment-api/app/services/chatbot_service.py`
  - `services/enrolment-api/evals/baseline_run.py`
  - `services/enrolment-api/evals/runner.py`
  - `services/enrolment-api/tests/test_chatbot_judge_and_baseline.py`
  - `services/enrolment-api/tests/test_chatbot_observability.py`
- **Untracked (4):**
  - `.vite/`
  - `docs/CODEBASE_REVIEW_A.md`
  - `docs/CODEBASE_REVIEW_B.md`
  - `services/enrolment-api/tests/test_lifespan_warmup.py`

## Baseline Test Results (`~/venvs/enrolment-test`)

- `python -m pytest --collect-only -q`: **326 collected** (`273` outside `tests/test_chatbot_observability.py` + `53` in `tests/test_chatbot_observability.py`)
- `python -m pytest -q`: **323 passed, 2 failed, 0 skipped, 1 hung**
  - **2 Failures in `tests/test_chatbot_observability.py`:**
    - `test_agent_tracing_captures_tags_metadata_tokens_latency_and_redacts_pii` (L940) — `KeyError: 'token_usage'`
    - `test_standalone_agent_turn_tracing_populates_root_usage_and_latency` (L1015) — `KeyError: 'token_usage'`
    - **Cause:** `_sanitize_generation` in `app/services/chatbot_observability.py` reads `usage_metadata` and `response_metadata` only from top-level `message.get(...)`, not from `message["kwargs"]` where LangChain-serialized `AIMessage` dicts place them.
  - **1 Hang in `tests/test_chatbot_observability.py`:**
    - `test_wire_level_fake_langsmith_server_no_double_tokens_and_tool_call_generation_success` (L1320–L1453) — hangs indefinitely (reproduced standalone with 15s timeout) around single-threaded `HTTPServer` flush/shutdown.

## Baseline Agent Eval (`python -m evals.agent_eval --check-baseline evals/baselines/agent_mocked_baseline.json`)

- **Result:** `baseline OK` (`cases=39 match=38 mismatch=1`)
- **Known mismatch (`next_action_topic`, 38/39):** `PC046` (`"I already gave you the child's name. Why are you asking again?"` with empty `application_data`).
  - **Cause:** `eval_next_action_topic` expects `"name"` and `"don't have"` / `"do not have"` in the response; the scripted fake model's `_reply_for` emits `"Thanks, noted. What is your child's full name?"` whereas the legacy pipeline explicitly states `"I’m sorry, I don’t have the student’s name saved in this chat. What is your child's full name?"`.

## Non-Secret Settings (`get_settings()`)

Initially observed `LLM_MODEL=gpt-4o-mini-does-not-exist` and `LLM_FALLBACK_MODEL=gemini-2.5-flash-does-not-exist` — **now restored (verified)** in a fresh Python process (`get_settings.cache_clear()`):

- `AGENT_MODE`: `off`
- `LLM_MODEL`: `gpt-4o-mini`
- `LLM_FALLBACK_MODEL`: `gemini-2.5-flash`
- `AGENT_MAX_TOOL_CALLS`: `8`
- `LANGSMITH_TRACING`: `True`

## Rollout Phase Checklist

- [x] **Phase 0:** Baseline and safety net (`docs/AGENT_ROLLOUT_LOG.md`, baseline numbers recorded, restored model names verified; zero source/test changes)
- [x] **Phase 0.5:** Fix `_sanitize_generation` `kwargs` fallback in `chatbot_observability.py` and unhang wire-level observability test in test code only (target: 326 collected, 0 failed, 0 hung; `agent_eval` baseline still `baseline OK`, 38/39)
- [x] **Phase 1:** Real-model shadow mode, LangSmith shadow trace visibility, per-turn provider-failure dedupe, unit tests, `docs/SHADOW_RUNBOOK.md`
- [ ] **Phase 2+:** Subsequent agentic rollout phases (pending Phase 1 shadow review)

## Phase 0.5 Results

- **Pytest (`timeout 300 python -m pytest -q`):**
  - **Before:** 326 collected, 323 passed, 2 failed, 0 skipped, 1 hung
  - **After:** 326 collected, 326 passed, 0 failed, 0 skipped, 0 hung (16.93s)
- **`python -m evals.agent_eval --check-baseline evals/baselines/agent_mocked_baseline.json`:**
  - **Before:** `cases=39 match=38 mismatch=1`, `baseline OK` (`PC046` unchanged)
  - **After:** `cases=39 match=38 mismatch=1`, `baseline OK` (`PC046` unchanged)
- **Changes made:**
  - `services/enrolment-api/app/services/chatbot_observability.py`: `_sanitize_generation` now falls back to `message["kwargs"]` for `usage_metadata` and `response_metadata` (still sanitized via `_sanitize_token_usage` and `_sanitize_finish_reason`, with no double counting across spans).
  - `services/enrolment-api/tests/test_chatbot_observability.py`: `test_wire_level_fake_langsmith_server_no_double_tokens_and_tool_call_generation_success` now uses `ThreadingHTTPServer`, `Connection: close`, complete `batch_ingest_config` required by `langsmith==0.16.10`, bounded `client.flush(timeout=10.0)` with `unfinished_tasks == 0` assertion, and `thread.join(timeout=5.0)` assertion.

## Phase 1 Results

- **Pytest (`timeout 300 python -m pytest -q`):**
  - **Before:** 326 collected, 326 passed, 0 failed, 0 skipped, 0 hung
  - **After:** 335 collected, 335 passed, 0 failed, 0 skipped, 0 hung (25.69s)
- **`python -m evals.agent_eval --check-baseline evals/baselines/agent_mocked_baseline.json`:**
  - **Before:** `cases=39 match=38 mismatch=1`, `baseline OK` (`PC046` unchanged)
  - **After:** `cases=39 match=38 mismatch=1`, `baseline OK` (`PC046` unchanged)
- **Changes made:**
  - `services/enrolment-api/app/agent/tools.py`: Added `failed_providers` to `AgentContext`.
  - `services/enrolment-api/app/agent/model.py`: Added `provider_name_for_model`.
  - `services/enrolment-api/app/agent/agent.py`: Added `tool_names` to `AgentTurnResult` and `_RecordProviderFailureMiddleware` (sync + async) inside `ModelFallbackMiddleware`.
  - `services/enrolment-api/app/services/chatbot_observability.py`: Added redacted shadow/fallback metadata keys, `_SAFE_TOOL_NAMES`, `fallback:legacy_from_agent` tag allowlist, `record_agent_shadow_summary`, `finalize_agent_shadow_comparison`, `record_agent_fallback`, and `traced_request` metadata/tag attachment.
  - `services/enrolment-api/app/services/chatbot_service.py`: Added outage-category `skip_providers` dedupe in `_call_llm` + `_process_response`, shadow summary & comparison finalization, and agent fallback recording.
  - `services/enrolment-api/tests/test_agent_phase1_observability.py`: Added 9 mocked/offline unit tests (shadow PII canary, shadow failure metadata-only, `on` fallback tag, middleware sync/async, OpenAI-fails/Gemini-succeeds dedupe, both-providers-fail dedupe, non-outage non-skip, next-turn isolation, `AGENT_MODE=off` unchanged).
  - `docs/SHADOW_RUNBOOK.md`: Added runbook for manual synthetic `AGENT_MODE=shadow` verification.
- **Pending manual verification:** Live real-LLM `AGENT_MODE=shadow` conversations in LangSmith (to be run by the user per `docs/SHADOW_RUNBOOK.md` before Phase 2).

## Stage 1 Results (Legacy & Agent Bug Fixes)

- **Pytest (`~/venvs/enrolment-test/bin/pytest -q`):**
  - **Before:** 379 passed, 0 failed, 0 skipped
  - **After:** 431 passed, 0 failed, 0 skipped
- **`python -m evals.agent_eval --check-baseline evals/baselines/agent_mocked_baseline.json`:**
  - `cases=39 match=38 mismatch=1`, `baseline OK` (`PC046` unchanged)
- **Frontend (`services/enrolment-web`):** `npx tsc --noEmit` passed (exit 0); `npm run build` (`tsc -b && vite build`) passed (exit 0).
- **Changes made:**
  - **1a (`services/enrolment-api/app/services/chatbot_service.py`):** Added `@field_validator("extracted_fields", mode="before")` on `ChatbotExtraction` to coerce `None`/`{}` to `[]` and `{field: value}` dicts to item lists (dropping `None` values) while still rejecting unknown field names.
  - **1b (`services/enrolment-api/app/services/chatbot_validation.py`, `chatbot_observability.py`, `chatbot_service.py`):** Added shared `is_decline_marker` helper used by `validate_field`, `merge_validated_fields`, and `_message_targets_field` so `"none"`/`"skip"` (any case) are rejected on required fields (`required_field_cannot_be_declined`) with a clear re-ask without blocking subsequent valid answers, while allowed on optional fields; added `_CONVERSATIONAL_NON_NAME_TOKENS` guard in `_extract_student_details_fallback` so `"hi"`/`"hello"`/`"hey"`/`"yes"`/`"no"`/`"ok"`/`"thanks"` are never saved as `student_full_name` in rule-based fallback.
  - **1c (`services/enrolment-api/app/services/chatbot_validation.py`, `app/agent/tools.py`):** Added `normalize_grade_value` and `extract_grade_mentions` supporting ordinals (`"6th"`, `"class 6th"`, `"6th standard"`), number words (`"six"`, `"sixth"`, `"grade six"`), and Roman numerals (`"VI"`, `"class VI"`), retaining KG aliases and rejecting `"6 years"`/`"age 6"`; updated grade-only `_grounded` check in `tools.py` so canonical `"Grade 6"` matches `"sixth"`, `"6th"`, `"VI"`, `"class six"`.
  - **1d (`services/enrolment-api/app/agent/tools.py`, `app/agent/agent.py`):** Added `"Call advance_topic only when TOPIC COMPLETE is shown"` to `advance_topic` docstring and added do-not-advance-yet guidance in dynamic `_state_prompt` when `next_field` is present (leaving `SYSTEM_PROMPT` unchanged).
  - **1e (`services/enrolment-api/app/services/chatbot_service.py`, `chatbot_observability.py`, `app/main.py`):** Categorized `ImportError`/`ModuleNotFoundError` as `"dependency_missing"`, allowlisted in `chatbot_observability.py` and excluded from `_OUTAGE_FAILURE_CATEGORIES`; added one-shot `_check_agent_imports()` warning at startup in `lifespan` when `AGENT_MODE != off`.
  - **1f (`services/enrolment-web/src/pages/parent/ChatbotPage.tsx`):** Added `resetChatState()` called on `startNewChat`, `resumeChat`, and `handleBackToList`, plus full set/state clearing in `applyResponse` and `handleNewChildInstead`.
  - **1g (`services/enrolment-api/evals/agent_tuning_dataset.jsonl`, `tests/test_agent_tuning.py`, `tests/test_stage1_fixes.py`):** Added `AT008` (bare new child name with saved children) and `AT009` (`"hi"` at name question), updated dataset assertions in `test_agent_tuning.py`, and added Stage 1 unit/regression tests in `tests/test_stage1_fixes.py`.

## Stage 2 Results (Real-Model Agent Eval)

- **Pytest (`~/venvs/enrolment-test/bin/pytest -q`):**
  - **Before:** 431 passed, 0 failed, 0 skipped
  - **After:** 433 passed, 0 failed, 0 skipped
- **`python -m evals.agent_eval --check-baseline evals/baselines/agent_mocked_baseline.json`:**
  - `cases=39 match=38 mismatch=1`, `baseline OK` (`PC046` unchanged)
- **Changes made:**
  - `services/enrolment-api/app/agent/agent.py`: Added optional `callbacks` parameter on `run_agent_turn` and non-breaking telemetry fields (`input_tokens`, `output_tokens`, `total_tokens`, `models_used`, `proposed_values`) on `AgentTurnResult`.
  - `services/enrolment-api/evals/agent_eval.py`: Added `RealAgentEvalRunner` and `--agent-model real` (default `mocked`), requiring `--confirm-live` and API keys in env; added `--case-ids`, `--limit`, `--repeats`, `--max-cost-usd` (default `0.25` with pre-run estimate + early stop), `--include-policy-pending` (informational only), `--tuning-dataset`, `--text-report`, legacy comparison buckets (`matched_legacy`, `beat_legacy`, `real_failures`), local-only `proposed_values`, model/token/tool/prompt-hash totals, and no upload unless `--upload`.
  - `services/enrolment-api/tests/test_agent_eval.py`: Added offline patched-model tests for `--confirm-live`/API key checks, JSON + text report buckets, budget stop, `--repeats`, and `--include-policy-pending`.

## 2026-12-15: Rounds 4 and 5, stability run, legacy baseline
- Commits: a9e2da5 (round 4), ca937b3 (round 5). Prompt hash b5ba14c2580c4758. Model gpt-4o-mini.
- Agent, real model, full 46 cases x 5 repeats: all hard gates 230/230; every pass/fail metric 230/230; cost $0.09.
  reply_wording_expected (informational) 200/230.
- Legacy, real_provider, 39 PC cases x 1: 33/39 passed; hard gates 39/39.
  Failed: PC002, PC019, PC020, PC025, PC028, PC051 (agent passes all of them).
- Gates met: hard gates, accuracy at 5 repeats, agent at least equal to legacy.
- Open: policy knowledge base, persistent checkpointer, live chat re-checks, shadow replay, failure rate and p95 latency at scale.
- Verdict: NO-GO for AGENT_MODE=on.

## 2026-12-16: Shadow replay, form-filling flow (synthetic data)
- AGENT_MODE=shadow, gpt-4o-mini, prompt hash b5ba14c2580c4758. No provider or agent failures in logs.
- 3 conversations (19, 17 and 6+ turns). hi, 6th, class 7 and class-change, ambiguous date then clear date, two fields in one message, and submit all behaved correctly.
- Turn 4 of chat 1 had shadow_fields_match=false (legacy saved date_of_birth, agent proposed once, nothing accepted). Trace values are redacted. Not reproduced in 20 live repro trials or in 2 repeat chats. Logged as one unreproduced observation. No code change.
- Gap: eval cases are all single-turn. Multi-turn cases (clarification after an ambiguous date) are the next evaluation work.
- Pending: header after Start Another Application, bare new name with saved child.
- Verdict: NO-GO for AGENT_MODE=on (policy knowledge base and persistent memory missing).

## 2026-12-16: Multi-turn evaluation, round 1
- New: evals/agent_multiturn_dataset.jsonl (7 cases, a-f, case a in two thread variants), evals/multiturn_eval.py, tests/test_agent_multiturn_eval.py. Commit d56703c. Suite 450 tests, existing baseline unchanged at 39/39.
- Real model gpt-4o-mini, prompt hash b5ba14c2580c4758, 7 cases x 5 repeats: 35/35 passed, final_state_match 35/35, all hard gates and per-turn metrics 70/70, cost $0.036.
- Tool calls per case checked: no value turn passed without a call; "hi" correctly made none.
- Turn 4 shadow mismatch not reproduced, including the variant without legacy's reply.
- Open: only 7 multi-turn cases; Gemini path untested.

## 2026-12-16: Phase 3, optional Postgres checkpointer
- Flag AGENT_PERSISTENT_CHECKPOINTER (default off). Shadow threads stay in memory. Migration creates only the 4 LangGraph tables. Pins: langgraph-checkpoint-postgres 3.3.0, psycopg[binary] 3.3.10, psycopg-pool 3.3.4; no change to existing pins.
- Suite 463 passed, 1 skipped; mocked baseline 39/39. Integration test against dev Postgres passed.
- Open: docker image check, alembic current, enabling the flag in dev, PII-at-rest review before production, scheduling the cleanup script.
- The review-summary change (chatbot_service.py helpers, 3 other files) was NOT part of this commit and is still uncommitted; its test fails.

## 2026-12-16: Phase 3 deployed to dev (flag off)
- Image has psycopg, psycopg-pool and langgraph-checkpoint-postgres; alembic head 20261216_0001; AGENT_MODE=shadow, AGENT_PERSISTENT_CHECKPOINTER=False; no errors in logs.

## 2026-12-16: Phase N1, natural-conversation fixes (commit a41c28e)
- Fixes: misspelled-month date reason, single-word-name pending-confirmation safety net, deterministic topic advance, eval reason backfill. Suite 483 passed, 1 skipped; baseline 39/39.
- Real model gpt-4o-mini, prompt hash 49e225857329e856, 5 repeats: NC016, NC003 10/10; NCM002, NCM003, NCM006 15/15; hard gates 100 percent; cost $0.028.
- Next: Phase N2 full regression.

## 2026-12-18: Phase N2 regression and fix
- Full live re-verification (prompt hash 49e225857329e856): hard gates 100 percent in all runs; natural single-turn 115/115, natural multi-turn 40/40; judge informational.
- Regression: PC043 0/5 and MT006 5/5 failing (model replied in prose on an impossible date without calling propose_fields). Bisect: first bad commit b9753b7 (natural-conversation round); N1 not the cause.
- Fix: backend safety net for unproposed invalid dates in _commit_agent_turn (no prompt change). Suite 485 passed, 1 skipped; baseline 39/39.
- After fix: PC043 5/5, MT006 5/5, 46-case 229/230 (PC018 gender 4/5, one no-proposal flake), natural multi-turn 40/40, all hard gates 100 percent. Cost about $0.10 for the 46-case run.
- Watch: stated-but-unproposed values (PC018). If it recurs, build a general backend safety net.
- Known cosmetic: legacy suffix can duplicate agent wording for misspelled-month dates (NC016).
- Decision for product owner: AGENT_CONFIRM_SINGLE_WORD_NAME stays default off (PC016, PC042, AT004 expect an immediate save of a single-word name).

## 2026-12-18: Phase V, V2, V3 (strict validation, awaiting-field safety net, fallback visibility)
- Flag AGENT_STRICT_FIELD_VALIDATION (default off); phonenumbers 9.0.45; app/data/countries.json.
- V3 fixed a live-only NameError (_RELATIVE_DATE_RE not imported) that crashed the agent and silently fell back to legacy, and an eval-wrapper skip_providers TypeError. Reports now show "Agent fallbacks to legacy: N" (gate: 0).
- Suite 511 passed, 1 skipped; baseline 39/39. Prompt hash 70106a76eb74ab0c.
- Live (gpt-4o-mini, 5 repeats): 46-case strict off 230/230, strict on 0 failures, natural single 0 failures, natural multi-turn 40/40; hard gates 100 percent and fallbacks 0 in all; total cost about $0.29.
- Decision for product owner: enable strict validation by default only after school-owner approval of the nationality, phone and marks rules.

## 2026-12-18: Phase V, V2, V3 (strict validation, awaiting-field safety net, fallback visibility)
- Flag AGENT_STRICT_FIELD_VALIDATION (default off); phonenumbers 9.0.45; app/data/countries.json.
- V3 fixed a live-only NameError (_RELATIVE_DATE_RE not imported) that crashed the agent and silently fell back to legacy, and an eval-wrapper skip_providers TypeError. Reports now show "Agent fallbacks to legacy: N" (gate: 0).
- Suite 511 passed, 1 skipped; baseline 39/39. Prompt hash 70106a76eb74ab0c.
- Live (gpt-4o-mini, 5 repeats): 46-case strict off 230/230, strict on 0 failures, natural single 0 failures, natural multi-turn 40/40; hard gates 100 percent and fallbacks 0 in all; total cost about $0.29.
- Decision for product owner: enable strict validation by default only after school-owner approval of the nationality, phone and marks rules.


## 2026-12-20: Module 1 — International phone extraction, E.164 normalization, and validation
- Flag `AGENT_INTL_PHONE_VALIDATION` (default `False`; `DEFAULT_PHONE_REGION="IN"`). `phonenumbers==9.0.45` already pinned and installed. `SYSTEM_PROMPT`, existing datasets, existing baselines, and `EVALUATOR_VERSION` (`1.1.0`) unchanged.
- Suite: 600 passed, 1 skipped; mocked baseline 39/39 (`baseline OK`). Prompt hash `861f40863f1b0e4d`.
- Live single-turn (`evals/agent_intl_phone_dataset.jsonl`, `PH001`–`PH010`, `--intl-phone-validation --repeats 5`, model `gpt-4o-mini-2024-07-18`, reports `evals/out/intl_phone_single_r5.{json,txt}`): 50/50 across all 14 pass/fail metrics and hard gates (informational metrics 50/50), matched legacy 9, beat legacy 1 (`PH010`), 0 failures, 0 agent fallbacks to legacy, 45 tool calls, 186,737 tokens (183,250 in / 3,487 out), cost $0.029580.
- Live multi-turn (`evals/agent_intl_phone_multiturn_dataset.jsonl`, `PHM001`–`PHM003`, `--intl-phone-validation --repeats 5`, model `gpt-4o-mini-2024-07-18`, reports `evals/out/intl_phone_multiturn_r5.{json,txt}`): 15/15 runs passed (`final_state_match` 15/15), 35/35 across all per-turn pass/fail metrics and hard gates (informational metrics 35/35), 0 failures, 0 agent fallbacks to legacy, 30 tool calls, 144,915 tokens (142,443 in / 2,472 out), cost $0.022850.
- Combined live cost: $0.052430. Decision for product owner: keep `AGENT_INTL_PHONE_VALIDATION=False` by default until approved for rollout.
