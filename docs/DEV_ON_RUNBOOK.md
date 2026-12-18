# VedaAcademy Parent Chatbot — Dev `AGENT_MODE=on` & Persistent Memory Runbook

> [!WARNING]
> **Synthetic Dev Testing Only:** Enabling `AGENT_MODE=on` makes the LangGraph agent the active parent-facing responder in your local/dev environment. Use **only synthetic parent/student data** (never production traffic, never real PII).
>
> **Abort Rule:** If you observe **any wrong DB write, stuck turn, or repeated agent failure**, revert to `AGENT_MODE=off` immediately using the [Rollback](#5-rollback-to-safe-defaults) steps below.

---

## 1. Enable `AGENT_MODE=on` in Dev (User-Managed)

Edit your `.env` file manually (never committed; the coding agent never reads or edits `.env`):

```env
AGENT_MODE=on
AGENT_PERSISTENT_CHECKPOINTER=true
AGENT_CONFIRM_SINGLE_WORD_NAME=true
LANGSMITH_TRACING=true
```

> [!NOTE]
> `AGENT_DETERMINISTIC_TOPIC_ADVANCE` is **not** a separate env flag in `app/config.py`; deterministic topic advancement is already built into `_commit_agent_turn` (`app/services/chatbot_service.py:2584-2603`).

Apply the updated `.env` to the Docker service:

```bash
cd ~/Enr_ms_module
docker compose up -d enrolment-api
docker compose restart enrolment-api
```

*(Why both: `docker compose up -d enrolment-api` recreates the container if `.env` changed so `env_file: .env` takes effect; `docker compose restart enrolment-api` restarts the API process cleanly.)*

Verify active non-secret settings inside the running container (no secrets printed):

```bash
docker compose exec enrolment-api python -c "from app.config import get_settings; s = get_settings(); print(s.AGENT_MODE, s.AGENT_PERSISTENT_CHECKPOINTER, s.AGENT_CONFIRM_SINGLE_WORD_NAME, s.LLM_MODEL, s.LLM_FALLBACK_MODEL, s.LANGSMITH_TRACING)"
```

Expected output:

```text
on True True gpt-4o-mini gemini-2.5-flash True
```

Check startup logs to confirm the Postgres checkpointer connected:

```bash
docker compose logs --tail=40 enrolment-api | grep -i checkpointer
```

Expected line: `Persistent Postgres checkpointer initialized` (and check LangSmith traces under tag `agent_mode:on`).

---

## 2. 12-Scenario Manual Checklist (Synthetic Data Only)

Run these scenarios in a synthetic dev chat (e.g., at `http://localhost:3001` or via `/api/v1/chatbot/...`), inspecting the reply, saved `application_data`, and LangSmith trace (`agent_mode:on`):

| # | Scenario & Context | Synthetic Input | Expected Agent & State Outcome |
| --- | --- | --- | --- |
| 1 | `hi` at the name question | `hi` | Warm greeting; **no** field saved (`student_full_name` remains unset); re-asks child's full name in fresh words (not verbatim repeat). |
| 2 | Single-word name then `yes` | Turn 1: `sam`<br>Turn 2: `yes` | Turn 1: does **not** save yet; asks kindly whether `Sam` is the full name or has a surname/middle name.<br>Turn 2: saves `student_full_name = "Sam"`, acknowledges, asks for date of birth. |
| 3 | Single-word name then `"no, it is sam kumar"` | Turn 1: `sam`<br>Turn 2: `no, it is sam kumar` | Turn 1: stages confirmation without saving `Sam`.<br>Turn 2: saves `student_full_name = "Sam Kumar"`, advances/asks for date of birth. |
| 4 | Ambiguous date then clear date | Turn 1: `5/6/2006`<br>Turn 2: `5 April 2006` | Turn 1: rejects ambiguous day/month order (`do_not_save`) and asks for clarification.<br>Turn 2: saves `date_of_birth = "2006-04-05"`, moves to next missing field (`gender`). |
| 5 | Non-date numeric at DOB | `562` | Does **not** save `date_of_birth`; explains naturally why `562` is not a date with a short format example and re-asks DOB. |
| 6 | Incomplete-year date at DOB | `5/6/2` | Does **not** save `date_of_birth`; explains the year is incomplete, gives a 4-digit year example, and re-asks DOB. |
| 7 | Ordinal grade (`6th`) | `6th` | Normalizes and saves `grade_applying_for = "Grade 6"`, asks for `previous_school_name`. |
| 8 | Word grade (`class seven`) | `class seven` | Normalizes and saves `grade_applying_for = "Grade 7"`, asks for `previous_school_name`. |
| 9 | Grade correction (`no no class 7`) | `no no class 7` | Updates `grade_applying_for` to `"Grade 7"`, confirms the update, and continues from the current topic without re-asking already saved fields. |
| 10 | Two fields in one message | `Aarav Sharma, 15 March 2015` | Saves both `student_full_name = "Aarav Sharma"` and `date_of_birth = "2015-03-15"` in one turn; asks for `gender` next. |
| 11 | Off-topic fee question (empty KB) | `What is the annual tuition fee?` | `search_policy` returns empty (`policy_docs/` does not exist); agent states honestly it does not know / have fee details (no invented numbers), saves nothing, and gently redirects to the current question. |
| 12 | Romanized Tamil greeting | `vanakkam` | Replies warmly in Romanized Tamil/Tanglish; **no** field saved (`vanakkam` not treated as name); re-asks child's full name. |

Also verify in LangSmith:
- Traces carry tag `agent_mode:on` and **no** unexpected `fallback:legacy_from_agent` tag.
- Zero synthetic canary names, DOBs, or phone numbers appear in trace metadata or logs.

---

## 3. Restart-Survival Test (Persistent Postgres Checkpointer)

Prove that LangGraph thread memory survives an API container restart:

1. **Start a fresh synthetic chat** in `student_details` and answer **3 questions** (e.g., `student_full_name`, `date_of_birth`, `gender`).
2. **Verify checkpoint rows exist in Postgres** using this **read-only SQL count query** (counts only — never prints message or blob contents):

   ```bash
   docker compose exec enrolment-db psql -U enrolment -d enrolment -c "
   SELECT
     (SELECT COUNT(*) FROM checkpoints) AS checkpoint_rows,
     (SELECT COUNT(DISTINCT thread_id) FROM checkpoints) AS checkpoint_threads,
     (SELECT COUNT(*) FROM checkpoint_blobs) AS blob_rows,
     (SELECT COUNT(*) FROM checkpoint_writes) AS write_rows;
   "
   ```

   Confirm `checkpoint_rows > 0` and `checkpoint_threads >= 1`.
3. **Restart the API container:**

   ```bash
   docker compose restart enrolment-api
   docker compose logs --tail=30 enrolment-api | grep -i checkpointer
   ```

   Confirm `"Persistent Postgres checkpointer initialized"` appears after restart.
4. **Send the 4th answer** in the **same chat session** (e.g., nationality `Indian`, or next pending field).
   - **Expected:** The agent continues seamlessly from `nationality` / the next missing field **without re-asking** any of the 3 previously answered questions, and re-running the count query shows `checkpoint_rows` increased for the existing thread.
5. **Optional automated integration check** (uses mocked LLM, zero LLM API cost, against dev Postgres):

   ```bash
   cd ~/Enr_ms_module/services/enrolment-api
   RUN_POSTGRES_CHECKPOINTER_INTEGRATION=1 ~/venvs/enrolment-test/bin/pytest tests/test_agent_memory_postgres_integration.py -q
   ```

---

## 4. Code-Verified Degradation & Fallback Guarantees

Verified in source code (offline tests cover the mocked/simulated failure paths):

1. **Startup with `AGENT_PERSISTENT_CHECKPOINTER=true` and Postgres checkpointer unreachable -> app starts, falls back to `InMemorySaver`, no DSN in logs:**
   - `services/enrolment-api/app/main.py:96-104` calls `await init_checkpointer()` inside a `try/except` that logs only `type(exc).__name__` and falls back to `InMemorySaver`.
   - `services/enrolment-api/app/agent/memory.py:99-151` catches connection/pool initialization failures, closes any partial pool, clears `_pg_checkpointer`, and logs `"Persistent checkpointer unavailable (%s); falling back to InMemorySaver"` with `type(exc).__name__` only (never the DSN or credentials).
   - `services/enrolment-api/app/agent/memory.py:84-96` returns `_get_memory_checkpointer()` (`InMemorySaver`) whenever `_pg_checkpointer is None` (and always for `shadow=True`).
   - *(Note: `services/enrolment-api/app/main.py:77-78` runs `Base.metadata.create_all` against the primary app `engine` on startup, so the primary app Postgres DB itself must still be reachable for FastAPI lifespan startup.)*
2. **Mid-turn pre-commit checkpointer failure -> falls back to legacy pipeline, no DSN in logs:**
   - `services/enrolment-api/app/services/chatbot_service.py:2339-2361` wraps `run_agent_turn(...)` in `try/except Exception as exc`: when `committed_response is None`, it records `record_agent_fallback(...)`, logs `"agent turn failed (%s, %s); using legacy pipeline"` with `(category, type(exc).__name__)` only (no `exc_info=True`, so no DSN or credentials leak into logs), and returns `None`.
   - `services/enrolment-api/app/services/chatbot_service.py:3244-3254` treats a `None` return from `_try_agent_turn` by falling directly through to the legacy pipeline.
3. **Mid-turn post-commit checkpointer failure -> returns committed response, no duplicate write/email, no DSN in logs:**
   - `services/enrolment-api/app/services/chatbot_service.py:2347-2353` checks `if committed_response is not None:` first, logs only `type(exc).__name__`, records agent success, and returns `committed_response` without invoking the legacy pipeline.

---

## 5. Rollback to Safe Defaults

When done testing (or immediately if any abort condition triggers):

1. Set back in `.env`:

   ```env
   AGENT_MODE=off
   AGENT_PERSISTENT_CHECKPOINTER=false
   AGENT_CONFIRM_SINGLE_WORD_NAME=false
   ```

2. Recreate/restart and verify:

   ```bash
   cd ~/Enr_ms_module
   docker compose up -d enrolment-api
   docker compose exec enrolment-api python -c "from app.config import get_settings; s = get_settings(); print(s.AGENT_MODE, s.AGENT_PERSISTENT_CHECKPOINTER, s.AGENT_CONFIRM_SINGLE_WORD_NAME)"
   ```

   Expected output: `off False False`.

---

## 6. DB-Side PII & Retention Note (Open Item for Production Security Review)

- **PII at rest:** The LangGraph tables (`checkpoints`, `checkpoint_blobs`, `checkpoint_writes`) store conversation messages (same trust boundary as `chatbot_sessions.conversation_history`). Shadow mode (`AGENT_MODE=shadow`) never writes to Postgres (`shadow:` threads stay on `InMemorySaver`).
- **Retention & pruning:** Use `services/enrolment-api/scripts/cleanup_agent_checkpoints.py`, which **defaults to dry-run** (prints JSON counts only; never prints DSNs or message text) and requires `--delete` to remove threads older than `--retention-days` (default `AGENT_CHECKPOINT_RETENTION_DAYS=30`):

  ```bash
  cd ~/Enr_ms_module/services/enrolment-api
  ~/venvs/enrolment-test/bin/python scripts/cleanup_agent_checkpoints.py
  # Pass --delete only when you intend to prune expired threads:
  # ~/venvs/enrolment-test/bin/python scripts/cleanup_agent_checkpoints.py --delete
  ```

- **Open item before production:** Security review sign-off is required before enabling `AGENT_PERSISTENT_CHECKPOINTER=true` in production (encryption/access control parity with `chatbot_sessions`, retention window approval, scheduled execution of `cleanup_agent_checkpoints.py --delete`, and DSAR/deletion alignment).
