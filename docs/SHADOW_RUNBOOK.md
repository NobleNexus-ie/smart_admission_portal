# VedaAcademy Parent Chatbot — Shadow Mode Runbook

> [!WARNING]
> **Synthetic Dev Testing Only:** Shadow mode (`AGENT_MODE=shadow`) runs the full LangGraph agent **in addition to** the legacy chatbot pipeline on every eligible turn. This adds **agent LLM latency and token cost** to every turn and is intended strictly for local/dev testing with **synthetic** conversations (never production traffic, never real parent or student data).

---

## 1. Enabling & Disabling Shadow Mode (User-Managed)

Edit your own `.env` file manually (the coding agent never reads or edits `.env`):

```env
AGENT_MODE=shadow
LANGSMITH_TRACING=true
```

When finished testing, revert to the safe default:

```env
AGENT_MODE=off
```

Verify that your settings are active without printing secrets:

```bash
cd services/enrolment-api
~/venvs/enrolment-test/bin/python -c "from app.config import get_settings; s = get_settings(); print(s.AGENT_MODE, s.LLM_MODEL, s.LLM_FALLBACK_MODEL, s.LANGSMITH_TRACING)"
```

Expected in shadow mode: `shadow gpt-4o-mini gemini-2.5-flash True` (assuming `LANGSMITH_API_KEY`, `OPENAI_API_KEY`, and `GOOGLE_API_KEY` are configured).

### Safety Guarantees in Shadow Mode
- The agent runs with `commit_gate=None` on a copy of the session fields and uses an isolated checkpointer thread prefix (`shadow:`).
- `_try_agent_turn` always returns `None` in shadow mode, so the **legacy pipeline** generates the parent-visible reply and owns all database writes.
- Trace metadata records only allowlisted tool names, field names, topic names, booleans, counts, and failure categories — never field values or user text.
- If an AI provider fails in the agent with an outage-type error (`timeout`, `rate_limit`, `network`, `authentication`, `model_not_found`, `configuration`), the legacy pipeline skips retrying that same provider within the same turn (`malformed_response` and `unexpected` are still retried normally).

---

## 2. LangSmith Filters

Use these filters in your LangSmith project (`VedaAcademy-Parent-Chatbot` by default):

- **All shadow turns:**
  - Tag filter: `agent_mode:shadow`
- **Shadow turns where the agent threw/errored:**
  - Tag `agent_mode:shadow` + Metadata `shadow_agent_failed = true`
- **Shadow turns where agent vs legacy disagreed on topic or changed fields:**
  - Tag `agent_mode:shadow` + Metadata `shadow_topic_match = false` or `shadow_fields_match = false`
- **Shadow turns that hit the tool/model call cap (8 tools):**
  - Tag `agent_mode:shadow` + Metadata `shadow_limit_hit = true`
- **Production/active `AGENT_MODE=on` agent fallbacks to legacy (for later phases):**
  - Tag `fallback:legacy_from_agent` (note: shadow runs intentionally do **not** emit `fallback:legacy_from_agent`; they record `shadow_agent_failed=true` metadata instead).

---

## 3. Metadata Fields to Inspect & Compare

On each root `parent_chatbot_request` trace (under `extra.metadata`):

| Metadata Key | Type | Meaning |
| --- | --- | --- |
| `shadow_tool_names` | `list[str]` | Ordered list of agent tool names called in the turn (`get_application_state`, `propose_fields`, `decline_optional`, `advance_topic`, `search_schools`, `select_schools`, `search_policy`). |
| `shadow_tool_call_count` | `int` | Count of successfully executed tool calls in the turn. |
| `shadow_limit_hit` | `bool` | Whether the agent hit the tool/model call cap and rolled back staged changes. |
| `shadow_changed_fields` | `list[str]` | Sorted field **names** the agent staged differently from before the turn (never values). |
| `shadow_legacy_changed_fields` | `list[str]` | Sorted field **names** the legacy pipeline changed in the same turn. |
| `shadow_fields_match` | `bool` | `true` when `shadow_changed_fields == shadow_legacy_changed_fields`. |
| `shadow_agent_topic` | `str` | Topic the agent ended on. |
| `shadow_legacy_topic` | `str` | Topic the legacy pipeline ended on. |
| `shadow_topic_match` | `bool` | `true` when `shadow_agent_topic == shadow_legacy_topic`. |
| `shadow_reply_produced` | `bool` | `true` when the agent produced a non-empty reply without hitting a call limit. |
| `shadow_agent_failed` | `bool` | Present (`true`) only when the agent raised an exception in shadow mode. |
| `agent_failure_category` | `str` | Safe failure category (`timeout`, `rate_limit`, `network`, `authentication`, `model_not_found`, `configuration`, `malformed_response`, `unexpected`). |

Also inspect child spans under `parent_admissions_agent` for LLM `token_usage`, `finish_reason`, `latency_ms`, and verify no synthetic canary PII appears anywhere.

---

## 4. What "Good" Looks Like Before Phase 2

Run 10–20 diverse synthetic multi-turn parent conversations across `student_details`, `academic_history`, `additional_info`, and `review` (happy path, multi-field turns, invalid DOB/phone/gender corrections, optional field declines, school queries, policy questions). Before moving to Phase 2:

1. **Zero PII leaks:** Search LangSmith traces for your synthetic canary names, DOBs, and phone numbers — zero matches.
2. **Low failure / limit-hit rate:** `shadow_agent_failed` is absent/false on normal turns and `shadow_limit_hit` is `false` (typical `shadow_tool_call_count` is `1–4` per turn).
3. **High reply reliability:** `shadow_reply_produced` is `true` on every non-failing turn.
4. **High state agreement:** `shadow_fields_match` and `shadow_topic_match` are `true` on standard turns; any mismatches are explainable (e.g., an agent behavior gap to address in Phase 2+ such as missing `policy_docs/` or deterministic pre-agent shortcuts).
5. **Reasonable latency & tokens:** Root `latency_ms` and child LLM `token_usage` are within acceptable bounds, and if OpenAI was intentionally tested failing, `provider:google` succeeds without retrying OpenAI twice in the same turn.
