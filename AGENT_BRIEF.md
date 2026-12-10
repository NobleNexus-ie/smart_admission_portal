# VedaAcademy Parent Chatbot: Agent Brief

## Hard rules
- NEVER read, print, edit or overwrite .env / API keys. LANGSMITH_API_KEY is already set. Only use LANGSMITH_TRACING, LANGSMITH_API_KEY, LANGSMITH_PROJECT (default project: VedaAcademy-Parent-Chatbot).
- Tree is dirty (modified + untracked files). Run `git status` first. Don't stage/commit/push.
- Small targeted changes only. No rewrite of chatbot/validation architecture.
- Never trust LLM topic_complete/candidates for persistence or mandatory completion.
- Preserve fallback order: OpenAI -> Gemini (if GOOGLE_API_KEY) -> rule-based. No duplicate DB/email side effects.
- Synthetic data only in traces/datasets/tests. No real parent/student data.
- Don't invent the 19 pending policy rules (DOB min age, nationality, board, marks, country phone, medical collection, "none" semantics). Keep those cases blocked.
- Read only files needed for the current phase. Don't read the whole repo.

## Stack/paths
- API: services/enrolment-api/app/ (routers/chatbot.py; services/chatbot_service.py, chatbot_validation.py, chatbot_observability.py, multi_submit_service.py, application_service.py)
- Web: services/enrolment-web/src/pages/parent/ (ChatbotPage.tsx, ChatbotSummaryPage.tsx)
- Tests: services/enrolment-api/tests/ (test_chatbot_validation.py, test_parent_chatbot_dataset.py, test_chatbot_observability.py)
- Assets: root 61-case JSONL dataset, dataset guide, CHATBOT_DATASET_COVERAGE.md (39 safe, 19 policy-pending, 3 technical PC059-PC061)
- Python 3.11 per Dockerfile (3.11 may be missing locally; 3.12 exists). Install pytest/langsmith/langchain-core in a separate test venv, not runtime requirements.
- Run: cd services/enrolment-api && python -m pytest --collect-only -q, then python -m pytest -q

## Known bugs (fix in this order, each with an API-turn regression test)
1. CRITICAL: exact no/none/nope is treated as a topic-wide optional skip -> writes None to all missing optionals and advances (chatbot_service.py ~1661-1709). "No" to medical must update only medical, then ask special needs.
2. HIGH: select_child may use required_here/optional_unanswered unbound when current_topic is outside TOPIC_FIELDS (UnboundLocalError); uses raw optional state (~1198-1209). Guard topic, use validated state.
3. HIGH: chat submit command can mark session submitted without verifying a real submitted Application (~1514-1536). ChatbotSummaryPage.tsx (~182-251) submits without updating chat status. Make submission status authoritative.
4. HIGH: multi_submit_service.py:103 reads student_name; chatbot stores student_full_name. Also repeat-submit may duplicate emails (idempotency).
5. MED: list_sessions checks "completed" but submit sets "submitted" (~2109 vs ~1524).
6. MED: school IDs stored without validation at transition (~1468-1497).

## Observability gaps
- Root trace parent_chatbot_request exists only on /respond. start/select_child/resume/summary/school search/switch-to-form have no root.
- Persistence trace reports flush, not commit.
- _langsmith_client caches init failure for process lifetime.
- LLM_MAX_RETRIES unused; langsmith>=0.16.8,<1.0 and LangChain unpinned.
- Need: one synthetic live trace check with canary PII values absent across root/children.

## Evaluation to build (no code exists yet)
- Runner: call real chatbot service/API with fresh isolated DB/session per example, including prior turns + application state. Capture response, validated state, missing fields, topic/status, validation reasons, provider attempts. Never infer persistence from response wording.
- Keep two modes labeled separately: (a) backend compliance with controlled candidates, (b) real-provider extraction quality.
- Import eligible 39 cases to a versioned LangSmith dataset (case ID, category, priority, policy status, source revision). 19 policy cases stay blocked; PC059-PC061 stay mocked infra tests.
- Python evaluators, 0/1: field match, validation decision/reason, persistence delta, invalid-correction preservation, mandatory completion, next action/topic, fallback stage order. Hard gates: invalid persistence, invalid overwrite, mandatory bypass.
- LLM-as-judge only for response relevance, clarity, tone, recovery prompt, unsupported claims. Calibrate on synthetic human-reviewed examples. Never for validation/persistence/access.
- Record code revision, prompt hash, provider/model, dependency versions, dataset version, evaluator version.
- Do not replace existing JSONL/guide/coverage files.

## Output format per phase
End each phase with: files changed, tests run (collected/passed/failed/skipped), what is still unverified. Be brief.Never read API_KEYS_AND_SERVICES.md or any file containing key values.
Test venv: /tmp/enrolment-test-venv only. No --upload, no --confirm-live without explicit user approval.
