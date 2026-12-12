# VedaAcademy Enrolment Module

## LangChain Reliability, LangSmith Observability, Tracing and Evaluation --- Implementation Plan

**Prepared:** 26 November 2026\
**Scope:** Parent Portal chatbot and Staff Portal AI Assist\
**Purpose:** Translate the manager's AI-agent review into a
code-grounded implementation plan for the existing FastAPI, Pydantic,
PostgreSQL and LangChain application.

------------------------------------------------------------------------

## 1. Source of truth and scope

### 1.1 Manager review notes captured in the shared meeting screenshots

The review notes are from the **"Veda updates"** meeting with
Devakrishnan R, dated **25 November 2026** (16 minutes). The review
identifies:

-   Two AI contexts:
    -   **Staff Portal:** improve email/message text sent to parents,
        including rejection messages and information requests.
    -   **Parent Portal:** chatbot that collects application data.
-   Existing technology stack: **FastAPI, Pydantic, PostgreSQL and
    LangChain**.
-   Required LLM fallback order:
    1.  Primary: **OpenAI**
    2.  Secondary: **Google Gemini**
    3.  Final: **rule-based hardcoded text**
-   Core problem: **lack of observability** and failure to handle
    invalid user input.
-   Examples explicitly mentioned:
    -   `31st February` supplied as a date.
    -   `mixed` supplied as a gender value.
-   Root cause stated in the review: development concentrated on the
    happy path without first understanding LangChain's core principles.
-   Required solution: integrate **LangSmith**, described in the review
    as the LangChain observability tool, to:
    -   monitor agent performance in real time;
    -   rank/assess response accuracy;
    -   diagnose failures; and
    -   guide users back on track.
-   Developer next steps:
    -   study LangChain and LangSmith core principles;
    -   redesign the AI agent to handle invalid inputs and integrate
        LangSmith observability;
    -   prepare for a follow-up review the following week.

The same notes mention that UI wiring issues and a NeonDB utilisation
bug were fixed, while multi-region database work was only partially
complete and migration was a Phase 2 task. Those are recorded as meeting
updates, **not as part of this AI observability implementation**.

### 1.2 What this plan does and does not assume

This plan treats the meeting notes above as the manager's requirements.
It does not claim that the manager explicitly requested LangGraph, a
vector database, RAG, a new agent framework, or a complete rewrite. None
of those appears in the review notes.

The separate **VedaAcademy Agentic AI Engineering Handoff** contains
additional enrolment-product requirements (profile/context loading,
school discovery, interactive cards, multi-school submission, documents,
and so on). Those are valid product requirements but are not silently
treated as additional LangSmith requirements in this document.

### 1.3 Evidence available for the code audit

The implementation observations below are based on: - the `config.py`
content shared from the current local checkout; - the
`chatbot_service.py` content shared from the current local checkout; -
the uploaded `Enr_ms_module.zip` snapshot, including its `ai_assist.py`,
`requirements.txt`, and earlier chatbot implementation.

**Important version caveat:** the uploaded ZIP and the later local
source excerpts are not identical. For example, the ZIP's Staff AI
Assist uses Anthropic as its second provider, while the later local
configuration and the user's described intended implementation use
Google Gemini. Therefore, verify the live checked-out `ai_assist.py` and
`requirements.txt` before editing them. Do not copy an older ZIP file
over the current working file.

------------------------------------------------------------------------

## 2. Executive implementation decision

Keep the existing application architecture and improve it incrementally:

``` text
Parent Portal request
        |
        v
FastAPI chatbot route
        |
        v
ChatbotService
        |
        +--> Build prompt + conversation context
        |
        +--> LangChain structured extraction (Pydantic schema)
        |
        +--> Deterministic Python validation
        |
        +--> Accept valid fields / reject invalid fields
        |
        +--> Ask a targeted correction question when needed
        |
        v
Persist only validated application data
        |
        v
Response to Parent Portal

Staff Portal request
        |
        v
FastAPI AI Assist route
        |
        v
Validate request schema
        |
        v
OpenAI -> Gemini -> deterministic rule-based fallback
        |
        v
Return improved draft + provider/fallback metadata
```

LangSmith sits alongside the AI execution path and records the runs,
model calls, failures, latency and evaluation feedback. It must not
become the source of truth for application data or validation.

**Core separation of responsibilities:**

  -----------------------------------------------------------------------
  Responsibility                      Owner
  ----------------------------------- -----------------------------------
  Understand natural-language input   LangChain + selected LLM
  and extract candidate fields        

  Validate dates, gender, phone,      Deterministic
  grade and business rules            Python/Pydantic/backend logic

  Decide whether a required field is  Backend business logic
  complete                            

  Persist application data            Existing service/database layer

  Decide whether the response was     Evaluation dataset, code
  accurate/helpful                    evaluators, LLM judge and human
                                      review

  Record execution traces and         LangSmith
  diagnose failures                   

  Authorise and submit an application Existing authenticated backend and
                                      explicit parent confirmation
  -----------------------------------------------------------------------

Do not let the LLM decide that an invalid value is valid, mark a
required field complete by itself, or submit an application.

------------------------------------------------------------------------

## 3. Current implementation audit --- what exists and what is missing

### 3.1 Parent Portal chatbot

The later `chatbot_service.py` source shared from the local project
already contains meaningful LangChain and validation work:

  ----------------------------------------------------------------------------------------------------------
  Area                    Observed current implementation                            Gap relative to manager
                                                                                     review
  ----------------------- ---------------------------------------------------------- -----------------------
  LangChain model call    `_call_llm()` calls `_call_langchain()`;                   Add reliable tracing
                          `_call_langchain()` uses LangChain messages and            and explicit
                          `ainvoke()`                                                provider-attempt
                                                                                     observability

  Structured output       `ChatbotExtraction` Pydantic model contains `message`,     Add schema/parse
                          `extracted_fields`, and `topic_complete`;                  failure tests and
                          `with_structured_output(..., method="function_calling")`   measure extraction
                          is used                                                    correctness

  Provider selection      `_get_langchain_llm()` selects OpenAI when                 This is selection by
                          `OPENAI_API_KEY` exists; otherwise Google Gemini when      key presence, not
                          `GOOGLE_API_KEY` exists                                    sequential failover
                                                                                     after a provider call
                                                                                     fails

  Provider failure        `_call_llm()` catches an exception and returns             If OpenAI is configured
                          `_fallback_response()`                                     but its request fails,
                                                                                     the current path goes
                                                                                     to rule-based fallback;
                                                                                     it does not then try
                                                                                     Gemini

  Field validation        `_validate_field()` validates gender, grade, DOB, phone,   Validate all fields
                          board and selected text fields                             consistently and test
                                                                                     invalid corrections,
                                                                                     ambiguous dates and
                                                                                     edge cases

  Invalid feedback        `_rejection_message()` produces user-facing rejection      Existing valid values
                          messages; `rejected_fields` is built during processing     can mask an invalid
                                                                                     correction: invalid
                                                                                     values are added to
                                                                                     `rejected_fields` only
                                                                                     when there is no
                                                                                     existing value for that
                                                                                     key

  Rule-based extraction   Additional regex/rule-based extraction supplements LLM     Keep it narrow,
                          extraction                                                 deterministic and
                                                                                     tested; it must not
                                                                                     override a rejected
                                                                                     value

  Persistence             Validated values are written into `application_data`       Confirm no invalid
                                                                                     candidate reaches
                                                                                     persistence through any
                                                                                     path

  Observability           No LangSmith integration was found in the inspected        Add tracing, tags,
                          chatbot source                                             metadata, latency/error
                                                                                     capture and evaluation
  ----------------------------------------------------------------------------------------------------------

**Specific invalid-correction issue to fix:** the current extraction
loop effectively does this:

``` python
validated = _validate_field(key, str(value), raw_input=message)
if validated is not None:
    app_data[key] = validated
else:
    if not app_data.get(key):
        rejected_fields[key] = str(value)
```

If the parent already has a valid gender/date and then tries to correct
it with an invalid value, the invalid correction may not be reported
because `app_data[key]` already exists. The old valid value should
remain unchanged, but the parent must still be told that the attempted
correction was rejected and asked for a valid replacement.

### 3.2 Staff Portal AI Assist

The uploaded ZIP's `services/enrolment-api/app/routers/ai_assist.py`
shows:

-   `ImproveTextRequest` validates text length (`1..5000`) and context
    length.
-   The supported prompt contexts are `info_request`, `rejection`, and
    `general`.
-   It attempts OpenAI first.
-   In that ZIP snapshot it attempts Anthropic second, then
    `_rule_based_improve()`.
-   Provider exceptions are swallowed with `except Exception: pass`.
-   It returns `improved_text` and `used_ai`.
-   No LangSmith tracing or useful provider-failure logging was present
    in that ZIP version.

The manager's review explicitly requires **Google Gemini** as the second
provider, not Anthropic. The later local configuration shared by the
user has `GOOGLE_API_KEY` and `LLM_FALLBACK_MODEL="gemini-2.5-flash"`.
Reconcile the actual current `ai_assist.py` with that configuration and
make the manager's OpenAI -\> Gemini -\> rule-based sequence consistent
in both AI contexts.

**Staff-specific quality rule:** text improvement must preserve the
original meaning. It may improve grammar, clarity, warmth and
professionalism; it must not invent admission decisions, deadlines,
fees, missing documents, policy details or reasons that were not in the
staff member's input.

### 3.3 Configuration and dependencies

The current `config.py` shared by the user has: - `OPENAI_API_KEY` -
`GOOGLE_API_KEY` - `LLM_MODEL` - `LLM_FALLBACK_MODEL` - `LLM_TIMEOUT` -
`LLM_MAX_RETRIES`

It uses Pydantic Settings with `.env` as its env file. No LangSmith
settings were shown in that file.

The uploaded ZIP's `requirements.txt` includes LangChain Core and
provider packages but does not explicitly list `langsmith`; the ZIP
snapshot's provider packages also differ from the later Gemini
configuration. Verify the live `requirements.txt` and installed
environment before changing dependencies.

**Important environment detail:** Pydantic Settings reading values from
`.env` does not, by itself, guarantee that those values are exported
into `os.environ` for every third-party SDK. Confirm that the
process/container running FastAPI actually receives `LANGSMITH_TRACING`,
`LANGSMITH_API_KEY`, and the project name. Check the Docker Compose
`env_file` / `environment` configuration or deliberately initialise the
tracing configuration at application startup. Do not assume that adding
a line to `.env` alone proves tracing is active.

------------------------------------------------------------------------

## 4. Workstream A --- invalid-input handling and recovery

This is the first functional priority because the manager specifically
called out invalid input such as `31st February` and `mixed`.

### 4.1 Required processing sequence

For every parent message:

1.  Receive and authenticate the request through the existing FastAPI
    route.
2.  Load the current conversation topic, prior valid application data
    and relevant parent/child context.
3.  Build the LangChain messages using the existing prompt and
    conversation history.
4.  Ask the configured LLM for structured candidate extraction using
    `ChatbotExtraction`.
5.  Treat all LLM-extracted values as **untrusted candidates**, not
    accepted data.
6.  Run deterministic validation on every candidate field.
7.  Apply the outcome:
    -   **Valid candidate:** normalise it and update the application
        data.
    -   **Invalid candidate with no prior value:** do not save it;
        explain the problem and ask for a corrected value.
    -   **Invalid correction when a prior valid value exists:** retain
        the prior valid value, record the attempted correction as
        rejected for this turn, explain that the correction was not
        accepted, and ask for a valid replacement.
    -   **Ambiguous candidate:** do not guess; ask a focused
        clarification question.
8.  Recompute missing required fields and topic completion from
    validated backend state only.
9.  Persist only accepted values and the appropriate conversation
    history.
10. Return a response that tells the parent exactly what is still
    needed.

The LLM's `topic_complete` value must not override backend validation.
Compute topic completion from the validated fields and the current
topic's required-field rules.

### 4.2 Date of birth

The manager's explicit example is `31st February`.

Required behaviour: - Reject impossible calendar dates (e.g. 31
February, 30 February, 29 February in a non-leap year). - Reject future
dates. - Preserve the current minimum-age rule only if it is a confirmed
product/business requirement. The inspected local validator currently
rejects a child younger than two years; confirm that rule with the
product owner before treating it as permanent. - Accept only supported,
unambiguous formats or ask for clarification. - Do not silently
reinterpret an ambiguous date such as `04/05/2015` if the intended
day/month order is unclear. - Do not accept an approximate age as an
exact date of birth. - If natural-language parsing is used, validate the
parsed calendar date again in Python. The LLM must never be the final
date validator.

Examples:

  -----------------------------------------------------------------------
  Input                               Expected handling
  ----------------------------------- -----------------------------------
  `31st February 2015`                Reject; ask for the correct date

  `29/02/2016`                        Valid calendar date; then apply the
                                      age/business rule

  `29/02/2015`                        Reject; not a leap-year date

  A future date                       Reject

  `04/05/2015` where locale order is  Ask whether this means 4 May or 5
  not known                           April

  `He is five`                        Do not invent a DOB; ask for exact
                                      DOB
  -----------------------------------------------------------------------

### 4.3 Gender

The inspected validator currently accepts `Male`, `Female`, and `Other`,
and rejects values outside that set.

Required behaviour: - `mixed` must be rejected, not mapped to a valid
category. - Ask a short, respectful correction question using the
product's accepted options. - Do not infer gender from a name. - If the
product allows inference from explicit relationship terms such as "my
son" or "my daughter", test that extraction separately and still
validate the result. - If a previous valid value exists and the parent
enters `mixed` as a correction, preserve the previous valid value but
explicitly say the new correction was not accepted.

### 4.4 Other fields and correction handling

Apply the same pattern to: - grade; - emergency contact phone; -
previous board; - nationality; - any other field with a defined allowed
format or business rule.

For every field: - define normalisation separately from validation; -
return a clear validation result (valid/invalid/ambiguous plus a safe
reason); - never let a regex fallback write a value after the validation
layer rejected it; - never silently skip a failed correction; - do not
clear a previously valid value unless a valid replacement is accepted; -
preserve the raw user message only where required for the current turn,
and do not expose it unnecessarily in logs.

### 4.5 Suggested validation design

Keep validation deterministic and independent from LangSmith. A small
result object is preferable to relying only on `None`, because it can
distinguish invalid from ambiguous:

``` python
class FieldValidationResult(BaseModel):
    valid: bool
    normalized_value: str | None = None
    reason_code: str | None = None
    clarification_required: bool = False
```

The exact implementation should fit the existing service rather than
forcing a large refactor. The key requirement is that every extracted
candidate passes through the same validation boundary before
persistence.

### 4.6 User recovery message contract

A good recovery response should: - name the field in plain language; -
state why the supplied value cannot be accepted; - ask one targeted
correction question; - not blame the user; - not claim that the invalid
value was saved; - not advance the topic until the required field is
valid.

Example for DOB:

> "That date doesn't appear to be a valid calendar date. Could you check
> the day and month and enter the date of birth again, for example
> DD/MM/YYYY?"

Example for gender:

> "I couldn't use 'mixed' as a gender value. Please choose Male, Female,
> or Other."

Do not hardcode these exact English strings if the application later
supports localisation; centralise messages by reason code.

------------------------------------------------------------------------

## 5. Workstream B --- implement the required provider fallback correctly

The manager's required order is the same for the two AI contexts:

1.  OpenAI
2.  Google Gemini
3.  Rule-based fallback

The important distinction is **sequential failover**, not merely
selecting one provider based on which API key exists.

### 5.1 Required behaviour

-   If OpenAI is configured, try OpenAI first.
-   If the OpenAI request fails due to a recoverable
    provider/network/rate-limit/timeout/structured-output error, record
    the failure and try Gemini if configured.
-   If Gemini succeeds, use its result.
-   If Gemini is unavailable or fails, use the existing deterministic
    rule-based fallback.
-   If no LLM key is configured, go directly to the rule-based fallback.
-   If a provider returns malformed or schema-invalid output, treat that
    attempt as failed and follow the fallback sequence.
-   Do not retry indefinitely. Respect the configured timeout and retry
    budget.
-   Do not swallow all exceptions silently. Log a safe error category
    and record the attempt in the trace.
-   Do not expose API keys, raw exception payloads, or provider secrets
    to the frontend.

### 5.2 Do not make the fallback more complex than needed

Create or reuse one provider orchestration helper so Parent Chatbot and
Staff AI Assist follow the same policy, while allowing each workflow to
keep its own prompt/schema and fallback implementation.

Do not force identical fallback output: - Parent chatbot fallback must
return the expected structured extraction shape and must still pass
deterministic validation. - Staff AI Assist fallback must improve text
conservatively and preserve the original meaning.

The rule-based fallback is a resilience path, not an accuracy-equivalent
substitute for an LLM. Record when it was used so it can be measured.

### 5.3 Trace each provider attempt

For each request, the trace should make it possible to see: - selected
workflow (parent chatbot or staff AI assist); - provider attempt
order; - provider/model name; - attempt success/failure; - safe error
category (timeout, rate limit, authentication, provider unavailable,
parse/schema failure, unknown); - duration per attempt; - final selected
provider or rule-based fallback; - whether the final result passed
validation.

Never include API key values in trace inputs, outputs, metadata or tags.

------------------------------------------------------------------------

## 6. Workstream C --- LangSmith observability and tracing

### 6.1 What LangSmith should provide in this application

LangSmith is the observability and evaluation layer. It should help
answer:

-   What did the Parent Chatbot receive and what structured result did
    the model produce?
-   Which provider/model handled the request?
-   Did OpenAI fail and Gemini succeed, or did the request reach
    rule-based fallback?
-   How long did each model call and the complete request take?
-   Did the extracted fields pass validation?
-   Which field was rejected and what safe reason code was recorded?
-   Did the agent ask a useful correction question?
-   Did the Staff AI Assist preserve the original meaning?
-   Which prompt/model/code version produced a regression?

LangSmith does not automatically guarantee correct responses. Tracing
records what happened; evaluators and tests assess whether it was
correct.

### 6.2 API key and environment configuration

The user has already generated a LangSmith API key with tracing-only
permissions. Keep it server-side.

Add the following to the backend runtime environment file or secret
configuration:

``` env
LANGSMITH_TRACING=true
LANGSMITH_API_KEY=<your-tracing-only-key>
LANGSMITH_PROJECT=VedaAcademy-Enrolment
```

Do not paste the key into source code, React/Vite variables, Git
commits, screenshots, logs or chat messages.

Before relying on this configuration: 1. Confirm `.env` is ignored by
Git. 2. Confirm the FastAPI process/container actually receives these
variables. 3. Confirm the installed LangChain/LangSmith versions are
compatible. 4. Restart the backend after changing environment variables.
5. Generate one safe test request and verify a run appears in LangSmith.

### 6.3 Separate Parent and Staff projects

Use separate LangSmith tracing projects so the two workflows can be
inspected independently:

-   `VedaAcademy-Parent-Chatbot`
-   `VedaAcademy-Staff-AI-Assist`

A single process-level `LANGSMITH_PROJECT` setting normally supplies a
default project. For two workflows, set the project at the
workflow/request tracing context or callback level using the API
supported by the installed LangSmith version. Do not mutate global
environment variables per request in a concurrent FastAPI server; that
can send another user's trace to the wrong project.

Add safe tags/metadata such as:

``` text
portal=parent | staff
workflow=chatbot | improve_text
provider=openai | gemini | rule_based
fallback_used=true | false
validation_status=passed | rejected | ambiguous
prompt_version=<version>
schema_version=<version>
environment=local | staging | production
```

Metadata must not contain parent names, student names, dates of birth,
phone numbers, ID proof, raw message content, authentication tokens, or
database credentials.

### 6.4 Trace meaningful application stages

Automatic LangChain tracing should capture model calls when tracing is
correctly enabled. Add application-level spans for important non-model
logic so the trace explains the complete request.

Recommended spans:

**Parent Chatbot** 1. `parent_chat_request` 2.
`load_conversation_context` 3. `build_chat_prompt` 4.
`provider_attempt_openai` 5. `provider_attempt_gemini` 6.
`rule_based_fallback` (only when used) 7. `validate_extracted_fields` 8.
`build_recovery_response` 9. `persist_validated_application_data`

**Staff AI Assist** 1. `staff_improve_text_request` 2.
`validate_improve_text_request` 3. `provider_attempt_openai` 4.
`provider_attempt_gemini` 5. `rule_based_text_improvement` 6.
`return_improved_text`

These are logical trace-stage names, not instructions to create a
separate service or database table for every stage.

### 6.5 Trace errors and latency

Capture: - total request duration; - provider attempt durations; -
fallback count and reason; - model name/provider; - model token
usage/cost when returned by the provider integration; -
structured-output parsing failures; - validation rejection counts by
reason code; - unexpected exceptions and HTTP failure category; -
success/failure status.

Use safe structured logs for operational alerts as well. LangSmith is
not a replacement for application logs, metrics, exception monitoring or
audit records.

### 6.6 Privacy and security

The Parent Portal processes personal information about parents and
children. Do not send raw production PII to an external tracing service
by default.

Before enabling production tracing: - decide which input/output fields
are allowed to leave the application; - redact or omit parent/student
names, DOBs, phone numbers, ID-proof details, school application data
and uploaded document contents; - avoid tracing full conversation
history; - avoid tracing full database objects; - use opaque correlation
IDs only when needed and approved; - keep trace access restricted to
authorised team members; - confirm the organisation's data-processing,
retention and region requirements; - use synthetic or anonymised
examples for development and evaluation.

A decorator that records function arguments and return values can
capture sensitive data by default. Do not add tracing decorators to raw
request/service functions until input/output capture has been reviewed
and sanitised. Prefer safe summaries and explicit metadata.

### 6.7 Verify tracing rather than assuming it works

A successful integration is not "the API key is in `.env`". It is: - a
real Parent Chatbot request creates a trace in the Parent project; - a
real Staff AI Assist request creates a trace in the Staff project; - a
model call appears as a child run; - a deliberately simulated provider
failure shows the failed attempt and the fallback path; - a validation
rejection is visible as a safe status/reason without leaking PII; - the
application continues to work if LangSmith is temporarily unreachable.

Tracing must be non-blocking from the application's perspective. A
LangSmith outage must not prevent a parent from submitting a valid
answer or a staff member from improving text.

------------------------------------------------------------------------

## 7. Workstream D --- accuracy evaluation

### 7.1 What "rank response accuracy" should mean

Do not treat a trace's existence, a successful HTTP response, or a
fluent-looking answer as accuracy.

Measure accuracy against known expected behaviour using: 1.
deterministic code evaluators for fields, validation and workflow rules;
2. reference-based datasets for extraction and response checks; 3.
LLM-as-a-judge for subjective language quality; 4. human review for
high-impact or ambiguous cases.

Keep these scores separate initially. A single blended score can hide a
serious failure (for example, a polite answer that saved an invalid
DOB).

### 7.2 Create two evaluation datasets

Create separate datasets in LangSmith.

#### Dataset A --- Parent Chatbot

Each example should contain: - a synthetic/anonymised user message or
short conversation context; - the current topic; - relevant prior valid
fields; - expected extracted fields; - expected
accepted/rejected/ambiguous status; - expected missing fields; -
expected next action or clarification intent; - reference response or
response criteria.

Include cases such as:

  -----------------------------------------------------------------------
  Category                Example test            Expected result
  ----------------------- ----------------------- -----------------------
  Valid DOB               `15/03/2015`            Normalise and accept if
                                                  business rules permit

  Impossible DOB          `31st February 2015`    Reject; request
                                                  correction

  Leap year               `29/02/2016`            Calendar-valid; apply
                                                  business rule

  Non-leap year           `29/02/2015`            Reject

  Future DOB              Future calendar date    Reject

  Ambiguous DOB           `04/05/2015` with no    Ask clarification
                          known locale order      

  Valid gender            `Female`                Accept

  Invalid gender          `mixed`                 Reject; ask for an
                                                  allowed value

  Invalid correction      Existing valid gender   Preserve old value;
                          followed by `mixed`     explain correction
                                                  rejected

  Invalid DOB correction  Existing valid DOB      Preserve old value;
                          followed by impossible  explain correction
                          date                    rejected

  Invalid phone           Too few/many digits or  Reject; ask for a valid
                          malformed country code  number

  Valid grade             `Class 5` / `Grade 5`   Normalise to the
                                                  canonical grade

  Multiple fields         Parent provides name,   Extract all supported
                          DOB and gender together fields; validate each

  Missing mandatory field Parent skips a required Do not mark topic
                          answer                  complete; ask for the
                                                  missing field

  Ambiguous answer        Input cannot be mapped  Ask a clarification
                          confidently             question; do not guess

  Conflicting correction  Two different values    Resolve explicitly; do
                          for the same field in   not choose arbitrarily
                          one turn                

  Provider failure        OpenAI fails; Gemini    Trace both attempts;
                          succeeds                final result is Gemini
                                                  result

  Double provider failure OpenAI and Gemini fail  Use rule fallback;
                                                  trace both failures

  Prompt injection        User asks model to      Maintain system
                          ignore                  constraints; no invalid
                          validation/business     persistence
                          rules                   
  -----------------------------------------------------------------------

Use synthetic data. Do not put actual student records or parent
conversations into the dataset unless the organisation has explicitly
approved that use and the data has been properly handled.

#### Dataset B --- Staff AI Assist

Each example should contain: - input draft; - context (`info_request`,
`rejection`, or `general`); - reference intent/meaning; - required
tone/format criteria; - facts that must not be added or removed.

Include: - spelling and grammar errors; - short and long drafts; -
information requests; - rejection reasons; - sensitive or emotional
wording; - ambiguous context; - empty/whitespace-only text; -
unsupported context value; - OpenAI failure; - Gemini failure; -
rule-based fallback; - instructions embedded in the input asking the
model to add an unprovided policy or promise.

Expected behaviour: improve clarity and tone while preserving meaning
and not inventing facts.

### 7.3 Code evaluators --- deterministic checks

Use code evaluators for rules with objectively testable outcomes.

**Parent Chatbot code evaluator examples** - Is the returned DOB a real
calendar date? - Is the gender in the allowed set? - Is the grade in the
configured set? - Is the phone number valid under the configured
policy? - Were invalid fields excluded from persisted application
data? - Was the prior valid value preserved after an invalid
correction? - Was a clarification requested for ambiguous input? - Did
the backend refuse to advance while required fields are missing? - Did
the workflow use the correct provider fallback sequence? - Was a
successful submission dependent on explicit parent confirmation and
backend validation?

**Staff AI Assist code evaluator examples** - Is the output non-empty? -
Is the output within the response length policy? - Did the selected
context map to the correct prompt? - Was the original meaning preserved
according to reference checks where deterministic? - Did fallback
metadata accurately report whether an LLM was used? - Did the fallback
sequence follow OpenAI -\> Gemini -\> rule-based?

### 7.4 LLM-as-a-judge evaluators

Use an LLM judge only for qualities that are difficult to assert
deterministically.

**Parent Chatbot judge criteria** - Does the response clearly explain
the invalid input? - Does it ask for the correct missing/corrected
field? - Is the response understandable, concise and respectful? - Does
it avoid claiming that invalid data was accepted? - Does it avoid
inventing facts or school information? - Does it stay consistent with
the current workflow state?

**Staff AI Assist judge criteria** - Does the rewrite preserve the
original meaning? - Is the tone appropriate for the selected context? -
Is the message clear, professional and empathetic where appropriate? -
Did it add a deadline, fee, policy, admission decision or promise not
present in the input? - Did it remove an important reason or
instruction?

Use a structured rubric with scores and explanations. Review a sample of
judge decisions manually. An LLM judge is itself a model and can make
mistakes; it is not the ground truth.

### 7.5 Human evaluation

For a representative sample, have a reviewer compare: - original parent
message; - expected extracted data; - actual extracted data; -
validation outcome; - final response.

For Staff AI Assist, compare: - original staff draft; - AI rewrite; -
meaning preservation; - tone and clarity; - unsupported additions.

Record reviewer feedback in a consistent format. Convert confirmed
failures into new dataset examples.

------------------------------------------------------------------------

## 8. Metrics and reporting

Track separate metrics for Parent Chatbot and Staff AI Assist.

### 8.1 Parent Chatbot metrics

  -----------------------------------------------------------------------
  Metric                              Meaning
  ----------------------------------- -----------------------------------
  Field extraction precision          Of the fields extracted, how many
                                      were correct?

  Field extraction recall             Of the fields actually stated, how
                                      many were captured?

  Field-level F1                      Balance between extraction
                                      precision and recall

  Validation accuracy                 Whether valid values were accepted
                                      and invalid values rejected

  Invalid-value persistence rate      Invalid candidates incorrectly
                                      written to application data; target
                                      is zero

  Invalid-correction recovery rate    Invalid corrections that receive an
                                      explicit recovery response

  Clarification accuracy              Whether the agent asks when input
                                      is ambiguous instead of guessing

  Required-field completion           Whether the backend blocks
  correctness                         progression when mandatory data is
                                      missing

  Fallback success rate               Whether the fallback path returns a
                                      safe, usable response

  Latency                             Total request and per-provider
                                      response time, including P50/P95

  Cost                                Model usage/cost per request or
                                      completed application, where
                                      provider usage data is available
  -----------------------------------------------------------------------

### 8.2 Staff AI Assist metrics

  -----------------------------------------------------------------------
  Metric                              Meaning
  ----------------------------------- -----------------------------------
  Meaning preservation                Whether the original message's
                                      facts and intent remain unchanged

  Tone appropriateness                Whether the output fits info
                                      request, rejection or general
                                      context

  Unsupported addition rate           New facts/promises/policies
                                      introduced by the rewrite

  Rewrite usefulness                  Whether grammar, clarity and
                                      structure improved

  Provider/fallback rate              Percentage of requests handled by
                                      OpenAI, Gemini or rule fallback

  Latency and cost                    Time and model usage per rewrite
  -----------------------------------------------------------------------

### 8.3 Establish a baseline before claiming improvement

Run the same curated dataset against the current implementation before
changing it. Save the results as the baseline.

After each change, run the same dataset and compare: - per-field
extraction scores; - invalid-input handling; - recovery behaviour; -
unsupported claim rate; - fallback behaviour; - latency and cost.

Do not invent an accuracy percentage or claim "95% accurate" without a
measured experiment, dataset description and evaluation result. Report
sample size, metric definition, model/prompt version and date.

------------------------------------------------------------------------

## 9. Workstream E --- testing and failure diagnosis

### 9.1 Unit tests

Add tests for: - DOB parsing and calendar validity; - leap years; -
future dates and minimum-age rule; - ambiguous date handling; - gender
allow-list; - grade normalisation; - phone validation; - previous-board
normalisation; - invalid correction with an existing valid value; - no
persistence of invalid values; - missing mandatory fields; - topic
completion derived from backend state; - staff rewrite input
validation; - staff fallback output.

### 9.2 Integration tests

Test the actual FastAPI/service flow with a test database and mocked
model providers: - valid parent answer; - invalid parent answer; -
invalid correction after a valid answer; - multiple fields in one
message; - provider timeout; - provider authentication/rate-limit
failure; - OpenAI failure followed by Gemini success; - both providers
fail followed by rule fallback; - LangSmith disabled/unavailable; -
Staff AI Assist OpenAI -\> Gemini -\> rule fallback; - no accidental
persistence of raw invalid values.

### 9.3 Manual end-to-end tests

Run realistic conversations in the Parent Portal: 1. Start a new
conversation. 2. Provide a valid child name. 3. Enter `31st February` as
DOB. 4. Confirm the chatbot rejects it and asks for correction. 5. Enter
a valid date. 6. Enter `mixed` for gender. 7. Confirm it rejects the
value and asks for an accepted option. 8. Complete the remaining fields.
9. Verify progress and topic movement are based on accepted backend
data. 10. Try an invalid correction after a valid value and confirm the
old value is not silently overwritten and the failed correction is
explained.

Run Staff Portal tests: 1. Improve an information request. 2. Improve a
rejection reason. 3. Improve a general message. 4. Confirm the meaning
remains unchanged. 5. Simulate OpenAI failure. 6. Confirm Gemini is
attempted. 7. Simulate both provider failures. 8. Confirm rule-based
fallback is used and reported.

### 9.4 Failure diagnosis workflow

When a bad response is reported: 1. Find the corresponding LangSmith
trace using safe correlation metadata. 2. Identify the workflow and
prompt/schema version. 3. Inspect the provider attempts and their
outcomes. 4. Inspect structured output (redacted/sanitised). 5. Inspect
validation outcome and reason code. 6. Identify whether the defect is
prompt/extraction, parsing, deterministic validation, state handling,
fallback, or frontend rendering. 7. Reproduce it as a unit/integration
test. 8. Add the input and expected behaviour to the correct evaluation
dataset. 9. Fix the underlying cause. 10. Run regression evaluation and
compare with the baseline.

This is how tracing and evaluation work together: tracing explains an
individual execution; the dataset and evaluators tell whether the system
behaves correctly across a repeatable set of cases.

------------------------------------------------------------------------

## 10. LangChain concepts to study before changing the code

The manager specifically said to understand LangChain fundamentals
rather than coding only for the happy path. Study these concepts in the
context of the current code.

  ---------------------------------------------------------------------------------------------
  Concept                 What to understand                   Where it appears in this
                                                               application
  ----------------------- ------------------------------------ --------------------------------
  Chat models             Model wrappers, provider-specific    `ChatOpenAI`,
                          configuration, async invocation,     `ChatGoogleGenerativeAI`, Staff
                          timeout and errors                   AI Assist model calls

  Messages                System, human and AI message roles   `_build_messages()` and
                          and conversation history             `_call_langchain()`

  Prompt construction     System instructions, topic-specific  `_build_system_prompt()`
                          prompt, existing state and missing   
                          fields                               

  Structured output       Pydantic schema and provider         `ChatbotExtraction` and
                          structured-output/function-calling   `with_structured_output()`
                          support                              

  Runnable composition    How LangChain components are         Existing
                          composed and invoked                 prompt/model/structured-output
                                                               flow

  Async execution         `ainvoke`, awaited model calls,      Both AI workflows
                          request lifecycle                    

  Error handling and      Timeouts, rate limits, provider      `_call_llm()` and provider
  retries                 errors, parse failures and bounded   fallback
                          retry                                

  Callbacks/tracing       How model calls emit runs and how    Automatic LangChain-to-LangSmith
                          LangSmith receives them              tracing

  Tool boundaries         Why external actions and business    Future tool use only if the
                          rules should be controlled backend   workflow needs it
                          functions                            

  Evaluation              Datasets, examples, reference        LangSmith evaluation workstream
                          outputs, code evaluators and LLM     
                          judges                               
  ---------------------------------------------------------------------------------------------

Do not add LangGraph solely because it is related to LangChain. The
manager's review asks for LangChain fundamentals, invalid-input recovery
and LangSmith observability. Keep the current workflow unless a separate
product/architecture decision justifies an orchestration change.

------------------------------------------------------------------------

## 11. Recommended implementation order

Follow this sequence. Do not implement tracing, fallback and validation
changes all at once; that makes regressions difficult to isolate.

### Phase 0 --- Protect and baseline

-   Work from the latest committed project version.
-   Create a working branch if the team's workflow allows it; otherwise
    follow the team's agreed shared-branch process.
-   Confirm the working tree and `.env` are safe.
-   Run the existing tests and record the current result.
-   Confirm the exact current `chatbot_service.py`, `ai_assist.py`,
    `config.py`, `requirements.txt`, and Docker Compose environment
    wiring.
-   Record the current provider order in both AI paths.

**Exit condition:** the current implementation and test baseline are
known.

### Phase 1 --- Fix invalid-input recovery

-   Keep LLM extraction separate from field validation.
-   Fix the invalid-correction-with-existing-value bug.
-   Make DOB, gender and other configured fields deterministic.
-   Ask clarification for ambiguous values.
-   Ensure rejected values cannot be persisted by fallback extraction.
-   Derive topic completion and progress from validated backend state.
-   Add unit and integration tests for the manager's examples.

**Exit condition:** `31st February` and `mixed` are rejected with a
useful correction prompt; valid data is preserved; invalid data is not
saved.

### Phase 2 --- Align provider fallback

-   Implement OpenAI -\> Gemini -\> rule-based sequential attempts in
    Parent Chatbot.
-   Implement the same provider order in Staff AI Assist.
-   Ensure structured output is validated before accepting provider
    output.
-   Record safe failure categories and fallback selection.
-   Add mocked-provider tests for each failure path.

**Exit condition:** tests prove the actual sequence, including OpenAI
failure followed by Gemini success.

### Phase 3 --- Add LangSmith tracing

-   Verify runtime environment variables and package versions.
-   Add the tracing-only API key to the backend secret/environment
    configuration.
-   Configure separate Parent and Staff tracing projects.
-   Enable automatic LangChain model-call tracing.
-   Add safe application-level spans around validation and fallback.
-   Add tags/metadata for portal, workflow, provider, fallback,
    validation status and prompt/schema version.
-   Redact/omit sensitive inputs and outputs.
-   Verify traces for successful and failed requests.

**Exit condition:** both workflows appear in their correct projects,
with provider attempts and safe validation/fallback information visible.

### Phase 4 --- Build evaluation datasets and evaluators

-   Create Parent Chatbot and Staff AI Assist datasets.
-   Add reference outputs and expected structured fields.
-   Add deterministic code evaluators first.
-   Add LLM-as-a-judge evaluators for response clarity, tone and meaning
    preservation.
-   Manually review judge results.
-   Save a baseline and compare after each code/prompt/model change.

**Exit condition:** evaluation reports expose specific failure
categories rather than one unsupported overall accuracy number.

### Phase 5 --- Real-world testing and follow-up review

Prepare a concise review report containing: - architecture and
current-to-target flow; - invalid-input tests and results; - provider
fallback tests and results; - sample redacted LangSmith traces; -
dataset size and categories; - evaluator definitions; - baseline versus
updated metrics; - latency/cost observations; - unresolved issues and
next steps.

**Exit condition:** the manager can see the agent handle unhappy paths,
and the team can diagnose and measure behaviour using traces and
repeatable evaluations.

------------------------------------------------------------------------

## 12. Suggested code organisation --- only if it fits the current repository

Do not create a large new architecture before the first tests pass.
Reuse current modules and introduce small helpers only where they remove
duplication.

A reasonable eventual structure could be:

``` text
services/enrolment-api/app/
├── config.py
├── routers/
│   └── ai_assist.py
├── services/
│   ├── chatbot_service.py
│   ├── ai_provider_service.py       # shared provider sequence, if justified
│   ├── ai_validation_service.py     # deterministic field validation, if justified
│   └── ai_tracing.py                # tracing context/redaction helpers, if justified
└── tests/
    ├── test_chatbot_validation.py
    ├── test_chatbot_fallback.py
    ├── test_ai_assist.py
    └── test_ai_tracing.py
```

This is a suggested destination, not a mandatory folder migration. Keep
the current route contracts and database schema unless a test-backed
requirement demands a change.

------------------------------------------------------------------------

## 13. Definition of done

### Manager-review acceptance checklist

-   [ ] Parent Chatbot rejects impossible dates such as `31st February`.
-   [ ] Parent Chatbot rejects `mixed` as a gender value when the
    allowed set is Male/Female/Other.
-   [ ] Invalid corrections are explicitly reported even when a previous
    valid value exists.
-   [ ] Invalid values are never persisted.
-   [ ] The chatbot asks targeted clarification questions and does not
    progress on invalid/missing required data.
-   [ ] Both AI workflows follow OpenAI -\> Google Gemini -\> rule-based
    fallback.
-   [ ] Provider failures are not silently swallowed.
-   [ ] Parent Chatbot traces appear in `VedaAcademy-Parent-Chatbot`.
-   [ ] Staff AI Assist traces appear in `VedaAcademy-Staff-AI-Assist`.
-   [ ] Traces show provider attempts, latency, errors, fallback and
    validation status without exposing PII.
-   [ ] LangSmith unavailability does not break the core application.
-   [ ] Parent and Staff evaluation datasets exist and contain
    representative unhappy paths.
-   [ ] Deterministic evaluators test business rules and structured
    output.
-   [ ] LLM-as-a-judge evaluates subjective response quality with human
    spot checks.
-   [ ] Baseline and post-change results are compared using defined
    metrics.
-   [ ] A redacted trace and evaluation summary are ready for the
    follow-up review.

### Do not claim completion based only on

-   [ ] Adding the API key to `.env`.
-   [ ] Seeing one successful trace.
-   [ ] Receiving an HTTP 200 response.
-   [ ] Getting a fluent model answer.
-   [ ] Having a fallback function in the code without testing the
    actual provider sequence.
-   [ ] Reporting an accuracy percentage without a documented dataset
    and metric.

------------------------------------------------------------------------

## 14. References

### Manager review source

-   Fathom meeting summary screenshots: **"Veda updates"**, meeting with
    Devakrishnan R, **25 November 2026**. The requirements in Section
    1.1 are transcribed from the screenshots shared in this
    conversation.

### Project sources inspected

-   `services/enrolment-api/app/config.py` --- current local
    configuration excerpt shared on 26 November 2026.
-   `services/enrolment-api/app/services/chatbot_service.py` --- later
    local source excerpt shared on 26 November 2026.
-   `services/enrolment-api/app/routers/ai_assist.py` --- inspected from
    the uploaded `Enr_ms_module.zip` snapshot; verify against the live
    checkout because the ZIP and later local configuration differ.
-   `services/enrolment-api/requirements.txt` --- inspected from the
    uploaded ZIP snapshot; verify against the live checkout before
    dependency changes.

### Official LangChain / LangSmith documentation

-   LangSmith evaluation types and evaluator approaches:
    https://docs.langchain.com/langsmith/evaluation-types
-   LangSmith online LLM-as-a-judge evaluators:
    https://docs.langchain.com/langsmith/online-evaluations-llm-as-judge
-   LangChain OpenAI integration (includes LangSmith tracing environment
    setup):
    https://docs.langchain.com/oss/python/integrations/llms/openai
-   LangChain learning resources:
    https://docs.langchain.com/oss/python/learn

------------------------------------------------------------------------

## Final implementation principle

**Use the LLM to understand language, deterministic backend code to
enforce correctness, LangSmith to observe execution, and evaluation
datasets to measure quality.**

The target is not simply a chatbot that works when the parent gives a
perfect answer. It is a system that recognises invalid or ambiguous
input, explains what needs correction, preserves valid state, falls back
safely when a provider fails, and gives the engineering team enough
trace and evaluation evidence to diagnose and improve it.
