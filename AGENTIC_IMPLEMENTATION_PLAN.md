# VedaAcademy Parent Chatbot: Make It Fully Agentic (Phased Plan for the Coding Agent)

Paste "PART A" once at the start of the session. Then run ONE phase at a time (paste only that phase's section). Do not start the next phase until the previous phase's report is reviewed and approved by the user.

Tip for Antigravity: use Planning mode for each phase. Ask for the plan first, review it, then approve execution. Start a fresh conversation per phase and paste PART A again.

---

## PART A: Standing instructions (paste at the start of every phase)

You are working in the repo `Enr_ms_module` (FastAPI + SQLAlchemy backend at `services/enrolment-api`, React frontend at `services/enrolment-web`).

### Goal
Make the parent admissions chatbot fully agentic: the LLM decides which tools to call and what to do next, using LangChain `create_agent` + LangGraph, with LangSmith for tracing and evaluation. The backend still owns safety: validation, persistence, confirmation.

### Current state (already verified, do not rebuild)
- `AGENT_MODE=off|shadow|on` already exists (`app/config.py`, default `off`). The hook is `ChatbotService._try_agent_turn` in `app/services/chatbot_service.py`, called from `_process_response` only when `_agent_mode() != "off"` and `session.current_topic in _AGENT_TOPICS`.
- Agent package exists in `app/agent/`: `agent.py` (create_agent, state-aware prompt), `tools.py` (7 tools: get_application_state, propose_fields, decline_optional, advance_topic, search_schools, select_schools, search_policy), `guardrails.py` (tool-call limit 8, model-call limit, PII redaction, persistence gate), `memory.py` (InMemorySaver), `model.py` (OpenAI primary, Gemini fallback via ModelFallbackMiddleware), `retriever.py` (keyword retriever over `app/agent/policy_docs/`).
- Tools only STAGE changes on `AgentContext`. `_commit_agent_turn` re-validates and writes once. `save_application` is intentionally NOT exposed to the model.
- Any agent exception falls back to the legacy pipeline (`_try_agent_turn` returns None).
- Known gaps: `app/agent/policy_docs/` does not exist (search_policy always empty); InMemorySaver is process-local; agent only covers topics welcome, student_details, academic_history, additional_info, review; many deterministic shortcuts run BEFORE the agent (sentinel commands, school filtering, "same as before", field removal, child-name match, yes/ack/skip replies); agent has only been evaluated with a scripted fake model (`evals/agent_eval.py`), never with a real LLM.

### Hard rules
1. NEVER read, print, edit or overwrite `.env`, `API_KEYS_AND_SERVICES.md`, or any file containing key values. Do not echo any secret in logs, tests, traces or output. If you need a setting value, read it through `get_settings()` and print only non-secret fields (model names, flags).
2. Do not stage, commit or push. Leave changes in the working tree. Run `git status` first; the tree may be dirty with the user's work. Never revert changes you did not make.
3. Small, targeted, additive changes. No rewrite of the chatbot or validation architecture. Do not delete or weaken the legacy pipeline. `AGENT_MODE=off` must remain the default and must behave exactly as before.
4. Never trust LLM output for persistence, topic completion, confirmation, IDs or access. All writes go through the existing validation and the single commit gate.
5. Preserve provider fallback order: OpenAI -> Gemini (only if GOOGLE_API_KEY) -> rule-based. No duplicate DB writes or emails.
6. Do not invent the 19 pending policy rules (DOB minimum age, nationality, board, marks, country phone, medical collection, "none" semantics). Keep those cases blocked. Policy documents may only contain facts already present in the repo docs or explicitly given by the user.
7. Synthetic data only in traces, datasets and tests. No real parent or student data. Never use files under `services/enrolment-api/uploads/`.
8. No `--upload` (LangSmith) and no `--confirm-live` (real LLM calls) without explicit user approval in that conversation. Ask first and state the expected cost.
9. Do not add dependencies without pinning the version and checking compatibility with the already pinned `langchain==1.5.3`, `langchain-core==1.9.3`, `langgraph==1.3.2`, `langsmith==0.16.10`. Show the user the resolver result before changing `requirements.txt`.
10. Read only the files needed for the current phase.

### Working method for every phase
1. Run `git status` and the full test suite BEFORE changing anything. Record collected/passed/failed/skipped. Use the test venv only (`~/venvs/enrolment-test`), not runtime requirements.
2. Write a short plan (files to touch, new tests, risks). Wait for the user's approval if the phase says so.
3. Implement behind a flag or as purely additive code. Write tests first or alongside. Every behaviour change needs a regression test.
4. Re-run the full test suite and `python -m evals.agent_eval --check-baseline evals/baselines/agent_mocked_baseline.json`. Nothing that passed before may fail.
5. End with this report, briefly: files changed, tests (collected/passed/failed/skipped, before vs after), what is still unverified, any decision you need from the user.

---

## PHASE 0: Baseline and safety net (no behaviour change)

Goal: prove the current state and make sure nothing existing can silently regress.

Tasks:
1. `git status`; list modified and untracked files (do not touch them).
2. Run `python -m pytest --collect-only -q`, then `python -m pytest -q`. Record the numbers. The `.pytest_cache` shows `tests/test_chatbot_observability.py` had two failures in a past run; check whether they pass now and report the cause if not. Do not "fix" by editing tests unless the test is clearly wrong; ask first.
3. Run `python -m evals.agent_eval --check-baseline evals/baselines/agent_mocked_baseline.json`. Record result. Note the one known mismatch (`next_action_topic`, 38/39) and explain the cause; do not change it yet.
4. Using `get_settings()` only, print: `AGENT_MODE`, `LLM_MODEL`, `LLM_FALLBACK_MODEL`, `AGENT_MAX_TOOL_CALLS`, `LANGSMITH_TRACING`. Confirm the model names are real (not `...-does-not-exist`). Do not print any key.
5. Add `docs/AGENT_ROLLOUT_LOG.md` with the baseline numbers and a checklist for the remaining phases.

Acceptance: zero source changes except the new doc. Report baseline.

---

## PHASE 1: Real-model shadow mode and trace visibility

Goal: see how the agent behaves with a real LLM without affecting any parent, and make failures and fallbacks visible in LangSmith.

Tasks:
1. Review `_try_agent_turn`'s shadow branch. Make shadow runs record, in LangSmith trace metadata (redacted, no PII): tool names called in order, tool-call count, `limit_hit`, fields the agent would have changed (field NAMES only), agent topic vs legacy topic, and whether the agent reply was produced. Tag shadow traces `agent mode:shadow`.
2. When the agent path fails and the legacy pipeline takes over, add a trace tag/metadata such as `fallback:legacy_from_agent` plus a safe failure category (reuse `_provider_failure_category`). Keep the existing tags (`fallback:google`, `fallback:rule based`, `provider:*`) unchanged.
3. Investigate a latency problem: if the agent fails because both providers are down, the legacy path calls the same providers again (up to 4 failing calls x `LLM_TIMEOUT`). Propose and implement the smallest safe fix (for example, remember within the turn that a provider already failed so legacy skips straight to rule-based). Add a test with mocked provider failures that asserts the number of provider attempts per turn. Keep the order OpenAI -> Gemini -> rule-based for a normal turn.
4. Add `app/agent/` unit tests for the new trace metadata (mocked, no network).
5. Write `docs/SHADOW_RUNBOOK.md`: how the user sets `AGENT_MODE=shadow` in their own `.env`, which LangSmith filters to use, which metadata to compare, what "good" looks like. The user edits `.env` themselves; you must not.

Acceptance: `AGENT_MODE=off` traces and behaviour unchanged. Shadow never writes to the DB (existing test `test_shadow_mode_never_writes_and_uses_legacy` must still pass). New tests green.

Stop and ask the user to run shadow mode manually with synthetic conversations and share the findings before Phase 2.

---

## PHASE 2: Policy knowledge base for `search_policy`

Goal: the agent can answer policy/FAQ questions from real content, never from guesses.

Tasks:
1. Create `app/agent/policy_docs/` with a few small `.md` files. Source content ONLY from facts already in the repo (for example `requirements-enrollment/`, `PROJECT_REPORT.md`, seed data, the document rules in `document_service.py`, grade/age config in `config.py`). Each file starts with a short title and a `Source:` line naming the repo file it came from. Mark anything that depends on the 19 pending policy rules as "NOT CONFIRMED" and do not state it as fact. Ask the user for any missing school-specific content (fees, dates, contacts) instead of inventing it.
2. Make sure the Docker build includes the folder (check `services/enrolment-api/Dockerfile`).
3. Tests: retriever returns relevant snippets for 5 to 8 realistic questions; returns empty for out-of-scope questions; the agent system prompt rule "answer only from search_policy, otherwise say you don't know" is respected (use the scripted fake model).
4. Keep the keyword retriever. Do not add embeddings in this phase.

Acceptance: `search_policy` is non-empty in tests; no change to any other tool.

---

## PHASE 3: Persistent conversation memory (checkpointer)

Goal: agent conversation memory survives restarts and works with multiple workers.

Tasks:
1. Propose (do not apply yet) the dependency: `langgraph-checkpoint-postgres` plus its `psycopg` requirement. Verify compatibility with the pinned `langgraph==1.3.2`. Note that the Postgres saver uses psycopg, not asyncpg, so the connection string differs from `DATABASE_URL` (`postgresql+asyncpg://...`). Show the resolver output and wait for approval.
2. In `app/agent/memory.py` add a factory selected by a new setting, for example `AGENT_CHECKPOINTER=memory|postgres` (default `memory`). Keep `get_checkpointer()` working exactly as today when set to `memory`.
3. Initialise the Postgres saver (including its one-time `setup()`) in the FastAPI lifespan in `app/main.py`, and close it on shutdown. If initialisation fails, log a warning and fall back to `InMemorySaver`; the app must still start. Check `tests/test_lifespan_warmup.py` still passes.
4. The checkpointer stores messages only. Application data and topic stay in the existing DB session as today.
5. Tests: with the in-memory default nothing changes; a mocked/ephemeral test of the factory; a test that a failed Postgres init falls back safely.
6. Do not create Alembic migrations for the checkpointer tables; the saver's own `setup()` owns them. Document this.

Acceptance: default behaviour unchanged; Postgres mode is opt-in.

---

## PHASE 4: Expand the toolset (additive, one tool at a time)

Goal: give the agent real capabilities beyond field collection, without giving it write power.

Design rules for every new tool:
- Thin `@tool` wrapper over an existing service or function. Never raises; returns `{"ok": ..., ...}` or the existing `_err(...)` shape.
- Session IDs, parent IDs, child IDs and confirmation come from `AgentContext` (closure), never from model arguments, so the model cannot forge them.
- Read-only tools first. Write-type tools only STAGE on the context; the existing commit gate persists after re-validation.
- Each tool gets: a pydantic args schema, a clear docstring, unit tests (success, invalid input, error path), an entry in `ALLOWED_TOOLS` in `evals/agent_eval.py`, and a trajectory test.
- The system prompt has a test limiting it to about 250 tokens (`test_system_prompt_under_250_tokens_and_has_required_rules`). Do not bloat the prompt: put tool guidance in tool descriptions, not in the prompt. If a prompt change is unavoidable, keep the test passing.

Suggested tools, in this order (confirm the list with the user before building):
1. `get_required_documents(school_id)` read-only, wraps the existing document rules.
2. `get_application_status()` read-only, based on the verified-submission logic (`_has_verified_submitted_application`).
3. `list_children()` / `select_child(child_id)` with `child_id` validated against the parent's own children (parent comes from context).
4. `compare_schools(school_ids)` wrapping `compare_service`.
5. `recommend_schools(grade, board, city, area)` improving on `search_schools` using the same DB query helper.
6. `correct_field(field, value, evidence)` and `clear_field(field)` to replace the removal/correction shortcuts later; must reuse `validate_field`, `merge_validated_fields` and the rejected-correction logic.

Acceptance: each tool lands in its own small step with its tests green. The existing 7 tools are untouched.

---

## PHASE 5: Extend the agent to the schools and documents stages

Goal: the agent handles the whole conversation, not only the form-filling topics.

Tasks:
1. Add a setting such as `AGENT_EXTENDED_TOPICS=false` (default off). When true, `_AGENT_TOPICS` also includes `schools` and `documents`. When false, behaviour is identical to today.
2. UI-driven sentinel messages (`__continue_to_schools__`, `__select_schools__:`, `__application_submitted__`, `__apply_more_schools__`, `__new_child__`, `__edit_details__`) are button events, not language. KEEP them deterministic.
3. Final application submission stays a code path: only the existing verified submission flow may mark an application submitted, and only after explicit parent confirmation. The agent never submits.
4. `_commit_agent_turn` must keep its existing safeguards: required fields complete before moving to schools/documents/review; selected schools must be active and not already submitted.
5. Tests: scripted-model turns through schools and documents topics; flag off equals current behaviour.

Acceptance: flag off = zero behaviour change; flag on passes new tests plus all old tests.

---

## PHASE 6: Replace deterministic shortcuts with agent behaviour (gradual, flagged)

Goal: the LLM interprets "yes", "skip", "same as before", "remove my phone number", child-name mentions, etc., via tools, while code still enforces the rules.

Tasks:
1. Add a setting such as `AGENT_REPLACE_SHORTCUTS=false` (default off).
2. Migrate ONE shortcut at a time (order: affirmative/ack replies, skip handling, removal, "same as before", child-name match). For each: write parity tests from the 39 safe dataset cases first, run old vs new behaviour, and only then route that shortcut to the agent when the flag is on.
3. Keep the known-bug fixes already made in the legacy path (for example, "no/none" must update only the field asked about, not skip the whole topic). Add explicit regression tests for these in agent mode.
4. If any parity case differs, stop and report instead of loosening the test.

Acceptance: flag off identical to today; each migrated shortcut has parity tests.

---

## PHASE 7: Live evaluation with LangSmith

Goal: measure the real agent against the legacy pipeline with real models.

Tasks (ask for approval before any live call or upload, and state expected cost):
1. Run `evals.agent_eval` in a real-provider mode (reuse the existing `real_provider` runner mode) on the 39 safe cases only. The 19 policy-pending cases stay blocked; PC059 to PC061 stay mocked.
2. Upload to LangSmith as experiments `agent-live-v1` vs `pipeline-live-v1` (only after approval and with `--upload`).
3. Python evaluators (0/1) stay authoritative for field match, validation reason, persistence delta, invalid-correction preservation, mandatory completion, next topic, fallback order. Hard gates: invalid persistence, invalid overwrite, mandatory bypass must be 100%.
4. Add trajectory evaluators: tool allowlist, tool-call budget, no tool called with forged IDs, `search_policy` used before any policy answer, no write outside the commit gate.
5. LLM-as-judge ONLY for relevance, clarity, tone, recovery prompts, unsupported claims. Never for validation, persistence or access.
6. Record code revision, prompt hash, provider and model, dependency versions, dataset and evaluator versions with every run.
7. Document how to configure LangSmith Online Evaluators for live traffic (hard-gate violations, tool-limit hits, fallback rate, latency p95). Do not create anything in LangSmith without approval.
8. CI: keep the mocked eval as the PR gate. Propose (do not enable) a scheduled nightly live run with a budget cap.

Acceptance: a written comparison report in `docs/AGENT_EVAL_REPORT.md` with numbers, failures and recommendations.

---

## PHASE 8: Hardening and rollout

Goal: safe switch-over with an instant rollback.

Tasks:
1. Latency and cost: log per-turn tool count, model calls, tokens and latency in trace metadata; add a soft latency budget and make sure timeouts degrade to the legacy path cleanly.
2. Review `LIMIT_REPLY` and the fallback replies so a parent never sees an error.
3. Confirm per-session and per-day limits (`CHATBOT_MAX_MESSAGES_PER_SESSION`, `CHATBOT_MAX_SESSIONS_PER_DAY`) still apply on the agent path.
4. PII check with synthetic canary values: confirm they are absent from every root and child trace span in agent mode.
5. Update `docs/AGENT_DESIGN.md` and `.env.example` with the new settings and their defaults. Do not touch `.env`.
6. Write the rollout steps: shadow -> `on` in dev -> staging -> production, success criteria per step, and the rollback (`AGENT_MODE=off`, no deploy needed beyond the env change).
7. Do NOT remove the legacy pipeline in this task. That is a separate decision after the agent has matched or beaten it in production metrics.

Acceptance: full tests green, mocked eval gate green, rollout doc complete.

---

## Final checklist (the user ticks these, not the agent)
- [ ] Phase 0 baseline numbers recorded
- [ ] Shadow run reviewed in LangSmith
- [ ] Policy docs approved by the school/product owner
- [ ] Postgres checkpointer approved and tested
- [ ] New tools reviewed one by one
- [ ] Live eval approved, run and reviewed
- [ ] Rollout and rollback plan approved
