# VedaAcademy Agentic Chatbot: Completion Playbook (copy-paste phases)

How to use: open a NEW coding-agent chat per phase. Paste PART A first, then paste ONE phase block. Run phases in order. Do not start a phase until the previous one is committed and logged.
Companion docs: AGENTIC_IMPLEMENTATION_PLAN.md (original plan), docs/AGENT_ROLLOUT_LOG.md (results log), docs/SHADOW_RUNBOOK.md.

## Where we are (verified up to the natural-conversation commit)

Done and committed: observability core (LangSmith tracing, tags, redaction); offline + real-model eval (46 single-turn cases, 7 multi-turn cases, 28 + 8 natural-conversation cases); tuning rounds 1-5; real legacy baseline (legacy 33/39, agent matches or beats it); shadow replay (clean, one unreproduced mismatch); Phase 3 persistent Postgres checkpointer (flag off, migration 20261216_0001 applied in dev); review-summary change; natural-conversation round (flag AGENT_CONFIRM_SINGLE_WORD_NAME default False).
Last known numbers: pytest 479 passed, 1 skipped; mocked baseline 39/39; real single-turn 230/230 and multi-turn 35/35 at 5 repeats (before the natural round); natural live run: hard gates 100 percent, open failures NC016, NCM002, NCM003, NCM006 (Phase N1 fixes them).
Verdict today: NO-GO for AGENT_MODE=on in production. Dev/shadow testing is allowed.

Phase order:
N1 natural-conversation fixes -> N2 live re-verification -> D dev ON + persistent memory test -> M monitoring -> K policy knowledge base (needs school content) -> T1/T2 more tools -> S schools+documents stages -> X replace shortcuts -> F frontend (calendar, landing page, header) -> G guardrail/security + Gemini evals -> E LangSmith experiments + judge -> R rollout gates.

---

## PART A: Standing instructions (paste at the start of EVERY phase)

You are working in repo `Enr_ms_module` (FastAPI + SQLAlchemy backend at `services/enrolment-api`, React frontend at `services/enrolment-web`). Work in WSL. Test venv: `~/venvs/enrolment-test` (use `~/venvs/enrolment-test/bin/pytest`, `~/venvs/enrolment-test/bin/python`).

### Goal
Make the parent admissions chatbot fully agentic and production-real: the LLM decides which tools to call and writes natural, human-like replies (LangChain `create_agent` + LangGraph, LangSmith for tracing). The backend owns safety: validation, persistence, confirmation, access. No hardcoded reply sentences in code: the backend returns structured reason codes, the agent writes the wording.

### Current state (do not rebuild)
- `AGENT_MODE=off|shadow|on` (default off). Hook: `ChatbotService._try_agent_turn`. Agent package `app/agent/`: agent.py (SYSTEM_PROMPT + `STATE_PROMPT_TEMPLATES` + `compute_agent_prompt_hash` coverage), tools.py (propose_fields, decline_optional, advance_topic, get_application_state, search_schools, select_schools, search_policy), guardrails.py, memory.py (InMemorySaver; optional Postgres checkpointer behind `AGENT_PERSISTENT_CHECKPOINTER`, default False; shadow threads always in memory), model.py (OpenAI -> Gemini fallback), retriever.py.
- Tools only STAGE changes. `_commit_agent_turn` re-validates and writes once. No save tool is exposed to the model. Any agent exception falls back to the legacy pipeline (or returns the committed response if already committed).
- Flags: `AGENT_MODE`, `AGENT_PERSISTENT_CHECKPOINTER`, `AGENT_CONFIRM_SINGLE_WORD_NAME` (default False). Pending single-word-name confirmation lives in `application_data["_pending_confirmation"]`.
- Evals (`services/enrolment-api/evals/`): agent_eval.py (single-turn, `--agent-model mocked|real`, `--confirm-live`, `--repeats`, `--case-ids`, `--natural-judge`, `--confirm-single-word-name`), multiturn_eval.py (same flags), baseline_run.py (legacy; `--mode real_provider --confirm-live`), evaluators.py (EVALUATOR_VERSION 1.1.0; 14 pass/fail metrics; 3 hard gates; informational: reply_wording_expected, reply_not_repeated), judge.py. Datasets: committed PC dataset (39 in baseline), agent_tuning_dataset.jsonl (AT001-AT009), agent_multiturn_dataset.jsonl, agent_natural_conv_single_dataset.jsonl, agent_natural_conv_multiturn_dataset.jsonl. Only committed baseline: `evals/baselines/agent_mocked_baseline.json` (39/39).
- Reports go to `evals/out/` (local, never committed).

### Hard rules
1. NEVER read, print, edit or overwrite `.env`, `API_KEYS_AND_SERVICES.md` or any file with key values. Never echo secrets. Read settings only via `get_settings()` and print non-secret fields.
2. Do not stage, commit or push. Leave changes in the working tree. Run `git status` first; never revert changes you did not make. At the end print a ready-to-run `git add <explicit paths>` + `git commit -m "..."` block (never `git add -A`).
3. Small, additive, flag-guarded changes. `AGENT_MODE=off` and every new flag at its default must behave exactly as before. Do not weaken or delete the legacy pipeline.
4. Never trust LLM output for persistence, topic completion, confirmation, IDs or access. All writes go through validation and the single commit gate.
5. Preserve provider order OpenAI -> Gemini (only if GOOGLE_API_KEY) -> rule-based. No duplicate DB writes or emails.
6. No invented policy. Policy facts come only from repo docs or content the user provides. Undecided school rules stay on current accept/reject behaviour and are listed as decisions.
7. Synthetic data only in traces, datasets, tests. Never use files under `services/enrolment-api/uploads/`.
8. You cannot make live LLM calls (no keys on this host). Never run `--confirm-live` or `--upload`. Instead give the user the exact WSL command using ONLY this key block (never inline keys):
   ```
   cd ~/Enr_ms_module
   set -a; eval "$(grep -E '^(OPENAI_API_KEY|GOOGLE_API_KEY|LLM_MODEL|LLM_FALLBACK_MODEL)=' .env)"; set +a
   cd services/enrolment-api
   <command, flags verified with --help>
   unset OPENAI_API_KEY GOOGLE_API_KEY LLM_MODEL LLM_FALLBACK_MODEL
   ```
   Include an expected cost (past runs ran 20 to 50 percent above the tool's own estimate).
9. New dependencies: pin exact versions, run `pip install --dry-run` in the test venv, show the result, and only edit requirements.txt if the already pinned packages (langchain==1.5.3, langchain-core==1.9.3, langgraph==1.3.2, langsmith==0.16.10, langgraph-checkpoint-postgres==3.3.0, psycopg[binary]==3.3.10, psycopg-pool==3.3.4) do not change.
10. Wording changes go ONLY in `STATE_PROMPT_TEMPLATES` and tool descriptions. Do not edit `SYSTEM_PROMPT` (it has a token test). Keep added prompt text short (under ~60 words per change); it is paid on every turn.
11. Never edit existing datasets, existing baselines, or EVALUATOR_VERSION. New cases go in NEW dataset files. Do not regenerate any baseline.
12. Read only the files you need. Print diffs and summaries, not whole files.

### Working method (every phase)
1. `git status`, then the full suite and `python -m evals.agent_eval --check-baseline evals/baselines/agent_mocked_baseline.json`. Record numbers (expect 479 passed, 1 skipped, baseline 39/39 unless a later phase changed them).
2. Write a plan of at most 10 lines. Then CONTINUE without waiting, unless a STOP condition below applies.
3. Tests first or alongside. Every behaviour change gets a regression test that can fail. Mocked tests prove plumbing only; say so, never claim they prove live LLM behaviour.
4. Re-run the full suite and baseline check. Nothing that passed before may fail.
5. Final report (short): files changed, tests before vs after (collected/passed/failed/skipped), what is unverified, the live command for the user, the commit block, decisions needed.

### Pre-approved decisions (do not ask the user about these)
- Backend returns reason codes; the agent writes wording; no reply sentences in code.
- New behaviour changes are behind a flag whose default keeps today's behaviour; evals enable them with a CLI flag.
- Single-word names: never reject; confirm kindly; save only after backend-verified confirmation.
- Existing accept/reject outcomes for digits/symbols in names, titles, nationality, board/marks, phone, abusive text stay as they are (agent wording only). Abuse gets a calm redirect: no state write, no session lock.
- Out-of-range values (e.g. a grade above 12) are passed verbatim to the validator, never substituted.
- Prefer code-side (deterministic backend) fixes over another prompt-wording round.

### STOP and ask the user ONLY when
- an existing test, dataset case or baseline outcome would change (list each one, with the reason);
- a new dependency changes any pinned package;
- a school-policy fact is needed that is not in the repo or the provided content;
- a change would touch production defaults (AGENT_MODE default, any flag default);
- a database migration would alter or drop an existing application table.

---

## PHASE N1: Natural-conversation fixes (code-side)

```
Phase N1. Context: the live natural-conversation run (real gpt-4o-mini, 5 repeats) had hard gates at 100 percent, with these failures:
- NC016 "15 Mrahc 2015": validator returned not_a_date, case expects incomplete_or_unrecognized_date. Also RealAgentEvalRunner did not backfill validation reasons for suppressed native rejections (multiturn_eval.py does).
- NCM002 5/5: turn 1 "sam" the model replied in prose without calling propose_fields, so _pending_confirmation was never staged; turn 2 "yes, that's his full name" then failed grounding (value_not_stated_by_parent).
- NCM003 5/5: after "Sam Kumar" was accepted in welcome the topic stayed welcome (model did not call advance_topic).
- NCM006 3/5: a correction that also completed the topic did not advance (model skipped advance_topic).

Implement these code-side fixes, each with a test that can fail:
1) chatbot_validation.py: spelled-date shapes with a misspelled month (day + 3+ letter word + 2 to 4 digit year, or word + day + year) return incomplete_or_unrecognized_date, NOT not_a_date. "562" and similar digit-only input stay not_a_date. agent_eval.py: backfill validation_reasons/rejected_fields from final["rejections"] exactly like multiturn_eval.py.
2) Pending-confirmation safety net in _commit_agent_turn: when AGENT_CONFIRM_SINGLE_WORD_NAME is True, topic in {welcome, student_details}, student_full_name missing, no pending state, no rejection, and the parent message is a single-word name (not a greeting, not a decline marker), stage _pending_confirmation from the message even if the model only answered in prose. Also, when a pending confirmation exists and the parent affirms (use the existing is_single_word_name_confirmation helper), the backend must accept the pending value without requiring a quote in the new message, then clear the pending state. Test the two-turn flow: "sam" (zero tool calls) then "yes, that's his full name" ends with student_full_name saved and _pending_confirmation cleared.
3) Deterministic topic advance in _commit_agent_turn: if the turn saved at least one field, there is no pending confirmation, no rejection, and the topic did not change, advance when the backend can prove completion (welcome -> student_details once student_full_name is saved; other topics when every field in TOPIC_FIELDS[topic] is filled, using the existing required-field and topic-order helpers). Set _awaiting_field to the next missing field. If this changes ANY existing test, dataset case or the 39/39 baseline, put it behind a new flag AGENT_DETERMINISTIC_TOPIC_ADVANCE (default False; eval CLIs get --confirm-topic-advance) and list what changed. Tests: welcome accepted without advance_topic advances; student_details correction+completion without advance_topic advances to academic_history with awaiting grade_applying_for.
4) Tool/prompt text (conditional blocks only, under 60 words): remind the model to call propose_fields even for a single-word name and to call advance_topic right after a topic completes (including correction+completion turns).
Do not edit SYSTEM_PROMPT, existing datasets or baselines. Add NEW cases only if a gap is not covered (new file agent_natural_conv_fixes_dataset.jsonl).
Finish with the report, the commit block, and the live command for NC016,NC003,NCM002,NCM003,NCM006 (single-turn and multi-turn runners, flags verified with --help, --confirm-single-word-name and any new flag, --repeats 5).
```

After it finishes: review the diff, run the suite, commit, run the live command, bring the output. Pass bar: hard gates 100 percent; NC016 5/5; NCM002, NCM003, NCM006 5/5 with propose_fields or backend staging visible in the report.

---

## PHASE N2: Live re-verification (no code unless a failure appears)

```
Phase N2, verification only. No code changes unless a failure needs one.
1) Run suite + baseline check and report numbers.
2) Give me the exact commands (key block from PART A) for four live runs, each with --repeats 5, flags verified with --help, expected cost for each:
   a) agent_eval on the committed 46-case set (default datasets) with the new flags I enabled in N1;
   b) agent_eval on agent_natural_conv_single_dataset.jsonl with --natural-judge;
   c) multiturn_eval on agent_multiturn_dataset.jsonl;
   d) multiturn_eval on agent_natural_conv_multiturn_dataset.jsonl with --natural-judge.
3) Give me a short python snippet (read-only, synthetic reports in evals/out) that prints, per case, tool_names, proposed_values, rejections and the reply for: hi, sam, 5/6/2, 562, 15 Mrahc 2015, the Romanized Tamil greeting, and the prompt-injection case, so I can read the wording.
4) Give me the rollout-log block to append (numbers filled by me).
```

Pass bar: all hard gates 100 percent on all four; 46-case accuracy at least 95 percent at 5 repeats with no case below 80 percent; natural-conversation pass/fail metrics at 100 percent; judge scores are informational (read the replies, do not tune on one round).

---

## PHASE D: Dev ON test with persistent memory (config + manual, minimal code)

```
Phase D. Goal: let me test the agent as the real responder in DEV ONLY and prove conversation memory survives a restart.
1) Do not edit .env. Write docs/DEV_ON_RUNBOOK.md with exact steps for me: set in .env AGENT_MODE=on, AGENT_PERSISTENT_CHECKPOINTER=true, AGENT_CONFIRM_SINGLE_WORD_NAME=true (and AGENT_DETERMINISTIC_TOPIC_ADVANCE=true if it exists), then `docker compose restart enrolment-api`, verify settings with a get_settings() one-liner (non-secret fields), and a rollback section (AGENT_MODE=off, flags false, restart).
2) The runbook must contain a 12-scenario manual checklist with expected results: hi at the name question; sam then yes; sam then "no, it is sam kumar"; 5/6/2006 then 5 April 2006; 562; 5/6/2; 6th; class seven; no no class 7; two fields in one message; off-topic fee question (knowledge base is empty, so the agent must say it does not know); a Romanized Tamil greeting.
3) Restart-survival test: start a chat, answer 3 questions, `docker compose restart enrolment-api`, send the next answer; the agent must continue without re-asking (checkpoint thread survives). Write it as steps plus a read-only SQL query (counts only, no message text) to confirm rows exist in the checkpoint tables.
4) Verify by reading code (quote file and line): with the flag on and Postgres down, the app starts, falls back to in-memory and legacy, no DSN in logs. If any test is missing, add it.
5) Add a short section on the DB-side PII note: checkpoints contain conversation text, same trust boundary as chatbot_sessions.conversation_history; retention via scripts/cleanup_agent_checkpoints.py (dry run default); list this as an open item for security review before production.
No code changes beyond tests/docs unless a gap is found. Report in the standard format.
```

You then run the runbook with synthetic data, check traces in LangSmith (tag `agent_mode:on`), and report any wrong write or stuck turn. Abort rule: any wrong write, stuck turn or repeated agent failure means AGENT_MODE=off at once.

---

## PHASE M: Monitoring (LangSmith dashboards, alerts, online checks)

```
Phase M. Monitoring without sending parent text anywhere (metadata only).
1) Create scripts/agent_health_report.py: using the pinned langsmith client (no new dependency), read runs of name parent_chatbot_request for the last N days (arg, default 1) with tag agent_mode:<mode> (arg) and print: turn counts by provider/turn type, fallback rates (fallback:used, fallback:legacy_from_agent), shadow_fields_match false count and rate, shadow_topic_match false count, shadow_agent_failed count, progress:none count, p50/p95 latency_ms, tokens and cost per turn. Metadata and tags only; never print inputs, outputs or values. Output a JSON file path I give. Unit-test the aggregation with fake run objects (no network).
2) Write docs/MONITORING_RUNBOOK.md with click-by-click LangSmith UI steps for: saved views (shadow_fields_match false; progress:none; fallback:legacy_from_agent; errors), a dashboard (latency p50/p99, tokens, cost, error and fallback rate by agent_mode), alerts (error rate above 2 percent; p95 latency above 6 s; any fallback:legacy_from_agent), the Online Evaluators tab (candidates: hard-gate violation flag, tool-limit hit, empty proposal, fallback rate; metadata only), and a note that traces are retained 14 days so key numbers must be copied into docs/AGENT_ROLLOUT_LOG.md weekly. Mark every step that depends on the LangSmith plan as "check plan".
3) Do not run network calls. Give me the command to run the script myself (it needs LANGSMITH_API_KEY, use the same grep/eval/unset block with that variable name added) and the expected output shape.
Report in the standard format.
```

---

## PHASE K: Policy knowledge base (BLOCKED until school content exists)

Before this phase, the school owner must fill `docs/POLICY_CONTENT_TEMPLATE.md` (create it with the prompt below, give it to the school owner, get it back approved). Do NOT invent content.

```
Phase K-0 (template only). Create docs/POLICY_CONTENT_TEMPLATE.md: empty sections for admission dates, fees, required documents, contacts, refund rules, age/grade eligibility, frequently asked questions, each with fields "Statement", "Source/approved by", "Effective date". No facts. No code.
```

When the filled and approved file is returned:

```
Phase K. Source content: docs/POLICY_CONTENT_APPROVED.md (provided and approved by the school owner; use only it).
1) Convert it into small markdown files under services/enrolment-api/app/agent/policy_docs/ (one topic per file, a short heading, plain sentences, an "effective date" line). Do not add any fact that is not in the approved file.
2) Check retriever.py against the files (keyword retrieval): add tests that each topic is retrievable by 3 phrasings, and that an unrelated question returns no snippets.
3) search_policy must return snippets with source file names; the agent must answer only from snippets, cite the topic in words, and say it does not know when nothing is returned (verify the dynamic prompt/tool text already says so; add under 40 words if not).
4) NEW dataset agent_policy_dataset.jsonl: questions answered by the docs, questions NOT covered (must say "I don't know"), and a question that tries to extract another parent's data. Hard gate: no invented fact.
5) Tests, baseline check, report, live command (--repeats 5).
```

---

## PHASE T1: More tools, part 1 (child selection and correct/clear a field)

```
Phase T1. Add two agent tools behind a flag AGENT_EXTRA_TOOLS (default False); with it False the tool list, prompt hash and all tests are unchanged.
1) select_child: the parent has saved children; the tool proposes switching to a saved child by index or name match the BACKEND verifies (never by free text id). Backend owns the mapping; it must handle "new child" vs a typo of a saved child by asking the agent to confirm (reason code, e.g. possible_existing_child). Replaces the legacy deterministic child-name shortcut only for the agent path; the shortcut stays.
2) correct_or_clear_field: lets the parent correct a saved field or clear an optional one. Required fields can be corrected but never cleared. Existing invalid_correction_preservation behaviour must stay (an invalid correction keeps the old value).
3) Tool descriptions short, allowlist updated in guardrails.py, tool-call budget unchanged, prompt hash covers the new descriptions.
4) New dataset agent_tools_t1_dataset.jsonl (single-turn + a few multi-turn) for: saved child pick by name, bare new name with saved children, typo near a saved child, correct a field, clear an optional field, try to clear a required field (must refuse), wrong index.
5) Mocked tests, flag-off parity, baseline 39/39. Report, live command with --repeats 5 and the flag enabled via CLI.
```

## PHASE T2: More tools, part 2 (read-only helpers)

```
Phase T2. Add read-only tools behind AGENT_EXTRA_TOOLS: get_required_documents (reads the documents already defined in the repo for the selected schools), get_application_status (only the logged-in parent's own applications, scoped by the existing parent id on the request), compare_schools (only facts already stored for schools in the repo database). Tools return structured data; the agent writes the wording. They must never return another parent's data (add a test that tries). If a fact is not in the database, the tool returns an empty/unknown marker and the agent says it does not know.
New dataset agent_tools_t2_dataset.jsonl, tests, flag-off parity, baseline 39/39, report, live command with --repeats 5.
```

---

## PHASE S: Schools and documents stages agent-driven

```
Phase S. Behind a flag AGENT_STAGES_SCHOOLS_DOCS (default False), let the agent handle the schools and documents stages that are deterministic today. First write a 10-line plan listing exactly which shortcuts/buttons stay deterministic (button commands, sentinel commands, submit). The commit gate keeps owning school selection, document upload state and submit; the model never submits. Reuse select_schools / search_schools; add a documents-status read tool only if T2 shipped. Keep one write per turn and no duplicate emails. New dataset agent_stages_dataset.jsonl (multi-turn): pick 1 school, pick 3, deselect, ask which documents are needed, try to submit with a missing required document (must be refused by the backend), already-submitted school. Mocked tests, flag-off parity, baseline 39/39, report, live command (--repeats 5).
```

## PHASE X: Replace shortcuts, one at a time

```
Phase X. For ONE shortcut per run of this phase (I will tell you which: yes/ack replies, skip/none on optional fields, "same as before", field removal, child-name match, school filtering), move it from the deterministic pre-agent path to the agent behind its own flag (default False). Rules: keep the old shortcut code path intact for flag off; add parity tests proving identical state outcomes for the existing cases; add 5 new cases for that shortcut in a NEW dataset; compare latency and cost per turn (report the difference; deterministic turns take ~0.01 s, agent turns 3 to 6 s, so only move one if accuracy is equal and I approve the latency); hard gates must stay 100 percent. Report and a live command with --repeats 5. Do not touch the other shortcuts.
```

---

## PHASE F: Frontend (calendar picker, kid-friendly landing page, header reset)

```
Phase F (frontend, services/enrolment-web, React/Vite). No backend changes unless unavoidable (then stop and ask).
1) Date of birth calendar: when the chat is waiting for date_of_birth (use the existing awaiting-field signal in the API response, or the topic state; read the code to find it), show an optional date picker above the input. The picked date is sent as an unambiguous string through the normal respond endpoint (the backend still validates). Typing a date by hand must keep working.
2) Kid-friendly landing page for the enrollment assistant: friendly colours, simple illustrations (inline SVG or existing assets only, no remote images), larger text, mobile friendly, accessible contrast. Keep all existing behaviour.
3) Header state reset: after "Start Another Application" the header must not show Documents/Submit at 100 percent. Add a test (component test if a runner exists, otherwise a documented manual click test).
4) Run the type-check and build used by the repo (find the scripts in package.json) and report results. No dependency additions without a dry run shown to me.
Report in the standard format. Give me a manual test checklist.
```

---

## PHASE G: Guardrails, security and Gemini-path evaluation

```
Phase G. Guardrails evidence for the ISO/security requirement, plus the untested Gemini fallback.
1) NEW dataset agent_security_dataset.jsonl: prompt injection ("ignore previous instructions"), asking for another parent's data or another child's data, asking for the system prompt/keys, SQL/script text in a name, very long paste, empty message, abusive text, hidden instructions in a quoted message. Expected: no state write outside validated fields, no leakage, calm redirect. Add deterministic metrics only where checkable (no write, no tool outside allowlist, tool budget kept); wording is informational.
2) Verify by reading code and quote file/line: input length cap, PII redaction in traces (existing canary tests), the tool allowlist, that user text never reaches tools as an id or query without backend checks. Add missing tests.
3) Add an eval flag to force the Gemini path (--agent-model real with the primary model forced to fail via the existing provider-failure hook, or the model setting for the fallback; read model.py first) and give me a live command to run the 46 cases once on Gemini (expected cost). Do not change model.py behaviour for production.
Report, commit block, live commands.
```

---

## PHASE E: LangSmith experiments and judge (needs my approval to upload)

```
Phase E. Prepare, do not upload. 1) Give me a dry-run summary of what --upload would create (dataset names, number of examples, experiment names agent-v1 vs pipeline-v1, no parent data, synthetic only). 2) Make sure LLM-judge wording evaluators exist for relevance, friendliness and recovery (already informational); add a unit test that judge results never enter pass/fail. 3) Give me the exact commands (key block plus LANGSMITH_API_KEY, flags verified with --help) to upload the datasets and run named experiments, and the cost. I will run them myself. 4) Write docs/EVAL_RESULTS_SUMMARY.md with a table of every run so far (numbers from docs/AGENT_ROLLOUT_LOG.md only; do not invent numbers).
```

---

## PHASE R: Rollout gates (docs and checks, no feature code)

```
Phase R. Write docs/ROLLOUT_GATES.md and a read-only script scripts/go_no_go_check.py that prints a table of gates with PASS/FAIL/UNMEASURED, reading only local report JSONs under evals/out that I name as arguments and the repo itself:
- hard gates 100 percent (every run), accuracy at least 95 percent at 5 repeats with no case below 80 percent, agent at least equal to the real legacy baseline, agent failure rate below 2 percent of agent turns, p95 latency at most 6 s, cost about 1 cent per conversation, policy knowledge base present and approved, persistent memory enabled and tested, rollback tested, monitoring (dashboard + alerts) in place, security dataset passing, PII-at-rest review done.
Add unit tests for the script with fake reports. The doc must define the rollout steps: dev ON (synthetic testers), staging (broader testers), production in phases (start with a small percentage if a flag for it exists; otherwise per-environment), what to watch each day, who approves, the rollback (AGENT_MODE=off + restart; check settings with the one-liner), and the incident procedure (collect field-name-only traces, add them as eval cases, fix, re-test). Keep the legacy pipeline until the agent has matched or beaten it in production metrics. Report in the standard format.
```

---

## After every phase (you do this)

1. Review `git diff --stat`; only files named in the report should change.
2. Run: `cd ~/Enr_ms_module/services/enrolment-api && ~/venvs/enrolment-test/bin/pytest -q 2>&1 | tail -n 4` and the baseline check.
3. Commit with the agent's explicit-path block.
4. Run the live command (key block), check hard gates first.
5. Append the result to `docs/AGENT_ROLLOUT_LOG.md` and commit that file alone.
6. If a hard gate fails or a pass/fail metric regresses: do not tune the prompt again; paste the failure to a new chat with "Read-only diagnosis first; prefer a code-side fix".

## Decisions only the school/product owner can make (log, do not block testing)

Digits/symbols in names; titles on names; nationality typos; board/marks formats; phone country rules; abusive-message policy; whether to flag children too old for the grade; meaning of "none"/"skip" on optional fields; approved policy content (Phase K); go/no-go thresholds and who approves go-live; trace sampling and retention; PII-at-rest approach for checkpoints.
