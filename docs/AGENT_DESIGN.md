# Parent Chatbot: Agent Design (AGENT_MODE)

Target: `create_agent` (LangGraph runtime) for `/respond` only. LangSmith is for tracing and evals only. Other endpoints stay deterministic.

## 1. Step mapping

| Current step (`chatbot_service.py`) | Agent equivalent |
|---|---|
| Extraction (`_call_llm`, `ChatbotExtraction`) | Model calls the `propose_fields` **tool** |
| Validation/merge (`merge_validated_fields`, `_apply_age_grade_check`) | Inside `propose_fields` (code) |
| Missing-field detection (`_get_missing_fields`) | `get_application_state` **tool** + `@dynamic_prompt` **middleware** that injects topic/missing lists (replaces `_build_system_prompt`) |
| State transition (`_next_topic`, `trace_required_fields`) | `advance_topic` **tool**. Code decides, and `topic_complete` is removed |
| Persistence (`trace_persistence` flush) | Tools write to a staged copy. One `after_agent` **middleware** gate does the flush and commit |
| Fallback OpenAI → Gemini | `ModelFallbackMiddleware` |
| Rule-based fallback | Service wrapper. If the agent raises, run the legacy pipeline turn |
| Conversation memory | Phase 1: rebuild messages from `conversation_history`, with no durable **checkpointer**. Phase 4 (optional): `AsyncPostgresSaver`, `thread_id=session_id`, holding messages only |
| Tone/question rules | **System-prompt rules** |

## 2. Tools

Every tool gets `session` and the staged state through `ToolRuntime` context. The model never passes IDs it could forge. Field args are `Literal[...]` enums built from `ALL_FIELDS`.

| Tool | Args | Returns | Writes? |
|---|---|---|---|
| `get_application_state` | none | topic, validated fields, missing required/optional, pending rejections, age-grade warning | No |
| `propose_fields` | `fields: dict[FieldName, str]`, `evidence: str` | `accepted`, `rejected{field: reason}`, `missing` | Staged only |
| `decline_optional` | `field: OptionalFieldName` (one field) | updated missing list | Staged only (sets one field to None) |
| `advance_topic` | none | `{moved_to}` or `{blocked, missing}` | Staged topic |
| `search_schools` | `board?`, `city?`, `name?` | ≤N active schools (id, name, board, city) | No |
| `select_schools` | `school_ids: list[UUID]` | accepted/rejected IDs | Staged only. IDs are checked against active, not-yet-submitted schools |

No submit, delete or email tool exists.

## 3. Deterministic in code (never left to the model)

- Field validation and normalisation (`_validate_field`, `chatbot_validation.py`), age-grade checks, invalid-correction preservation.
- REQUIRED_FIELDS completeness. `advance_topic` and the review/schools transition check it themselves.
- Evidence check: `evidence` must be a substring of the current user turn, otherwise the field is rejected.
- `decline_optional` handles exactly one field (fixes bug 1). There is no topic-wide skip.
- Persistence gate: only the `after_agent` gate re-validates the staged state against the DB state, writes the diff, then commits once.
- Submission status is set only from a verified `Application` (`_has_verified_submitted_application`).
- The 19 policy-pending rules stay blocked. None are invented.

## 4. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Loops (repeated `propose_fields`/`advance_topic`) | `ModelCallLimitMiddleware(run_limit≈4)`, `ToolCallLimitMiddleware`, LangGraph `recursion_limit`. When a limit is hit: send a safe reply and persist nothing new |
| Hallucinated values | Evidence check, enum field names, code validation. Parent context is never accepted as a student value |
| Unsafe saves / overwrites | Staged writes, a single gate, no tool commits. Rejected corrections never overwrite valid values. Writes are idempotent per turn |
| PII in traces | Reuse `_redact_mapping` on agent runs, plus the canary-PII check |
| Cost and latency | Several model calls per turn instead of one. Cap tokens, record tokens per run in LangSmith, budget-alert in evals |
| Fallback double side effects | The legacy fallback runs only if the agent wrote nothing, which the staged state guarantees |

## 5. Migration order

1. Add a settings flag, `AGENT_MODE=off|shadow|on` (default `off`). The router branches in `process_response`, and the legacy path stays untouched.
2. Pull the validation/merge/transition helpers into pure functions that both paths share. Make no behaviour change, and get the existing tests green.
3. Build the tools and middleware behind the flag. Add unit tests per tool, including bug-1 and bug-6 regressions.
4. `shadow`: the legacy path answers and persists. The agent runs on a copy with writes disabled. LangSmith tags `mode=agent_shadow`.
5. Evals: run the 39 eligible cases in both modes. Hard gates: no invalid persistence, no invalid overwrite, no mandatory bypass, and fallback order preserved. Compare cost and latency.
6. `on` for synthetic/test parents, with automatic fallback to the legacy turn on agent error.
7. Optional durable checkpointer. Remove legacy extraction only after stable evals.
