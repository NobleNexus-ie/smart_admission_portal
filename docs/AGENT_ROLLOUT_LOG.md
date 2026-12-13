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
