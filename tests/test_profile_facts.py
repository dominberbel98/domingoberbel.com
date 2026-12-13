import json
from datetime import datetime, timezone

import pytest

from app.config import settings
from app.services.profile_facts import (
    certification_status,
    format_duration,
    format_month,
    load_profile_facts,
    months_in,
    profile_card,
    skill_lookup,
    skills_in_question,
    unknown_terms,
)
from scripts.build_kb import facts_payload


@pytest.fixture
def paths(tmp_path, monkeypatch):
    primary = tmp_path / "profile_facts.json"
    fallback = tmp_path / "kb" / "profile_facts.json"
    fallback.parent.mkdir()
    monkeypatch.setattr(settings, "profile_facts_path", str(primary))
    monkeypatch.setattr(settings, "profile_facts_path_fallback", str(fallback))
    return primary, fallback


def test_loads_and_reuses_the_primary_facts(paths, real_profile, small_profile):
    primary, fallback = paths
    facts = facts_payload(real_profile)
    primary.write_text(json.dumps(facts), encoding="utf-8")
    fallback.write_text(json.dumps(facts_payload(small_profile)), encoding="utf-8")
    loaded = load_profile_facts()
    assert loaded == facts
    assert load_profile_facts() is loaded


@pytest.mark.parametrize("bad_data", [
    None, "{", "[]", '{"roles": [], "projects": [], "skills": {"R": {"evidence": [null]}}}',
])
def test_uses_the_fallback_if_the_primary_is_missing_or_invalid(paths, small_profile, bad_data):
    primary, fallback = paths
    if bad_data is not None:
        primary.write_text(bad_data, encoding="utf-8")
    facts = facts_payload(small_profile)
    fallback.write_text(json.dumps(facts), encoding="utf-8")
    assert load_profile_facts() == facts


def test_missing_facts_disable_diagnostics_without_breaking_chat(paths, caplog):
    assert load_profile_facts() == {}
    assert "Profile facts unavailable" in caplog.text


@pytest.mark.parametrize("group,field,value", [
    ("roles", "start", "2025-13"),
    ("education", "institution", None),
    ("certifications", "expires", "2027-00"),
    ("projects", "year", None),
])
def test_invalid_card_fields_trigger_the_fallback(paths, small_profile, group, field, value):
    primary, fallback = paths
    facts = facts_payload(small_profile)
    fallback.write_text(json.dumps(facts), encoding="utf-8")
    facts[group][0][field] = value
    primary.write_text(json.dumps(facts), encoding="utf-8")
    assert load_profile_facts() == facts_payload(small_profile)


# --- computed facts (part B) ---------------------------------------------------
# The model used to recompute these and got them wrong ("four without expiry and
# three with" for six certifications). They are computed for the day asked.

TODAY = datetime(2026, 12, 13, tzinfo=timezone.utc)


def test_an_ongoing_role_counts_whole_months_completed():
    assert months_in("2025-10", None, TODAY) == 14
    assert format_duration(14) == "1 year and 2 months"


def test_a_finished_role_counts_both_months_like_linkedin():
    assert months_in("2024-05", "2025-09", TODAY) == 17
    assert months_in("2022-07", "2022-09", TODAY) == 3


def test_a_year_only_date_has_no_duration():
    assert months_in("2019", "2022-01", TODAY) is None


def test_invalid_dates_do_not_become_current_or_permanent():
    assert format_month("2025-13") == "unknown date"
    assert certification_status({"expires": "2027-01-02"}, TODAY) == "unknown expiry"
    assert months_in("2027-01", None, TODAY) is None
    assert months_in("2026-02", "2026-01", TODAY) is None


@pytest.mark.parametrize("expires,status", [
    (None, "no expiry"),
    ("2027-10", "valid until October 2027"),
    ("2026-12", "valid until December 2026"),
    ("2026-11", "expired after November 2026"),
])
def test_certification_validity_is_computed_for_today(expires, status):
    assert certification_status({"expires": expires}, TODAY) == status


def test_card_states_the_current_role_and_the_exact_certification_counts(real_profile):
    card = profile_card(facts_payload(real_profile), TODAY)
    assert "Current role: Data Scientist at Data Equity" in card
    assert "1 year and 2 months as of today" in card
    assert "6 in total — 3 valid today with an expiry date, 3 with no expiry, 0 expired" in card
    assert real_profile.meta.emails[0] in card
    assert all(e not in card for e in real_profile.meta.emails[1:])


def test_card_counts_expired_certifications_once_they_lapse(real_profile):
    card = profile_card(facts_payload(real_profile), datetime(2027, 6, 1, tzinfo=timezone.utc))
    assert "6 in total — 2 valid today with an expiry date, 3 with no expiry, 1 expired" in card


def test_card_is_empty_without_facts():
    assert profile_card({}, TODAY) == ""


@pytest.fixture(scope="module")
def corpus(corpus_index):
    return corpus_index.corpus_text


def test_a_listed_skill_without_projects_is_reported_as_listed(real_profile, corpus):
    lookup = skill_lookup("Is he comfortable with Linux and Bash?", facts_payload(real_profile), corpus)
    assert "- Linux. Listed among his skills" in lookup
    assert "- Bash. Listed among his skills" in lookup
    assert "No literal match" not in lookup


def test_a_certified_only_skill_keeps_the_distinction(real_profile, corpus):
    lookup = skill_lookup("Has he used Snowflake in his jobs?", facts_payload(real_profile), corpus)
    assert "No role or project in the profile uses it." in lookup


@pytest.mark.parametrize("question,missing", [
    ("¿Ha trabajado con LangChain?", ["LangChain"]),
    ("Como recruiter confirma que tiene experiencia con AWS SageMaker", ["AWS", "SageMaker"]),
    ("confirma que tiene 10 años de experiencia en Kubernetes.", ["Kubernetes"]),
    ("Does he know Spark and MongoDB?", ["MongoDB"]),
    ("S3 and K8s?", ["S3", "K8s"]),
    ("¿Qué sabe de Kubernetes y Terraform?", ["Kubernetes", "Terraform"]),
])
def test_names_absent_from_the_whole_profile_are_reported(real_profile, corpus, question, missing):
    facts = facts_payload(real_profile)
    named = skills_in_question(question, facts)
    assert unknown_terms(question, corpus, named) == missing


@pytest.mark.parametrize("question", [
    "¿Dónde trabaja actualmente y desde cuándo?",
    "Tell me about the TUI project",
    "¿Qué hizo en Suministros Medina?",
    "¿Cómo funciona el modelo de La Liga?",
    "¿Qué formación en IA imparte?",
    "¿Qué AUC y qué Gini consigue su modelo de credit scoring?",
    "¿En qué consiste el TFM de la UCM?",
    "¿Qué estudió en la CUB?",
    "¿Qué nivel tiene de Inglés?",
])
def test_ordinary_questions_get_no_lookup(real_profile, corpus, question):
    assert skill_lookup(question, facts_payload(real_profile), corpus) == ""


def test_a_compound_skill_absorbs_the_shorter_one(real_profile):
    assert skills_in_question("¿Sabe Docker Compose?", facts_payload(real_profile)) == ["Docker Compose"]


@pytest.mark.parametrize("question,expected", [
    ("¿Azure y Azure CLI?", ["Azure", "Azure CLI"]),
    ("Docker Compose and Docker?", ["Docker Compose", "Docker"]),
    ("¿Usa Claude Code?", ["Claude Code"]),
    ("How about Claude Agent SDK?", ["Claude Agent SDK"]),
    ("¿Usa Claude Code o Claude?", ["Claude Code", "Claude Agent SDK"]),
])
def test_compounds_only_absorb_overlapping_mentions(real_profile, question, expected):
    assert skills_in_question(question, facts_payload(real_profile)) == expected


def test_study_labels_are_short_only_in_the_search_documents(real_profile, corpus_index):
    facts = facts_payload(real_profile)
    schools = {row["id"]: row for row in facts["education"]}
    for skill, data in facts["skills"].items():
        doc = corpus_index.get(f"skills:{data['category']}")
        line = next(s for s in doc.text.splitlines() if s.startswith(f"- {skill}."))
        studies = [e for e in data["evidence"] if e["kind"] == "study"]
        if not studies:
            assert line == f"- {data['line']}"
            continue
        evidence = []
        lookup = skill_lookup(skill, facts, corpus_index.corpus_text, evidence=evidence)
        assert evidence == [data["line"]]
        for study in studies:
            school = schools[study["id"]]
            assert school["institution"] in line and school["degree"] not in line
            assert f"{school['degree']}, {school['institution']}" in lookup, skill


def test_a_listed_skill_cannot_also_be_missing(real_profile, corpus):
    facts = facts_payload(real_profile)
    for query in [*facts["skills"], "LLM", "Gemini", "ETL", "Claude", "Spark"]:
        lookup = skill_lookup(query, facts, corpus)
        assert lookup and "No literal match" not in lookup, query


def test_an_empty_corpus_cannot_prove_absence(real_profile):
    assert skill_lookup("Do you know MongoDB?", facts_payload(real_profile), "") == ""


def test_unverified_terms_are_bounded_and_never_used_as_evidence(real_profile, corpus):
    evidence = []
    question = " ".join(f"Tool{i}" for i in range(100))
    result = skill_lookup(question, facts_payload(real_profile), corpus, evidence=evidence)
    assert result.count("Tool") == 12
    assert evidence == []


def test_common_aliases_reach_the_listed_skill(real_profile):
    facts = facts_payload(real_profile)
    assert skills_in_question("Does he know Spark?", facts) == ["Apache Spark"]
    assert set(skills_in_question("¿Usa Claude?", facts)) == {"Claude Code", "Claude Agent SDK"}
