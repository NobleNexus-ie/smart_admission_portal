"""Unit tests for app.agent tools and retriever. No LLM calls."""
import sys
from pathlib import Path

import pytest

API_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(API_ROOT))

from app.agent import tools as tools_mod  # noqa: E402
from app.agent.retriever import PolicyRetriever  # noqa: E402
from app.agent.tools import AgentContext, build_agent_tools  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.services.chatbot_observability import _SAFE_RUN_NAMES  # noqa: E402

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
    retr = PolicyRetriever(docs_dir) if docs_dir else PolicyRetriever("/nonexistent")
    tools = {t.name: t for t in build_agent_tools(ctx, retr)}
    return ctx, tools


# ---- legacy surface removed ----
def test_legacy_build_tools_and_saved_flag_removed():
    assert not hasattr(tools_mod, "build_tools")
    assert not hasattr(AgentContext(), "saved")
    assert "save_application" not in _SAFE_RUN_NAMES
    assert "record_field" not in _SAFE_RUN_NAMES
    _, t = make()
    assert "record_field" not in t and "save_application" not in t
    for tool_obj in t.values():
        assert "parent_confirmed" not in tool_obj.args
        assert "persist" not in tool_obj.args


# ---- get_application_state ----
def test_get_application_state_reports_topic_fields_missing_and_rejections():
    ctx = AgentContext(
        topic="student_details",
        fields={"student_full_name": "Asha Rao"},
        rejections={"date_of_birth": "invalid_calendar_date"},
        pending_rejections={
            "gender": {"kept_value": "Female", "attempted_value": "unknown", "reason": "unsupported_gender"}
        },
    )
    _, t = make(ctx)
    assert t["get_application_state"].args == {}
    out = t["get_application_state"].invoke({})
    assert out["ok"] is True
    assert out["topic"] == "student_details"
    assert out["fields"] == {"student_full_name": "Asha Rao"}
    assert "date_of_birth" in out["missing_required"] and "student_full_name" not in out["missing_required"]
    assert "nationality" in out["missing_optional"]
    assert out["missing_in_topic"] == ["date_of_birth", "gender", "nationality"]
    assert out["rejected_this_turn"] == {"date_of_birth": "invalid_calendar_date"}
    assert out["pending_rejections"]["gender"]["kept_value"] == "Female"
    assert "age_grade_warning" not in out


def test_get_application_state_includes_age_grade_warning_when_mismatched():
    ctx = AgentContext(
        topic="review",
        fields={**COMPLETE, "date_of_birth": "2023-06-01", "grade_applying_for": "Grade 8"},
    )
    _, t = make(ctx)
    out = t["get_application_state"].invoke({})
    assert out["ok"] is True
    assert out["missing_required"] == []
    assert out["age_grade_warning"]["grade"] == "Grade 8"
    assert out["age_grade_warning"]["age_years"] < out["age_grade_warning"]["min_age_years"]


# ---- propose_fields ----
def test_propose_fields_valid_records_and_clears_prior_rejections():
    ctx = AgentContext(
        user_message="My daughter Asha Rao was born on 15/04/2015 and is Female",
        rejections={"gender": "unsupported_gender"},
        rejected_attempts={"gender": "unknown"},
        pending_rejections={"gender": {"kept_value": "", "attempted_value": "unknown", "reason": "unsupported_gender"}},
    )
    _, t = make(ctx)
    out = t["propose_fields"].invoke({
        "fields": {"student_full_name": "Asha Rao", "date_of_birth": "15/04/2015", "gender": "Female"},
        "evidence": "daughter Asha Rao was born on 15/04/2015",
    })
    assert out["ok"] is True
    assert out["accepted"] == {
        "student_full_name": "Asha Rao",
        "date_of_birth": "2015-04-15",
        "gender": "Female",
    }
    assert out["rejected"] == {}
    assert ctx.fields["date_of_birth"] == "2015-04-15" and ctx.fields["gender"] == "Female"
    assert "gender" not in ctx.rejections and "gender" not in ctx.pending_rejections
    assert out["missing_in_topic"] == ["nationality"]


def test_propose_fields_invalid_does_not_write_or_overwrite():
    ctx, t = make(AgentContext(
        fields={"date_of_birth": "2015-04-12"},
        user_message="Change date of birth to 31/02/2015",
    ))
    out = t["propose_fields"].invoke({
        "fields": {"date_of_birth": "31/02/2015"},
        "evidence": "31/02/2015",
    })
    assert out["ok"] is False
    assert "date_of_birth" in out["rejected"]
    assert ctx.fields["date_of_birth"] == "2015-04-12"
    assert ctx.rejected_attempts["date_of_birth"] == "31/02/2015"


def test_propose_fields_empty_and_ungrounded_values_rejected():
    ctx, t = make(AgentContext(user_message="Her emergency contact is Ravi Rao at 9876543210"))
    empty_out = t["propose_fields"].invoke({
        "fields": {"student_full_name": "   "},
        "evidence": "Her emergency",
    })
    assert empty_out["ok"] is False and "student_full_name" not in ctx.fields

    bad_phone = t["propose_fields"].invoke({
        "fields": {"emergency_contact_phone": "9123456789"},
        "evidence": "Ravi Rao at 9876543210",
    })
    assert bad_phone["rejected"]["emergency_contact_phone"] == "value_not_stated_by_parent"
    assert "emergency_contact_phone" not in ctx.fields

    bad_ev = t["propose_fields"].invoke({
        "fields": {"emergency_contact_name": "Ravi Rao"},
        "evidence": "not in parent message",
    })
    assert bad_ev["ok"] is False and bad_ev["error"]["code"] == "evidence_not_in_message"
    assert "emergency_contact_name" not in ctx.fields


def test_propose_fields_unknown_field_never_raises():
    ctx, t = make(AgentContext(user_message="secret password x"))
    out = t["propose_fields"].func(fields={"password": "x"}, evidence="password x")
    assert out["ok"] is False and out["rejected"]["password"] == "unknown_field"
    assert "password" not in ctx.fields


def test_propose_fields_age_grade_block_restores_previous_value(monkeypatch):
    monkeypatch.setattr(get_settings(), "AGE_GRADE_MODE", "block")
    ctx, t = make(AgentContext(
        fields={"date_of_birth": "2015-04-12", "grade_applying_for": "Grade 3"},
        user_message="Actually change grade to Grade 10",
    ))
    out = t["propose_fields"].invoke({
        "fields": {"grade_applying_for": "Grade 10"},
        "evidence": "Grade 10",
    })
    assert out["ok"] is False
    assert out["rejected"]["grade_applying_for"] == "age_grade_mismatch"
    assert ctx.fields["grade_applying_for"] == "Grade 3"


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
