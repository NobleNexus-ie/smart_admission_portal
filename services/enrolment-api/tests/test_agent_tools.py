"""Unit tests for app.agent tools and retriever. No LLM calls."""
import sys
from pathlib import Path

import pytest

API_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(API_ROOT))

from app.agent.retriever import PolicyRetriever  # noqa: E402
from app.agent.tools import AgentContext, build_tools  # noqa: E402

COMPLETE = {
    "student_full_name": "Asha Rao",
    "date_of_birth": "2015-04-12",
    "gender": "Female",
    "grade_applying_for": "Grade 3",
    "emergency_contact_name": "Ravi Rao",
    "emergency_contact_phone": "9876543210",
}


@pytest.fixture
def docs(tmp_path):
    (tmp_path / "admissions.md").write_text(
        "Admission documents\n\nParents must upload the birth certificate and the transfer certificate.\n\n"
        "Fee refund policy\n\nApplication fees are non-refundable once submitted.\n"
    )
    (tmp_path / "faq.txt").write_text("How do I contact the school office?\n\nCall the office between 9 and 4.\n")
    return tmp_path


def make(ctx=None, docs_dir=None):
    ctx = ctx or AgentContext()
    tools = {t.name: t for t in build_tools(ctx, PolicyRetriever(docs_dir) if docs_dir else PolicyRetriever("/nonexistent"))}
    return ctx, tools


# ---- record_field ----
def test_record_field_valid():
    ctx, t = make(AgentContext(user_message="My daughter is a girl"))
    out = t["record_field"].invoke({"field": "gender", "value": "Female"})
    assert out["ok"] and ctx.fields["gender"] == "Female"


def test_record_field_invalid_does_not_write_or_overwrite():
    ctx, t = make(AgentContext(fields={"date_of_birth": "2015-04-12"}))
    out = t["record_field"].invoke({"field": "date_of_birth", "value": "not a date"})
    assert out["ok"] is False and out["error"]["code"] == "invalid_value"
    assert ctx.fields["date_of_birth"] == "2015-04-12"
    assert out["error"]["kept"] == "2015-04-12"


def test_record_field_empty_value():
    ctx, t = make()
    out = t["record_field"].invoke({"field": "student_full_name", "value": "   "})
    assert out["ok"] is False and out["error"]["code"] == "empty_value" and ctx.fields == {}


def test_record_field_unknown_field_never_raises():
    ctx, t = make()
    out = t["record_field"].func(field="password", value="x")
    assert out["ok"] is False and out["error"]["code"] == "unknown_field"


# ---- save_application ----
def test_save_missing_fields_refused():
    saved = []
    ctx, t = make(AgentContext(fields={"student_full_name": "Asha Rao"}, parent_confirmed=True, persist=saved.append))
    out = t["save_application"].invoke({})
    assert out["error"]["code"] == "missing_fields"
    assert "gender" in out["error"]["missing"] and saved == []


def test_save_unconfirmed_refused():
    saved = []
    ctx, t = make(AgentContext(fields=dict(COMPLETE), parent_confirmed=False, persist=saved.append))
    out = t["save_application"].invoke({})
    assert out["error"]["code"] == "not_confirmed" and saved == [] and not ctx.saved


def test_save_invalid_field_refused():
    saved = []
    bad = {**COMPLETE, "date_of_birth": "garbage"}
    ctx, t = make(AgentContext(fields=bad, parent_confirmed=True, persist=saved.append))
    out = t["save_application"].invoke({})
    assert out["error"]["code"] == "invalid_fields" and saved == []


def test_save_no_persistence_configured():
    ctx, t = make(AgentContext(fields=dict(COMPLETE), parent_confirmed=True))
    assert t["save_application"].invoke({})["error"]["code"] == "persistence_unavailable"


def test_save_success_and_idempotent():
    saved = []
    ctx, t = make(AgentContext(fields=dict(COMPLETE), parent_confirmed=True, persist=saved.append))
    assert t["save_application"].invoke({})["ok"] is True
    assert t["save_application"].invoke({})["already_saved"] is True
    assert len(saved) == 1 and saved[0]["student_full_name"] == "Asha Rao"


def test_save_persist_exception_is_structured():
    def boom(_):
        raise RuntimeError("db down")
    ctx, t = make(AgentContext(fields=dict(COMPLETE), parent_confirmed=True, persist=boom))
    out = t["save_application"].invoke({})
    assert out["error"]["code"] == "internal_error" and not ctx.saved


def test_model_cannot_forge_confirmation():
    ctx, t = make(AgentContext(fields=dict(COMPLETE), persist=lambda f: None))
    assert "parent_confirmed" not in t["save_application"].args


# ---- search_policy ----
def test_search_policy_top3_with_sources(docs):
    _, t = make(docs_dir=docs)
    out = t["search_policy"].invoke({"query": "birth certificate documents"})
    assert out["ok"] and 1 <= len(out["snippets"]) <= 3
    assert out["snippets"][0]["source"] == "admissions.md"
    assert "birth certificate" in out["snippets"][0]["text"]


def test_search_policy_caps_at_three(tmp_path):
    (tmp_path / "a.md").write_text("\n\n".join(f"fee rule number {i}" for i in range(8)))
    _, t = make(docs_dir=tmp_path)
    assert len(t["search_policy"].invoke({"query": "fee rule"})["snippets"]) == 3


def test_search_policy_no_match(docs):
    _, t = make(docs_dir=docs)
    assert t["search_policy"].invoke({"query": "zebra helicopter"})["snippets"] == []


def test_search_policy_no_docs():
    _, t = make()
    out = t["search_policy"].invoke({"query": "fees"})
    assert out["ok"] and out["snippets"] == [] and "note" in out


def test_search_policy_short_query_rejected_by_schema_not_raised():
    _, t = make()
    with pytest.raises(Exception):
        t["search_policy"].invoke({"query": ""})  # schema-level rejection by the framework


def test_retriever_ranking(docs):
    r = PolicyRetriever(docs)
    assert r.search("refund fees")[0].source == "admissions.md"
    assert r.search("") == []
