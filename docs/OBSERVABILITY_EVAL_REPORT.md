# Observability & Eval Report — Parent Chatbot

Scope: only the files/line ranges cited in `docs/_map.md`. Paths are relative to `services/enrolment-api/`. Anything not seen is marked "not implemented" or "not verified".

## 1. Architecture

```mermaid
flowchart LR
  subgraph Runtime
    R[Parent request] --> T[trace_parent_chatbot_operation<br/>parent_chatbot_request]
    T --> C[candidate_field_extraction]
    C --> P[openai_attempt / gemini_attempt]
    P --> L[ChatOpenAI / ChatGoogleGenerativeAI<br/>structured output]
    P -. failure .-> F[provider_attempt_failure → rule_based_fallback]
    L --> V[validation_and_merge → required_field_detection → state_transition]
    V --> D[application_persistence]
  end
  T -. redacting Client .-> LS[(LangSmith project)]
  subgraph Eval
    J[61-case JSONL] --> PD[partition: 39 safe]
    PD --> ER[ChatbotEvalRunner]
    ER --> EV[7 evaluators + 3 gates]
    ER --> JG[LLMResponseJudge opt-in]
    EV --> RP[JSON report]
    PD -. --upload .-> DS[(LangSmith dataset)]
  end
```
Eval runs call the same service code with LangSmith client disabled by default (`evals/runner.py:256,312-313`).

## 2. LangChain usage

LangChain is used only as thin model wrappers. No agents, tools, retrievers, memory classes, LCEL chains or `ChatPromptTemplate` appear in the cited ranges ("not implemented"). No LangChain callbacks are used; tracing is via `@traceable`.

| File | Use |
|---|---|
| `app/services/chatbot_service.py:580-603` | `_call_langchain`: converts dict messages to `SystemMessage`/`HumanMessage`/`AIMessage`, calls `llm.with_structured_output(ChatbotExtraction, method="function_calling").ainvoke()`. |
| `chatbot_service.py:374-384` | `ChatbotExtraction` Pydantic schema (`message`, `extracted_fields`, `topic_complete`). |
| `chatbot_service.py:391-420` | Prompt is a hand-built f-string from session state (parent context, children, collected fields). "Memory" is DB session data, not LangChain memory. |
| `chatbot_service.py:606-635` | `ChatOpenAI` (`LLM_MODEL`) or `ChatGoogleGenerativeAI` (`LLM_FALLBACK_MODEL`); temp 0.3, max 500 tokens, timeout and retries from settings. |
| `app/routers/ai_assist.py:54-86` | Text improvement. Direct `ainvoke` on OpenAI then Gemini. Errors are swallowed with `except: pass` (L66-67, 85-86). |
| `evals/judge.py:195-212` | Judge: `ChatOpenAI`, temperature 0, system prompt plus JSON payload. |

## 3. Observability (LangSmith)

**Enablement.** Settings, not raw env passthrough: `LANGSMITH_TRACING` (default False), `LANGSMITH_API_KEY`, `LANGSMITH_PROJECT` (default `VedaAcademy-Parent-Chatbot`) (`app/config.py:43-45`). Tracing is active only if both flag and key are set (`app/services/chatbot_observability.py:326,403`). Otherwise tracing is explicitly disabled (`:385-393`, `:404`).

**Privacy.** A custom `Client` applies `anonymizer`, `hide_inputs`, `hide_outputs` and `hide_metadata` redaction plus `process_buffered_run_ops=_privacy_filter_run_operations` (`:334-342`). Spans log field names, counts and categories, not values. Model text is logged as `"[REDACTED]"` plus a character count (`:580-585`). Exception text is never recorded (`:712`).

**Failure isolation.** Setup errors are caught and the request proceeds untraced (`:440-443`).

**Run tree** (all `@traceable`, `chatbot_observability.py`):
- `parent_chatbot_request` (chain, L412-421): root. Metadata `component`, `entrypoint`. Output has `final_provider`, `execution_status`, `fallback_depth`, `provider_failures` (L547-557).
- `candidate_field_extraction` (chain, L485).
- `openai_attempt` / `gemini_attempt` (chain, L601). Metadata `provider`, `model`.
- `provider_attempt_failure` (tool, L717), `rule_based_fallback` (chain, L658).
- `contextual_semantic_validation_and_merge` (tool, L748), `missing_required_field_detection` (tool, L796), `chatbot_topic_state_transition` (tool, L835).
- `application_persistence` (tool, L877). Metadata `operation`, `persistence_stage`. Called from `database.py:29`, `application_service.py:31,146-349` and `multi_submit_service.py:19,134`.

**Tags:** none set (not implemented). **Metadata:** `component`, `entrypoint`, `provider`, `model`, `operation`. **Project:** one project from settings (`:367,434`); no per-environment separation in code.

**UI.** Open the LangSmith project `VedaAcademy-Parent-Chatbot` → Runs. Filter by name `parent_chatbot_request`, then expand the tree. Filter metadata `provider` or `entrypoint`. Look at root outputs for `execution_status`/`fallback_depth`. Datasets are under Datasets & Experiments.

**Caveat.** Spans wrap the app's call. The LangChain LLM run itself is auto-traced as a child if the context is active (`_safe_tracing_context`, L355-381). That child's token/cost capture is not verified in cited code.

## 4. Evaluation & scoring

**Dataset.** `VedaAcademy_Parent_Chatbot_Evaluation_Dataset.jsonl`, 61 cases: 39 confirmed-safe, 19 policy-pending (blocked), 3 mocked infra `PC059`–`PC061` (`evals/dataset_loader.py:13-85` per map). Only the 39 are evaluated and uploaded. LangSmith target is `veda-parent-chatbot-confirmed-v1` (map). Import dedupes by `case_id` and stores `dataset_version`, `source_revision` and `dataset_sha256` (`evals/dataset_import.py:139-172`).

**Heuristic evaluators.** These are deterministic and binary (0/1): `field_match`, `validation_decision_reason`, `persistence_delta`, `invalid_correction_preservation`, `mandatory_completion`, `next_action_topic`, `fallback_stage_order` (`evals/evaluators.py:815-823`). Three hard gates are also computed (`:826`). Their names are defined outside the cited ranges.

**Pass threshold.** A case passes only if all gates pass and every metric equals 1 (`:834`). There is no weighted or partial score. Per-metric pass/fail counts, per-category counts, failed cases and run metadata are reported (`:847-920`). Metadata covers `code_revision`, `prompt_hash`, models, dependency versions, `dataset_sha256` and `evaluator_version`.

**LLM-as-judge.** `LLMResponseJudge` uses `ChatOpenAI` at temperature 0 (`evals/judge.py:202-206`). It is opt-in and requires `--confirm-live` (`evals/baseline_run.py:185-186`). The LangSmith wrapper returns key `llm_response_quality`, with `score = overall_score` and a failed-dimensions comment (`judge.py:404-408`). The dimension list and rubric thresholds are outside the cited ranges (not verified).

**Modes.** `ChatbotEvalRunner` has a `backend_compliance` mode (default) and a `real_provider` mode. The latter needs `confirm_live` (`runner.py:264-272`, `baseline_run.py:62-69`).

**Experiments and comparison.** `make_langsmith_evaluators()` (`evaluators.py:923-979`) and the judge wrapper exist for LangSmith `evaluate()`. No `evaluate()` call is visible in the cited ranges. `--upload` in `baseline_run` only imports the dataset, not results (`baseline_run.py:32-43`). Comparison is therefore by diffing local JSON reports (`--output`) using metadata hashes. Experiment comparison in LangSmith is not implemented in the cited code. Regression thresholds are not implemented. The exit code is 1 if any case fails (`baseline_run.py:228`).

## 5. When and where each runs

| Env | What | Trigger |
|---|---|---|
| Dev | `python -m evals.baseline_run` (dry-run default; `--confirm-live`, `--enable-judge`, `--upload`), `python -m evals.runner`, `python -m evals.dataset_import` (`--upload`) | Manual CLI |
| Tests | `python -m pytest tests/ -v`: observability tests with `FakeListChatModel` (`tests/test_chatbot_observability.py:41-95,525-657`), eval/dataset/judge tests (`tests/test_chatbot_evals.py:328-649`) | Manual or CI |
| CI | `.github/workflows/ci.yml`: pytest only, on push/PR to `main` (map). No live evals, no `baseline_run`. | push / pull_request |
| Production | Tracing only if `LANGSMITH_TRACING=true` and a key are set. Default is off. | Each parent chatbot request |

Evals never trace to LangSmith by default (`runner.py:256,312-313`).

## 6. Gaps and risks

- **Untraced paths:** `ai_assist.py` has no `@traceable` or tracing helper in cited code. Errors are silently swallowed (L66-67, 85-86). The rule-based fallback and state transitions are traced only if actually run.
- **Single-project:** dev, test and prod traces share one project name unless the env overrides it.
- **No tags or user/session id:** traces cannot be filtered by session or tenant.
- **Cost/latency:** no explicit token, cost or latency fields are recorded in custom spans. Retries are hidden inside `max_retries` (`chatbot_service.py:619,632`). Judge runs and live evals have no cost cap beyond `--confirm-live`. Latency percentiles are not implemented.
- **Untested/unevaluated:** the 19 policy-pending cases and 3 infra cases are excluded from scoring. CI doesn't run any dataset evals or the `real_provider` mode. The LLM output quality (prompt, wording) is covered only by the optional judge. Live provider-failover behaviour is not verified in CI.
- **Evaluator rigidity:** all-or-nothing scoring hides partial regressions. There is no baseline-vs-candidate diff gate.
- **Telemetry loss:** `run_ops_buffer_size=1` (`chatbot_observability.py:341`) means a synchronous-style flush per op. The latency impact is not measured.

### Top 5 improvements
1. **Add a CI eval gate:** run `baseline_run` in the default mocked mode in CI. Fail on regression versus a committed baseline JSON.
2. **Run LangSmith `evaluate()` experiments:** use the existing `make_langsmith_evaluators()` and judge wrapper against the uploaded dataset, so runs are comparable in the UI.
3. **Add tags and a pseudonymous session id, and per-environment project names** (e.g. `VedaAcademy-Parent-Chatbot-prod`/`-dev`). Add a sampling rate for production.
4. **Instrument `ai_assist.py`** and log swallowed exceptions. Capture token usage, cost and latency on the `openai_attempt`/`gemini_attempt` spans. Add alerts on `fallback_depth > 0`.
5. **Score policy-pending cases once policy is confirmed.** Add a scheduled live `real_provider` run plus judge, with a budget cap, to watch for model drift.
