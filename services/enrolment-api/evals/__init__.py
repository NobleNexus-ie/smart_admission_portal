"""Evaluation module for the VedaAcademy parent enrolment chatbot."""

from __future__ import annotations

from importlib import import_module
from typing import Any

from evals.dataset_loader import DATASET_VERSION, DEFAULT_DATASET_PATH, EVALUATOR_VERSION

DEFAULT_LANGSMITH_DATASET_NAME = f"veda-parent-chatbot-confirmed-{DATASET_VERSION}"

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "DatasetPartition": ("evals.dataset_loader", "DatasetPartition"),
    "collect_dependency_versions": ("evals.dataset_loader", "collect_dependency_versions"),
    "compute_prompt_hash": ("evals.dataset_loader", "compute_prompt_hash"),
    "get_source_revision": ("evals.dataset_loader", "get_source_revision"),
    "load_dataset_records": ("evals.dataset_loader", "load_dataset_records"),
    "partition_dataset": ("evals.dataset_loader", "partition_dataset"),
    "build_langsmith_examples": ("evals.dataset_import", "build_langsmith_examples"),
    "import_dataset": ("evals.dataset_import", "import_dataset"),
    "CaseRunResult": ("evals.runner", "CaseRunResult"),
    "ChatbotEvalRunner": ("evals.runner", "ChatbotEvalRunner"),
    "EvalMode": ("evals.runner", "EvalMode"),
    "EvalRunMetadata": ("evals.runner", "EvalRunMetadata"),
    "IsolatedChatDB": ("evals.runner", "IsolatedChatDB"),
    "IsolatedChatSession": ("evals.runner", "IsolatedChatSession"),
    "PERSISTENCE_BACKEND": ("evals.runner", "PERSISTENCE_BACKEND"),
    "PERSISTENCE_NOTE": ("evals.runner", "PERSISTENCE_NOTE"),
    "ProviderAttempt": ("evals.runner", "ProviderAttempt"),
    "build_eval_metadata": ("evals.runner", "build_eval_metadata"),
    "controlled_candidates_for": ("evals.runner", "controlled_candidates_for"),
    "EvaluationResult": ("evals.evaluators", "EvaluationResult"),
    "HARD_GATE_KEYS": ("evals.evaluators", "HARD_GATE_KEYS"),
    "INFORMATIONAL_METRIC_KEYS": ("evals.evaluators", "INFORMATIONAL_METRIC_KEYS"),
    "METRIC_APPLICABILITY": ("evals.evaluators", "METRIC_APPLICABILITY"),
    "METRIC_KEYS": ("evals.evaluators", "METRIC_KEYS"),
    "MetricResult": ("evals.evaluators", "MetricResult"),
    "eval_fallback_stage_order": ("evals.evaluators", "eval_fallback_stage_order"),
    "eval_field_match": ("evals.evaluators", "eval_field_match"),
    "eval_invalid_correction_preservation": (
        "evals.evaluators",
        "eval_invalid_correction_preservation",
    ),
    "eval_mandatory_completion": ("evals.evaluators", "eval_mandatory_completion"),
    "eval_next_action_topic": ("evals.evaluators", "eval_next_action_topic"),
    "eval_persistence_delta": ("evals.evaluators", "eval_persistence_delta"),
    "eval_reply_wording_expected": ("evals.evaluators", "eval_reply_wording_expected"),
    "eval_validation_decision_reason": (
        "evals.evaluators",
        "eval_validation_decision_reason",
    ),
    "evaluate_case_result": ("evals.evaluators", "evaluate_case_result"),
    "evaluate_hard_gates": ("evals.evaluators", "evaluate_hard_gates"),
    "make_langsmith_evaluators": ("evals.evaluators", "make_langsmith_evaluators"),
    "summarize_results": ("evals.evaluators", "summarize_results"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = import_module(module_name)
    return getattr(module, attr_name)


__all__ = [
    "DATASET_VERSION",
    "DEFAULT_DATASET_PATH",
    "DEFAULT_LANGSMITH_DATASET_NAME",
    "EVALUATOR_VERSION",
    *_LAZY_EXPORTS.keys(),
]
