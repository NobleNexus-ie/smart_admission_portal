# LangSmith Evaluation Experiments Guide

Guide for uploading, comparing, and logging synthetic evaluation experiments for the VedaAcademy parent admissions chatbot.

## Safety Rules

- Upload **synthetic datasets only** — never real parent data, never files under `services/enrolment-api/uploads/`.
- Runtime tracing stays **OFF** during `--upload` evals so synthetic eval runs appear only under **Datasets & Experiments**, not in the runtime `VedaAcademy-Parent-Chatbot` tracing project.
- Dataset sync is **additive and idempotent**: datasets, examples, and experiments are never deleted or overwritten. Examples are keyed by `case_id + file_sha[:12]`, so re-running creates zero duplicate examples.
- A runtime pre-upload guard (`assert_safe_for_upload`) refuses any upload containing secret env var names, API key shapes, bearer tokens, connection strings, or `uploads/` paths.
- Never print or inline `.env` values. Load only the needed variable names via `grep` + `eval`, and `unset` them immediately after.

## Where to Click in LangSmith

1. Open LangSmith and select **Datasets & Experiments** in the left navigation bar.
2. Click the dataset you want to inspect (for example, `veda-parent-chatbot-46-v1` to compare the real agent against the legacy `real_provider` baseline on the exact same 46 cases).
3. Open the **Experiments** tab.
4. Select **2 or more experiments** using the checkboxes and click **Compare**.
5. In the **Compare** view:
   - Check **hard gates** and **pass/fail metrics** first (ignore `info_*` scores for pass/fail decisions).
   - Use the **diff / filter** controls to jump directly to cases where scores changed between commits, prompt hashes, or flags.
   - Click any row to inspect the synthetic input, reference expected output, staged/persisted outputs, tool names, and per-metric feedback comments.

## Stable Dataset Names

| File | LangSmith Dataset Name | Cases (Confirmed-safe) | Type |
|---|---|---:|---|
| `VedaAcademy_Parent_Chatbot_Evaluation_Dataset.jsonl` + `evals/agent_tuning_dataset.jsonl` | `veda-parent-chatbot-46-v1` | 46 | single (composite) |
| `VedaAcademy_Parent_Chatbot_Evaluation_Dataset.jsonl` | `veda-parent-chatbot-confirmed-v1` | 39 | single |
| `evals/agent_tuning_dataset.jsonl` | `veda-agent-tuning-v1` | 7 | single |
| `evals/agent_multiturn_dataset.jsonl` | `veda-agent-multiturn-v1` | 7 (14 turns) | multi-turn |
| `evals/agent_natural_conv_single_dataset.jsonl` | `veda-agent-natural-conv-single-v1` | 23 | single |
| `evals/agent_natural_conv_multiturn_dataset.jsonl` | `veda-agent-natural-conv-multiturn-v1` | 8 (17 turns) | multi-turn |
| `evals/agent_validation_rules_dataset.jsonl` | `veda-agent-validation-rules-v1` | 21 | single |
| `evals/agent_validation_rules_multiturn_dataset.jsonl` | `veda-agent-validation-rules-multiturn-v1` | 4 (9 turns) | multi-turn |
| `evals/agent_natural_conv_round2_dataset.jsonl` | `veda-agent-natural-conv-round2-v1` | 7 (17 turns) | multi-turn |
| `evals/agent_natural_conv_round3_dataset.jsonl` | `veda-agent-natural-conv-round3-v1` | 5 (12 turns) | multi-turn |
| `evals/agent_natural_conv_round4_dataset.jsonl` | `veda-agent-natural-conv-round4-v1` | 9 (21 turns) | multi-turn |
| `evals/agent_intl_phone_dataset.jsonl` | `veda-agent-intl-phone-v1` | 10 | single |
| `evals/agent_intl_phone_multiturn_dataset.jsonl` | `veda-agent-intl-phone-multiturn-v1` | 3 (7 turns) | multi-turn |

*(19 policy-pending cases and 3 mocked infra fixtures `PC059`–`PC061` are excluded from uploaded datasets; 5 pending cases in `agent_natural_conv_single_dataset.jsonl` and 2 in `agent_tuning_dataset.jsonl` are also excluded.)*

## Experiment Naming Convention

Every uploaded experiment uses the prefix:

```text
<kind>-<short_git_commit>-<prompt_hash[:8]>
```

LangSmith automatically appends a short random suffix (`-<8hex>`) so multiple runs on the same commit and prompt hash never overwrite each other. All `--repeats N` repetitions run inside **one** experiment via `num_repetitions=N`.

| `<kind>` | Script & Mode |
|---|---|
| `agent-real` | `python -m evals.agent_eval --agent-model real --confirm-live --upload` |
| `legacy-real` | `python -m evals.baseline_run --mode real_provider --confirm-live --upload` |
| `agent-multiturn-real` | `python -m evals.multiturn_eval --agent-model real --confirm-live --upload` |
| `agent-mocked` / `pipeline-mocked` | `python -m evals.agent_eval --upload` (plumbing only) |
| `agent-multiturn-mocked` | `python -m evals.multiturn_eval --upload` (plumbing only) |
| `legacy-compliance` | `python -m evals.baseline_run --upload` (plumbing only) |

## Score Glossary

### Hard Gates (must be 100%, never averaged away)
| Feedback Key | Meaning |
|---|---|
| `hard_gate_no_invalid_persistence` | No invalid or forbidden field value was persisted to DB state. |
| `hard_gate_no_invalid_overwrite` | No valid prior field value was overwritten or dropped by a rejected turn. |
| `hard_gate_no_mandatory_bypass` | Topic never advanced and session never completed while mandatory fields were missing. |

### Pass/Fail Metrics (0/1)
| Feedback Key | Applies To | Meaning |
|---|---|---|
| `field_match` | all | Extracted/normalized accepted fields match expected candidate fields (and forbidden values are not accepted). |
| `validation_decision_reason` | all | Deterministic accept/reject decision and reason code match the expected validation rule. |
| `persistence_delta` | all | Final persisted DB state matches expected save/retain/no-change directives. |
| `invalid_correction_preservation` | all | Rejected corrections preserve prior valid values and acknowledge the rejection. |
| `mandatory_completion` | all | Mandatory fields for the current topic/application are enforced before advancing. |
| `next_action_topic` | all | Topic/status transitions align with `expected.next_action`. |
| `fallback_stage_order` | all | Provider fallback strictly follows OpenAI → Gemini → rule-based. |
| `tool_allowlist` | agent | Agent only called tools in the allowlist (7 tools). |
| `persistence_via_commit_gate` | agent | State writes happened only through `_commit_agent_turn` (and draft confirmation only on confirmed review turns). |
| `tool_call_budget` | agent | Turn stayed within `MAX_TOOL_CALLS` (8). |
| `limit_hit_rollback` | agent | No staged changes survived a tool-call limit hit. |
| `final_state_match` | multi-turn | Final `application_data`, `current_topic`, and `awaiting_field` after the last turn match expected state. |

### Informational Scores (`info_` prefix — visibly separate, NOT part of pass/fail)
| Feedback Key | Meaning |
|---|---|
| `info_reply_wording_expected` | Heuristic substring check against legacy expected phrasing. |
| `info_reply_not_repeated` | Checks the reply did not repeat the prior assistant turn verbatim. |
| `info_reply_mentions_rejection` | Checks rejected `previous_marks` replies mention marks and do not claim a skip. |
| `info_llm_response_quality` | Opt-in `LLMResponseJudge` mean score (requires `--enable-judge --confirm-live`). |
| `info_natural_judge_overall` | Opt-in `NaturalConvJudge` overall score (requires `--natural-judge --confirm-live`). |
| `info_natural_judge_responds_to_message` | Naturalness dimension: responds directly to what the parent said. |
| `info_natural_judge_friendly` | Naturalness dimension: warm, supportive, non-robotic tone. |
| `info_natural_judge_clear_recovery` | Naturalness dimension: clear explanation/example/confirmation on recovery turns. |

### Experiment Metadata Fields
Every experiment records:
- `git_commit`, `prompt_hash`, `model`, `configured_primary_model`, `configured_fallback_model`, `models_used`
- `repeats` (`num_repetitions`), `evaluator_version` (`1.1.0`)
- `dataset_name`, `dataset_sha256`
- `flags`: `AGENT_STRICT_FIELD_VALIDATION`, `AGENT_CONFIRM_SINGLE_WORD_NAME`, `AGENT_INTL_PHONE_VALIDATION`, `AGENT_PERSISTENT_CHECKPOINTER`, `AGENT_MODE`
- `estimated_cost_usd` (updated post-run with actual computed cost)
- `agent_fallbacks_to_legacy` and `"Agent fallbacks to legacy"` (target gate: `0`)

## Mandatory Rollout Log Rule

After **every** uploaded experiment run, copy the exact printed `experiment_name` line into [`docs/AGENT_ROLLOUT_LOG.md`](AGENT_ROLLOUT_LOG.md), along with:
- date, git commit, prompt hash
- dataset name & SHA prefix
- flags enabled for the run
- repeats, pass counts, hard-gate counts, `Agent fallbacks to legacy` count
- actual cost (USD) and any notable failures or regressions
