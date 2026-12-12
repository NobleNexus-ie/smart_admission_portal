# LangChain & LangSmith Map

| file | role | LangChain/LangSmith APIs used | line refs |
|---|---|---|---|
| `services/enrolment-api/requirements.txt` | config | `langchain-core==1.9.3`, `langchain-openai==1.8.8`, `langchain-google-genai==3.2.0`, `langsmith==0.16.10` | L18-L21 |
| `services/enrolment-api/app/config.py` | config | `LANGSMITH_TRACING`, `LANGSMITH_API_KEY`, `LANGSMITH_PROJECT` | L43-L45 |
| `services/enrolment-api/app/services/chatbot_service.py` | chain/prompt | `ChatOpenAI`, `ChatGoogleGenerativeAI`, `.with_structured_output(ChatbotExtraction)`, `SystemMessage`/`HumanMessage`/`AIMessage`, `.ainvoke()`, `trace_*` calls | L32-L38, L374-L420, L580-L635 |
| `services/enrolment-api/app/services/chatbot_observability.py` | tracing | `langsmith.Client` (redaction/privacy filters), `tracing_context`, `@traceable` (8 span types incl. `parent_chatbot_request`, `candidate_field_extraction`, `application_persistence`) | L323-L445, L477-L928 |
| `services/enrolment-api/app/routers/ai_assist.py` | chain/prompt | `ChatOpenAI`, `ChatGoogleGenerativeAI`, `.ainvoke()` | L54-L86 |
| `services/enrolment-api/app/database.py` | tracing | `trace_commit` (from `chatbot_observability`) | L29 |
| `services/enrolment-api/app/services/application_service.py` | tracing | `trace_persistence` | L31, L146-L349 |
| `services/enrolment-api/app/services/multi_submit_service.py` | tracing | `trace_persistence` | L19, L134 |
| `services/enrolment-api/evals/dataset_loader.py` | eval | Tracks `langchain-*`/`langsmith` versions; partitions 61-case JSONL (39 safe / 19 blocked / 3 infra) | L13-L85 |
| `services/enrolment-api/evals/dataset_import.py` | eval | `langsmith.Client`, `has_dataset`, `read_dataset`, `create_dataset`, `list_examples`, `create_examples` | L125-L173, L185-L268 |
| `services/enrolment-api/evals/runner.py` | eval | `ChatbotEvalRunner`; disables `chatbot_observability._langsmith_client` by default (`disable_langsmith_tracing=True`) | L255-L315, L491-L500 |
| `services/enrolment-api/evals/evaluators.py` | eval | 7 deterministic evaluators + 3 hard gates; `make_langsmith_evaluators()` for LangSmith `evaluate()` | L814-L979 |
| `services/enrolment-api/evals/judge.py` | eval | `ChatOpenAI`, `SystemMessage`, `HumanMessage`, `.ainvoke()`, `make_langsmith_judge_evaluator()` | L195-L212, L364-L410 |
| `services/enrolment-api/evals/baseline_run.py` | eval | Orchestrates `ChatbotEvalRunner`, `evaluate_case_result`, `LLMResponseJudge`, optional LangSmith `--upload` | L32-L100, L179-L232 |
| `services/enrolment-api/tests/test_chatbot_observability.py` | tracing | `FakeListChatModel`, `HumanMessage`, `Client`, `traceable`, `tracing_context`, `get_tracing_context` | L41-L95, L525-L657 |
| `services/enrolment-api/tests/test_chatbot_evals.py` | eval | Unit/integration tests for `dataset_loader`, `dataset_import`, `runner`, `evaluators` | L328-L649 |
| `services/enrolment-api/tests/test_chatbot_judge_and_baseline.py` | eval | Tests for `LLMResponseJudge` and `baseline_run` | — |
| `services/enrolment-api/tests/test_parent_chatbot_dataset.py` | eval | Schema/partition tests for `VedaAcademy_Parent_Chatbot_Evaluation_Dataset.jsonl` | — |

## Tracing Env Vars
- `LANGSMITH_TRACING` (`bool`, default `False` in `app/config.py`)
- `LANGSMITH_API_KEY` (`str`, default `""`, also read via `os.environ` in `evals/dataset_import.py`)
- `LANGSMITH_PROJECT` (`str`, default `"VedaAcademy-Parent-Chatbot"`)

## Datasets & Evaluators
- **Raw dataset:** `VedaAcademy_Parent_Chatbot_Evaluation_Dataset.jsonl` (61 cases: 39 confirmed-safe, 19 policy-pending blocked, 3 mocked infra fixtures `PC059`–`PC061`).
- **Dataset loader & LangSmith importer:** `services/enrolment-api/evals/dataset_loader.py` & `dataset_import.py` (default target: `veda-parent-chatbot-confirmed-v1`).
- **Evaluators & Judge:** `services/enrolment-api/evals/evaluators.py` (7 binary metrics, 3 hard gates, `make_langsmith_evaluators()`) and `services/enrolment-api/evals/judge.py` (`LLMResponseJudge`, `make_langsmith_judge_evaluator()`).

## Eval Triggers
- **Manual CLI:** `python -m evals.baseline_run` (dry-run default; `--confirm-live` for real LLM/judge, `--upload` for LangSmith), `python -m evals.runner`, `python -m evals.dataset_import` (`--dry-run` default; `--upload` explicit).
- **Pytest:** `cd services/enrolment-api && python -m pytest tests/ -v` (runs mocked/offline eval & observability tests).
- **CI (`.github/workflows/ci.yml`):** Triggers `python -m pytest tests/ -v --tb=short` on `push`/`pull_request` to `main` (does not run live evals or `evals.baseline_run`).
