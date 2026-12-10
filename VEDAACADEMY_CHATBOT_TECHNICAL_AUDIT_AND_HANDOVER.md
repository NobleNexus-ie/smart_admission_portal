# VedaAcademy Parent Chatbot — Technical Audit and Handover

**Audit date:** 2026-12-08  
**Scope:** Current source tree, including pre-existing uncommitted work. No application code, tests, datasets, environment files, Docker configuration, or database data were changed. This report is the only file created for this task.  
**Verification limit:** Current Python versions are 3.14.4 and 3.12.14; neither has pytest or project dependencies installed. Python 3.11 is unavailable. No current pytest collection or execution was possible.

## 1. Executive summary

The project contains a FastAPI/SQLAlchemy backend, PostgreSQL persistence, optional Redis-backed rate limiting/cache helpers, and a React/TypeScript Parent Portal. The chatbot is implemented mainly in services/enrolment-api/app/services/chatbot_service.py; deterministic validation is in chatbot_validation.py; LangSmith instrumentation/redaction is in chatbot_observability.py.

There are substantive implementations for sessions, structured LLM extraction, OpenAI-first/Gemini-second/rule-based fallback, validation, persistence guards, school search/selection, and portal-side document/application submission. The chatbot is not verified end to end. The exact “No” shortcut can mark every unanswered optional field in a topic as declined. The child-selection advancement loop can reference uninitialized locals outside field-collection topics. A chat session can be marked submitted without verifying an actual submitted Application. Multi-school notification code reads student_name, while chatbot applications store student_full_name.

LangSmith observability is implemented with privacy filtering and synthetic redaction tests. The respond endpoint has a root run and nested custom/model runs; provider attempts and rule fallback have separate runs. Live LangSmith transfer and resolved SDK compatibility were not verified. Other chatbot endpoints do not have the same root trace, and persistence traces report flush rather than commit success.

There is no evaluation implementation in application code. A local 61-case JSONL, dataset guide, coverage register and planning document exist. No code creates a LangSmith dataset, calls evaluate, defines evaluators or records comparable experiments. Reuse the assets after mapping examples to isolated full turns; keep the 19 policy-dependent cases and PC059-PC061 technical failures separate.

| Area | Status | Summary |
|---|---|---|
| Backend/frontend architecture | DONE — source verified | FastAPI/services, SQLAlchemy/PostgreSQL; React/Vite calls /api/v1. |
| Extraction | PARTIAL | Structured LLM extraction plus narrow fallback; actual model quality unverified. |
| Validation/persistence | DONE — source present; current test run unverified | Deterministic merge and chatbot application guards exist. |
| Required/topic transitions | PARTIAL | Main respond path uses validated state; shortcuts, child preload and optional handling have gaps. |
| Provider fallback | DONE — implementation/tests present; live behavior unverified | OpenAI, Gemini if configured, then rules after failures. |
| LangSmith | PARTIAL | Opt-in config, redaction, respond root/children; live transfer/all-route coverage unverified. |
| Evaluation | TODO | Local dataset exists; remote dataset/evaluators/experiments do not. |
| Tests | UNVERIFIED | Three chatbot test modules, 47 test-function definitions; pytest unavailable here. |

## 2. Project architecture and important files

| Layer | Files | Responsibility |
|---|---|---|
| Backend startup/config | services/enrolment-api/app/main.py, config.py, database.py | FastAPI app, middleware, router registration, settings, SQLAlchemy engine/session. |
| Chatbot API | services/enrolment-api/app/routers/chatbot.py | Authenticated start/respond/resume/summary/school/child endpoints. |
| Chatbot service | services/enrolment-api/app/services/chatbot_service.py | Conversation state, prompts, provider calls, fallback, transitions, child/school selection and session persistence. |
| Validation | services/enrolment-api/app/services/chatbot_validation.py | Deterministic normalization, field checks, contextual merge and form validation. |
| Observability | services/enrolment-api/app/services/chatbot_observability.py | LangSmith contexts/client, privacy filtering, root/child traces, provider/state/persistence diagnostics. |
| Application/submission | application_service.py, multi_submit_service.py and routers | Create/update/submit applications, validate chatbot form data, upload documents and notify schools. |
| Models | app/models/chatbot_session.py, application.py, application_school.py, application_document.py, child.py, school.py | PostgreSQL/SQLAlchemy records. Chatbot history/data live in JSONB; applications are separate. |
| Parent Portal | services/enrolment-web/src/pages/parent/ChatbotPage.tsx, ChatbotSummaryPage.tsx, ContinueFromChatPage.tsx; src/api/chatbot.ts, api/client.ts | Chat UI, child/school picker, document upload, HTTP integration and form handoff. |
| Local services | docker-compose.yml | API, PostgreSQL, Redis, Mailpit. MinIO is commented out; frontend runs separately. |

Conversation history and working application data are stored in PostgreSQL, not Redis. Redis is attempted by app/middleware/rate_limit.py for rate limits, with an in-memory fallback. app/utils/cache.py is a separate helper. database.py::get_db commits after successful requests and rolls back on exceptions. Chat services flush before this commit. main.py runs Base.metadata.create_all on startup; Alembic config exists, but no migration version files were found in the inspected versions directory.

## 3. End-to-end chatbot execution flow

### Parent message path

1. ChatbotPage.tsx::sendMessage appends the user message optimistically and calls chatbotApi.respond, POST /chatbot/respond. src/api/chatbot.ts defines this call. src/api/client.ts adds bearer auth and defaults to http://localhost:8000/api/v1.
2. app/routers/chatbot.py::respond validates session_id and a 2,000-character message limit, requires a parent JWT, and calls ChatbotService.process_response (chatbot.py:13-16,65-73).
3. process_response delegates to run_parent_chatbot_request. If enabled/initialized, it creates parent_chatbot_request around _process_response; otherwise it disables ambient tracing and executes normally (chatbot_service.py:1360-1365; chatbot_observability.py:384-449).
4. _process_response fetches the session scoped by session and parent IDs, enforces message count, handles edit/skip/school/submission commands, appends history and handles review separately (chatbot_service.py:1363 onward).
5. _build_messages calls _build_system_prompt, adds stored history and current input (chatbot_service.py:292-379). Prompt includes parent profile, saved children, current field status and collected values. This PII is sent to configured LLM providers; LangSmith redaction does not redact provider requests.
6. trace_candidate_extraction wraps _call_llm. _call_llm attempts OpenAI first, Gemini only if GOOGLE_API_KEY is configured, and rule fallback after configured provider failures. Each actual provider stage is separately wrapped and errors classified (chatbot_service.py:386-440,481-534; chatbot_observability.py:451-487,562-676).
7. _call_langchain builds LangChain messages and invokes structured ChatbotExtraction with message, extracted_fields dict[str,str], and topic_complete (chatbot_service.py:275-285,481-505). LangChain child runs should inherit the active LangSmith context.
8. Extracted candidates go through merge_validated_fields using existing state/raw input/context. Inline deterministic fallback supplements grade, phone and numeric DOB; it is not a full fallback extractor on successful LLM turns. User-facing response and required completion are adjusted from backend state (chatbot_service.py:1835 onward; chatbot_validation.py:245-302).
9. State transitions and persistence are recorded; history/topic/application data are flushed, then database dependency commits at request completion (observability.py:805-879; database.py:28-35).
10. _session_to_response returns validated fields, missing mandatory/optional fields, history, topic/status, school IDs and child picker data (chatbot_service.py:2204-2226).

### Start and non-respond endpoints

POST /chatbot/start calls start_conversation directly, not run_parent_chatbot_request. It creates/flushes a session, builds welcome messages, calls trace_candidate_extraction, stores welcome response and sets student_details (chatbot_service.py:1084-1158). It may create extraction/model traces without a request root. select_child, resume, summary, school search and switch-to-form likewise do not share the respond root wrapper.

### Provider fallback

_call_llm always starts with OpenAI. Gemini is included only if Google credentials exist. Missing OpenAI credentials become a configuration error; Gemini follows if configured, otherwise the rule fallback follows. Classification covers timeouts, authentication/status codes, rate limits including Google ResourceExhausted, OpenAI APIConnectionError, Google ServiceUnavailable, malformed responses and unexpected errors (chatbot_service.py:386-478). Tests use controlled spies; they do not prove live provider credentials or dashboard ingestion. LLM_MAX_RETRIES exists in settings but is not passed to model constructors, so SDK defaults may retry inside an attempt.

## 4. Implementation status and workflow matrix

The authoritative required/optional split is TOPIC_FIELDS, REQUIRED_FIELDS and OPTIONAL_FIELDS in chatbot_service.py:56-95.

| Field | Current implementation | Status |
|---|---|---|
| Student full name | Required; nonempty text, narrow contextual ambiguity checks | PARTIAL — prompt distinguishes parent/child, but deterministic validation does not reject all parent introductions. |
| DOB | Required; ISO/numeric/common written dates; invalid/future/ambiguous numeric rejected | PARTIAL — age-only rejection exists; conflicting ISO mentions missed; minimum age awaits approval. |
| Gender | Required; Male/Female/Other | DONE for supported values/context checks; no inference should satisfy it. |
| Grade | Required; Nursery/LKG/UKG/Grade 1–12 plus class/std aliases | DONE in validator; fallback integration still needs broad conversation coverage. |
| Nationality | Optional; any nonempty value title-cased | PARTIAL — no allow-list pending policy. |
| Previous school | Optional; nonempty free text | PARTIAL — fallback patterns narrow. |
| Previous board | Optional; aliases normalized, arbitrary text retained | PARTIAL — prompt and validator differ; policy pending. |
| Previous marks | Optional; any nonempty value | PARTIAL — no range/scale rule; policy pending. |
| Emergency contact name | Required; relationship-only values rejected | PARTIAL — fallback coverage limited. |
| Emergency contact phone | Required; syntax/length, common India normalization | PARTIAL — country-specific number validation pending. |
| Medical conditions | Optional free text | BUG/PARTIAL — exact “No” is consumed by global skip before field-aware extraction. Sensitive. |
| Special needs | Optional free text | BUG/PARTIAL — exact “No” is consumed by global skip before field-aware extraction. Sensitive. |

| Stage | Status | Evidence and remaining work |
|---|---|---|
| Welcome | PARTIAL | LLM welcome and saved-child picker exist. Rule fallback bundles name/DOB/gender despite one-field instruction (chatbot_service.py:544-553). |
| Student details | PARTIAL | Validation, age-only DOB rejection, child prefill and correction path exist. Model extraction quality and deterministic parent/child distinction remain incomplete. |
| Academic history | PARTIAL | Grade required; previous school/board/marks optional. Fallback exists, but optional prompt bundles fields and bare “No” can bulk-skip. |
| Additional information | BUG/PARTIAL | Emergency name/phone and medical/special needs exist. Bare skip writes None to all missing optional fields and advances (chatbot_service.py:1661-1709). |
| Review/edit | PARTIAL | Summary and corrections exist; full multi-turn correction variants are not comprehensively tested. |
| School selection | PARTIAL | Search and active UI selections exist. API stores submitted IDs without validation at transition (chatbot_service.py:1468-1497); final submit validates more. |
| Documents | PARTIAL | Portal requires birth certificate/photo/extras. Compose targets MinIO but service is commented out (docker-compose.yml:14,57-69). |
| Final submission | PARTIAL/BUG | Portal creates/uploads/submits then signals chatbot. API command itself only checks fields/selection before setting status; alternate summary path does not update chat status (chatbot_service.py:1514-1536; ChatbotSummaryPage.tsx:182-251). |

## 5. LangSmith observability audit

### Configuration

| Check | Status | Evidence |
|---|---|---|
| LANGSMITH_TRACING | PARTIAL | Defaults false; checked before client/context use (config.py:41; observability.py:316-340). |
| Project name | DONE — source verified | Default VedaAcademy-Parent-Chatbot passed to contexts (config.py:43; observability.py:353-356,416-420). |
| Docker environment | PARTIAL | API has env_file .env (docker-compose.yml:9-10); .env example does not list LangSmith keys. No secret values were read. |
| SDK version | UNVERIFIED | requirements: langsmith>=0.16.8,<1.0; LangChain also unpinned ranges. Current Python environments lack these packages. |
| Endpoint | DONE — configured default | No custom endpoint setting; SDK default is used. No live account/network test. |

### Trace coverage

Respond is intended to produce:

    parent_chatbot_request
    ├── candidate_field_extraction
    │   ├── openai_attempt (only when run)
    │   │   └── LangChain model/structured-output child run(s)
    │   ├── provider_attempt_failure (only on failure)
    │   ├── gemini_attempt (only when run)
    │   │   └── LangChain model/structured-output child run(s)
    │   └── rule_based_fallback (only when reached)
    ├── contextual_semantic_validation_and_merge
    ├── missing_required_field_detection
    ├── chatbot_topic_state_transition (on transition)
    └── application_persistence (flush events)

| Trace element | Status | Notes |
|---|---|---|
| Respond root | DONE — implementation/test present | Safe root summaries include final provider/status/fallback depth and safe failures. |
| LangChain model runs | PARTIAL | Expected to auto-trace in explicit context; fake nested model test exists; no live run inspected. |
| Provider stages | DONE — implementation/test present | Separate names; no fake run for an unexecuted stage. |
| Validation/required/state | DONE — source/test present | Custom wrappers record field names, safe codes, missing names and transitions. |
| Persistence | PARTIAL | Trace indicates flush success, not transaction commit. |
| Other endpoint roots | PARTIAL | Start/select-child/resume/summary/search/switch lack the common root. |
| Errors | PARTIAL | Provider message text is not retained; safe categories are. Other route failures lack chatbot root context. |

### Redaction and privacy

_redact_mapping is deny-by-default. _privacy_filter_run_operations keeps allowlisted run fields, recursively filters child_runs, redacts inputs/outputs/metadata/errors, replaces unapproved run names with redacted_run and omits serialized model details/events/attachments (observability.py:257-313). Client installs anonymizer and hide-input/output/metadata filters (observability.py:316-335). Safe provider/model, usage, finish reason, topic, field names and validation codes are selectively retained.

test_chatbot_observability.py has synthetic redaction tests for Example Student, 15/03/2021 and 9876543210, nested FakeListChatModel runs, output, metadata and exception content (lines 28-119). These are meaningful source-level tests but could not be rerun here and do not prove live upload. Coverage does not separately test every PII form (email/address/arbitrary IDs/all medical prose/Unicode/evolving SDK payloads). The broad SDK range requires testing against the deployment resolution. Parent/child details are intentionally sent to LLM providers; LangSmith redaction does not protect provider processing. _langsmith_client caches initialization failure for process lifetime, so retry likely requires restart.

**Overall: PARTIAL.** Privacy-aware tracing code exists, but live project ingestion, resolved SDK compatibility, outage behavior and all-route trace coverage remain unverified.

## 6. LangSmith evaluation readiness and plan

| Asset | Status | Evidence |
|---|---|---|
| Local dataset | DONE | Root JSONL, 61 cases. |
| Dataset guide | DONE | Root Markdown guide defines record fields, unresolved policy and scoring ideas. |
| Coverage register | DONE | Test coverage note describes 39 safe, 19 pending, 3 technical. |
| Remote LangSmith dataset | TODO | No dataset ID/import implementation found. |
| Eval input/output schema | PARTIAL | JSONL holds input state/message and expected candidate/validation/persistence/action/response/trace; no evaluation adapter/result schema. |
| Reference results | PARTIAL | Expected behavior exists, but API tests inject expected candidates; policy cases unresolved. |
| Evaluators/experiments | TODO | No evaluate call, evaluator definitions or experiment/result persistence. |
| Evaluation tests | TODO | No runner tests. |

### Practical architecture

1. Preserve the existing dataset and guide. Do not replace them. Keep unresolved policy cases blocked, and PC059-PC061 as mocked infrastructure tests. Confirm examples are synthetic and approved for LangSmith before upload.
2. After approval, import eligible examples into a versioned LangSmith dataset with stable case ID, category, priority, policy status and source revision. Examples should include prior turns and application state, not only a single utterance.
3. Create a runner that calls the actual chatbot API/service with fresh isolated DB/session per example and captures structured outputs: response, validated application state, missing fields, topic/status, validation reasons and provider attempts. Do not infer persistence from response wording.
4. Separate backend compliance runs using controlled extraction candidates from real-provider extraction-quality runs. Label them distinctly.
5. Implement Python evaluators first: field match, validation decision, persistence delta, invalid correction preservation, mandatory completion, next action and fallback sequence. Score 0/1 per check and make invalid persistence/overwrite/mandatory bypass hard gates.
6. Use LLM-as-judge only for response relevance, clarity, respectful tone, correct recovery prompt and unsupported claims. Calibrate it against human-reviewed synthetic examples. Never delegate business validation/access control/persistence to a judge.
7. Use human review for ambiguous and policy cases. Keep technical failures as controlled mocked runs.
8. Record code revision, prompt hash, provider/model, dependency versions, dataset version and evaluator version. Compare per-case/category outcomes and inspect changed examples. Keep quality scores separate from safety hard gates.

| Behavior | Evaluator | Score |
|---|---|---|
| Extraction | Python normalized exact match | 0/1 per field and expected field-set match. |
| Validation/reason | Python validator/state inspection | 0/1 per field/reason. |
| Persistence/correction | Isolated DB/session diff | 0/1, hard no-invalid-persistence/no-invalid-overwrite gates. |
| Required completion/topic | Backend state/action evaluator | 0/1 for next missing field/topic. |
| Optional responses | Multi-turn Python replay | 0/1 once policy is confirmed. |
| Response quality/hallucination | Calibrated LLM judge + human sample | Rubric score and unsupported-claim flag. |
| Fallback/trace | Python spies + synthetic trace inspection | Exact stage order, final provider, no fake stage, no PII canaries. |

VedaAcademy_LangSmith_Observability_Evaluation_Implementation_Plan.md is a proposal, not evidence of a remote dataset or evaluator implementation.

## 7. Bug and issue register

| Priority/status | Finding | Evidence / next verification |
|---|---|---|
| Critical — BUG | Exact no/none/nope is treated as topic-wide optional skip, writing None to all missing optionals and advancing. | chatbot_service.py:1661-1709. Add API turn test: no medical conditions, then ask special needs; clarify global skip semantics. |
| High — BUG | select_child may reference required_here/optional_unanswered when current_topic is outside TOPIC_FIELDS; may raise UnboundLocalError. It checks raw optional state. | chatbot_service.py:1198-1209. Guard topic and use validated state; test each resumable topic. |
| High — BUG | Chat command can mark session submitted without verifying submitted Application or documents. | chatbot_service.py:1514-1536. Link application or verify server-side, test forged command. |
| High — BUG | MultiSubmitService reads student_name though chatbot stores student_full_name; email likely says Student. | multi_submit_service.py:103. Correct and assert email variables. |
| Medium — BUG | list_sessions checks completed for submission count; submit sets submitted. | chatbot_service.py:2109 and :1524. Align status and test. |
| Medium — PARTIAL | School IDs stored before verifying active/current result set. | chatbot_service.py:1468-1497. Validate at transition. |
| Medium — PARTIAL | Root trace is only guaranteed on respond; other chatbot endpoints lack root. | run_parent_chatbot_request call relationship. Decide and test route coverage. |
| Medium — PARTIAL | Persistence tracing reports flush, not commit. | observability.py:872-879; database.py:28-35. Rename or trace transaction outcome. |
| Medium — BUG/PARTIAL | Welcome fallback asks name/DOB/gender together; later optional prompt bundles fields despite one-question rule. | chatbot_service.py:544-553,1991-2006. Resolve prompt/workflow and test. |
| Medium — PARTIAL | Parent/student distinction chiefly relies on prompt; validator accepts generic nonempty name candidates. | chatbot_service.py:124-147; chatbot_validation.py:225-227,270-283. Add contextual deterministic guard. |
| Medium — PARTIAL | Fallback patterns are narrower than natural speech; successful LLM turns have limited inline deterministic extraction. | chatbot_service.py fallback section and :1858-1900. Add complete-turn fallback tests. |
| Medium — PARTIAL | Multi-submit accepts already-submitted app and may repeat emails on retry. | multi_submit_service.py:44,76-123. Add idempotency/retry behavior. |
| Medium — BUG | ChatbotSummaryPage submits then navigates without updating chat status. | ChatbotSummaryPage.tsx:182-251. Converge status handling. |
| Medium — UNVERIFIED/blocker | Compose targets MinIO but MinIO service is commented; document upload requires storage. | docker-compose.yml:14,57-69; main.py:58-61; application_service.py:260-265. Configure and exercise storage. |
| Low — PARTIAL | LLM_MAX_RETRIES unused; framework/LangSmith ranges not locked. | config.py:40; requirements.txt. Pin/test exact stack. |
| Policy — UNRESOLVED | DOB minimum age, nationality, board, marks, country phone, medical collection and none semantics. | Dataset guide/coverage note. Product owner confirmation required. |

Additional edge cases for tests: conflicting ISO DOBs (conflict scanner omits ISO), compound spelled ages, siblings with the same first name (first substring wins; chatbot_service.py:1268-1290), review correction variants, duplicate retries and full workflow side effects.

## 8. Existing tests and verification

| File | Test function definitions | Coverage |
|---|---:|---|
| services/enrolment-api/tests/test_chatbot_validation.py | 13 | Field/date/age/gender/grade/phone validation, merge preservation, mandatory completion, dataset sanity. |
| services/enrolment-api/tests/test_parent_chatbot_dataset.py | 17 | 39 safe dataset examples through FastAPI with mocked _call_llm; guards, review, fallback, persistence boundaries and normal form paths. |
| services/enrolment-api/tests/test_chatbot_observability.py | 17 | Synthetic privacy filtering, nested fake model trace, fallback dispatch/classification, persistence and tracing unavailable. |

47 is a static count of function definitions, not pytest's discovered test count; parameterization and import-skip affect collection. The current audit could not collect/run:

| Result | Current audit |
|---|---|
| Pytest collection count | UNVERIFIED — pytest unavailable |
| Executed / passed / failed | 0 / 0 / 0 (none ran) |
| Skips and warnings | UNVERIFIED |
| Runtime | Python 3.14.4 default; 3.12.14 available; Python 3.11 unavailable |
| Dependencies | pytest, langsmith, langchain-core absent from available interpreter |

The previous conversation recorded a 79-pass Python 3.11 run before latest tests; it is not proof for the current tree. Dataset API cases inject fixture candidates, so they verify backend behavior but not production model extraction. No current test proves live provider or LangSmith connectivity.

## 9. Prioritized implementation roadmap

### Phase 1 — Critical correctness

| Priority/task | Likely files | Result / verification |
|---|---|---|
| Critical: fix field-specific no/optional skip | chatbot_service.py, validation and API tests | No to medical updates only medical; special question follows; ambiguous no preserves unrelated state. Confirm global skip policy. |
| High: guard select_child and validated state | chatbot_service.py/tests | No unbound locals; invalid prefill stays missing at all allowed topics. |
| High: authoritative submit state across both UI paths | chatbot_service.py, application service, ChatbotPage and ChatbotSummaryPage | Forged command cannot mark submitted; only successful application submit updates session. |
| High: correct multi-submit name and retry idempotency | multi_submit_service.py/tests | Correct notification name; retry does not duplicate effects. |
| High: deterministic parent/student name distinction | validation/service/tests | Parent introduction cannot satisfy student name; explicit child phrase/context works. |

### Phase 2 — Complete workflow

| Priority/task | Likely files | Dependency / verification |
|---|---|---|
| High: validate selected school IDs in chatbot API | chatbot_service.py/tests | Define active/current-result rule; reject invalid IDs. |
| High: coherent optional ask/skip semantics | chatbot_service.py/prompts/tests | Product confirmation; one-field next action, no cross-field skip. |
| Medium: storage and server-side required document checks | Compose/storage/document service | Decide MinIO/S3; successful uploads and missing-document API rejection. |
| Medium: align session statuses/submitted count | chatbot_service.py/tests | Correct count after submitted state. |
| Medium: broaden full-turn extraction/fallback tests | chatbot_service.py/tests | Parent/student, correction, ambiguity, multi-field, Hinglish, topic/history. |

### Phase 3 — LangSmith observability

| Priority/task | Likely files | Verification |
|---|---|---|
| High: lock/test SDK stack | requirements/test env | Exact resolved versions and sanitizer tests on Python 3.11. |
| High: add deliberate root coverage for other chatbot endpoints | chatbot router/observability | Assert intended roots and parent IDs. |
| High: clarify flush versus commit trace | database/observability | Commit failure reflected without changing transaction behavior. |
| High: inspect synthetic live trace | local config/dashboard | Canary values absent across root/children; correct hierarchy/project. |
| Medium: test init/network outage and recovery | observability tests | Chat continues once, no duplicate call, recovery behavior documented. |

### Phase 4 — Evaluation

| Priority/task | Files | Verification |
|---|---|---|
| High: policy/privacy approval for current dataset | guide/JSONL | 39 eligible cases gated; 19 blocked; 3 failure-injection. |
| High: replay/import adapter | New eval module/script | Fresh isolated session, structured actual results, preserve source dataset. |
| High: deterministic evaluators | New evaluator module/tests | Field/validation/persistence/transition/fallback and hard gates. |
| Medium: calibrated LLM judge | Eval config/prompt/tests | Only response quality/unsupported claims; human calibration. |
| Medium: baseline/comparison | Eval runner/docs | Store version metadata and compare per-case metrics. |

### Phase 5 — Integration verification

| Priority/task | Verification |
|---|---|
| High: complete backend regression on Python 3.11 | Exact collect/pass/fail/skip/warning counts. |
| High: end-to-end parent journey | Welcome through real application, documents and single/multi submit; no duplicate side effects. |
| Medium: frontend build/lint and Docker smoke | npm ci/build/lint, health/auth/CORS, DB/Redis/storage upload. |
| Medium: final dashboard/evaluation review | Synthetic privacy evidence and reproducible comparison. |

## 10. New Codex agent handover

### Starting services

Begin at the repo root. Inspect git status first; this audit observed modified and untracked files. Ensure a root .env exists without printing secrets.

    docker compose up --build enrolment-db enrolment-redis enrolment-mailpit enrolment-api

API is http://localhost:8000; docs http://localhost:8000/docs. PostgreSQL host port 5433, Redis 6380, Mailpit UI 8025 and SMTP 1025. Compose maps API S3 endpoint to enrolment-minio:9000, but MinIO is commented out.

Run frontend separately:

    cd services/enrolment-web
    npm ci
    npm run dev

The package script starts port 3000 and overrides vite.config.ts port 3001. API default is http://localhost:8000/api/v1.

Backend tests live in services/enrolment-api/tests. Runtime requirements do not contain pytest. Use Python 3.11 per Dockerfile and a separate test dependency setup:

    cd services/enrolment-api
    python -m pytest --collect-only -q
    python -m pytest -q tests/test_chatbot_validation.py tests/test_chatbot_observability.py tests/test_parent_chatbot_dataset.py
    python -m pytest -q

### LangSmith settings

Environment names are LANGSMITH_TRACING, LANGSMITH_API_KEY, LANGSMITH_PROJECT. Tracing defaults false; project defaults VedaAcademy-Parent-Chatbot. Compose env_file .env passes local values, but .env.example does not document them. Dependency range is langsmith>=0.16.8,<1.0, not an exact lock. Never print API key values.

### Completed implementation to preserve

- Deterministic validation, merge and chatbot persistence-boundary validation.
- OpenAI-first/Gemini-after-error/rule-fallback logic and safe failure categories.
- Privacy-aware LangSmith filtering and custom trace wrappers.
- Local 61-case JSONL, guide, coverage register and separate technical tests.
- Name, grade-fallback and optional-field regression tests added recently.

### Recommended first three tasks

1. Fix/test exact “No” against a field-specific optional question.
2. Fix/test select_child topic guard and validated prefill.
3. Make submission status authoritative and fix multi-submit notification name/idempotency.

Then run Python 3.11 chatbot tests, improve trace root coverage, verify one synthetic live trace, and only then implement evaluations after expected rules are stable.

## 11. Constraints for the next agent

- Reinspect source and git status before modifying; this report is a snapshot.
- Make small targeted changes; do not rewrite chatbot architecture or validation.
- Never trust LLM topic_complete or candidates for final persistence/mandatory completion.
- Preserve valid prior values after invalid corrections.
- Do not invent pending admission rules; get product-owner confirmation.
- Keep real parent/student data out of traces, test uploads and datasets.
- Do not upload the dataset or implement evaluators without authorization.
- Preserve fallback order and prevent duplicated DB/email side effects.
- Do not stage, commit or push unless asked.

## 12. Risks, assumptions and manual checks

1. The tree was already dirty: modified config/router/services/requirements and untracked observability, validation, test, dataset and handoff files. This audit did not change them.
2. Tests could not be collected/run because pytest and dependencies are absent and Python 3.11 is unavailable.
3. No live DB, Redis, storage, SMTP, provider, Docker or LangSmith dashboard was exercised.
4. Nineteen product decisions remain unresolved; see dataset guide and CHATBOT_DATASET_COVERAGE.md.
5. LangSmith hooks need testing against exact deployed SDK versions.
6. Prompt context contains PII sent to providers; trace privacy does not equal provider privacy.
7. Default Compose storage target is unavailable unless compatible storage is supplied.
8. Product must clarify individual optional questions versus global skip and meaning of bare “No”.

## 13. Audit conclusion

Core backend/portal chatbot features, deterministic validation, sequential fallback and privacy-aware tracing exist in source. Local test/evaluation assets exist, but this does not establish a verified production chatbot: tests were not runnable here, dataset API tests mock extraction candidates, several end-to-end routes are uncovered, and concrete optional-answer, child-selection, submission-state and multi-submit defects remain.

**Recommended first action:** run the chatbot test modules under Python 3.11 and add a full API turn regression for “No” to a field-specific medical question. Fix that, child-selection safety and submission integrity before starting evaluations.
