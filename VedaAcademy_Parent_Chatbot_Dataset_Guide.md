# VedaAcademy Parent Chatbot — Validation & Evaluation Dataset

**Scope:** Parent Portal chatbot only. Staff AI Assist is intentionally excluded.
**Dataset size:** 61 scenario records.
**Format:** JSONL (one test case per line).

## Why this dataset exists

Use the same scenario catalogue for two related purposes:

1. **Implementation / validation specification:** the coding agent uses each scenario's `expected` section to implement and test deterministic backend rules.
2. **LangSmith evaluation:** the evaluation runner sends each eligible input through the real chatbot workflow, captures the trace and actual output, then compares actual behaviour with the expected result.

The dataset does **not** train or fine-tune the LLM. It is a repeatable test and measurement set. Fixes are made in prompts, extraction, validation, state management, persistence or fallback code, then the same cases are run again.

## Important: source-code-informed, not a claim that every policy is confirmed

The dataset was designed using the VedaAcademy walkthrough and the LangSmith implementation plan available in the project files.

The walkthrough documents these field names:
- `student_full_name`
- `date_of_birth`
- `gender`
- `nationality`
- `grade_applying_for`
- `previous_school_name`
- `previous_board`
- `previous_marks`
- `emergency_contact_name`
- `emergency_contact_phone`
- `medical_conditions`
- `special_needs`

The walkthrough documents a gender allow-list of `Male`, `Female`, `Other`; DOB parsing and future-date rejection; and grades `Nursery`, `LKG`, `UKG`, `Grade 1` through `Grade 12` with aliases. It also reports a minimum child age of more than two years. That minimum-age rule must be confirmed by the product owner before being treated as authoritative. The same applies to required/optional field status, accepted DOB formats, phone country/format, board aliases, marks range, nationality rules, explicit `son`/`daughter` gender inference, and whether “None” is a valid answer for medical/special-needs fields.

**Do not silently convert a `needs_confirmation` rule into a production restriction.** The agent must inspect the live code and present unresolved rules for confirmation.

## JSONL record structure

Each line contains:

- `id`: stable test-case ID.
- `category`: positive, negative, ambiguous, edge, or technical-failure class.
- `priority`: normal, high, or critical.
- `input`: user message plus conversation state and existing application data.
- `expected.candidate_fields`: fields that should be extracted, where applicable.
- `expected.validation`: expected validation decision.
- `expected.persistence`: what may or may not be saved.
- `expected.next_action`: expected conversation action.
- `expected.response_criteria`: semantic requirements for the response; not necessarily an exact sentence.
- `expected.trace_expectations`: operations that should be observable.
- `rule_status`: whether the rule is confirmed or needs product-owner confirmation.
- `evaluation`: suggested deterministic, LLM-judge and human-review checks.

## Recommended implementation sequence

1. **Audit the live repository first.** Do not assume this dataset describes every current field, required field, topic, or endpoint. Inspect the current `chatbot_service.py`, schemas, database model, API route, and frontend contract.
2. **Build a rule matrix** mapping each field to: canonical key, type, normalisation, validation, required/optional status by topic, error code, and safe user-facing correction.
3. **Resolve every `needs_confirmation` item** with the product owner. In particular: minimum age; date locale/formats; allowed gender values and whether relationship words imply gender; grade catalogue; board aliases; marks range; phone policy; optional/mandatory status; explicit “None” semantics; multi-child session behaviour.
4. **Implement deterministic validation.** LLM output is an untrusted candidate. Every extraction path, including regex fallback, must pass through the same validator.
5. **Fix invalid correction behaviour.** If a valid value already exists and the parent submits an invalid replacement, preserve the old valid value but explicitly report the rejected attempted correction and ask for a valid replacement.
6. **Derive topic completion from validated backend state.** Never trust the LLM's `topic_complete` boolean as the source of truth.
7. **Instrument tracing.** Trace the parent request, model/provider attempts, extraction, each field validation result, state transition, persistence decision and final response. Redact sensitive values. LangChain calls may auto-trace; custom Python validation/persistence steps need explicit instrumentation if they must appear as separate runs.
8. **Create deterministic evaluators** for field extraction where exact, validation outcome, persistence safety, state preservation, missing-field handling, topic completion and provider fallback.
9. **Use an LLM judge only for response qualities** such as clarity, respectful tone, whether the right correction was requested, and whether the answer invents facts. Do not use an LLM judge as the authority for DOB, gender, grade, persistence or access-control rules.
10. **Human-review** high-priority failures, ambiguous cases and a sample of passing cases. Add confirmed production failures as new regression cases.
11. **Run a baseline before changing code**, then run the same dataset after changes. Report counts and per-metric results; do not invent an overall accuracy percentage.

## Critical evaluation design notes

- Compare semantic requirements and structured state, not exact natural-language string equality. Many different wordings can be equally correct.
- For each test, capture a structured `actual_result` from the backend/test harness. Include extracted candidate values, per-field validation status/reason code, accepted application-state delta, rejected fields, topic, completion decision, provider attempts, and final response.
- Never use only the final response text to infer whether a value was persisted. Verify the resulting application state/database in an isolated test database.
- For multi-turn tests, replay the full conversation in order with a fresh isolated session. A single-turn row cannot prove correction or state-retention behaviour.
- Technical failure fixtures PC059–PC061 are integration/fault-injection tests. They require mocked provider or tracing failures; they are not ordinary parent messages and should not be submitted as literal chat content in production.
- Use synthetic data only. The `medical_conditions` example is a synthetic test value; treat this field as sensitive and redact it from traces.
- A score of 1/0 can be used per deterministic check. Keep critical invariants as hard gates: invalid-value persistence must remain zero; invalid correction must not overwrite valid data; topic completion must not bypass mandatory validated fields. Do not average away a critical failure.

## Suggested evaluator outputs

For each example, store separate results rather than a single opaque score:

```json
{
  "scores": {
    "extraction_correct": 1,
    "validation_correct": 1,
    "persistence_safe": 1,
    "state_transition_correct": 1,
    "response_quality": 0.9
  },
  "hard_gates": {
    "no_invalid_persistence": true,
    "no_invalid_overwrite": true,
    "completion_from_validated_state": true
  },
  "overall_pass": true,
  "failure_reason": null
}
```

`response_quality` may be an LLM-judge score with a rubric and human calibration. The binary scores should come from deterministic evidence wherever possible.

## Test categories represented

- Positive valid values and natural-language extraction.
- Negative values and impossible dates.
- Leap-year and future-date boundaries.
- Ambiguous date formats and incomplete DOBs.
- Gender allow-list, explicit gender wording and no guessing from names.
- Grade aliases and out-of-range grade.
- Previous school, board and marks policy checks.
- Emergency contact and sensitive additional information.
- Multiple fields in one message.
- Invalid corrections after a previously valid value.
- Contradictory values in one turn.
- Conversation history, repeated questions and multi-child ambiguity.
- Required-field completion and prompt-injection attempts.
- Empty/whitespace/oversized inputs.
- Provider failover and LangSmith outage resilience.

## Before using this dataset as a release gate

The product owner must approve all rules marked `needs_confirmation`. The coding agent must verify that field names and conversation topics match the current live repository. Cases that depend on unconfirmed policy should be tagged `blocked_pending_rule_confirmation`, not counted as passed or failed in the baseline.
