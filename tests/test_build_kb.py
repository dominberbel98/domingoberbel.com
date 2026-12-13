from __future__ import annotations

import json

import pytest

from scripts.build_kb import build, parse_frontmatter, render_entity


def _boom(*args, **kwargs):
    raise RuntimeError("simulated write failure")


# --- rendering ---------------------------------------------------------------


def test_render_entity_emits_frontmatter_with_id_and_category(sample_role):
    md = render_entity(sample_role, "role")
    meta, body = parse_frontmatter(md)
    assert meta["id"] == "role:data-equity"
    assert meta["category"] == "role"
    assert meta["title"]
    assert body.strip()


def test_render_entity_states_the_current_role_as_current(sample_role):
    md = render_entity(sample_role, "role")
    assert "current" in md.lower()


def test_render_entity_formats_dates_readably(sample_role):
    md = render_entity(sample_role, "role")
    assert "October 2025" in md
    assert "2025-10" not in md


def test_render_entity_includes_achievements_and_stack(sample_role):
    md = render_entity(sample_role, "role")
    assert "Power BI dashboards" in md
    assert "Python" in md


def test_render_entity_is_prose_not_dumped_yaml(sample_role):
    md = render_entity(sample_role, "role")
    body = parse_frontmatter(md)[1]
    assert "achievements:" not in body
    assert "stack:" not in body


# --- build -------------------------------------------------------------------


def test_build_emits_one_document_per_entity(small_profile, tmp_path):
    result = build(small_profile, tmp_path / "kb", tmp_path / "fe")
    assert len(result.documents) == len(small_profile.entity_ids())


def test_build_document_ids_match_entity_ids(small_profile, tmp_path):
    build(small_profile, tmp_path / "kb", tmp_path / "fe")
    ids = set()
    for doc in (tmp_path / "kb").glob("*.md"):
        ids.add(parse_frontmatter(doc.read_text(encoding="utf-8"))[0]["id"])
    assert ids == set(small_profile.entity_ids())


def test_build_is_deterministic(small_profile, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    build(small_profile, a, tmp_path / "fa")
    build(small_profile, b, tmp_path / "fb")
    files_a = sorted(p.relative_to(a) for p in a.rglob("*") if p.is_file())
    files_b = sorted(p.relative_to(b) for p in b.rglob("*") if p.is_file())
    assert files_a == files_b
    for rel in files_a:
        assert (a / rel).read_bytes() == (b / rel).read_bytes(), rel


def test_no_document_is_empty(real_profile, tmp_path):
    result = build(real_profile, tmp_path / "kb", tmp_path / "fe")
    for doc in result.documents:
        body = parse_frontmatter(doc.read_text(encoding="utf-8"))[1]
        assert body.strip(), f"{doc.name} has an empty body"


def test_vocabulary_excludes_hallucinated_terms(real_profile, tmp_path):
    """The production failure this whole block exists to prevent."""
    build(real_profile, tmp_path / "kb", tmp_path / "fe")
    vocab = json.loads((tmp_path / "kb" / "vocabulary.json").read_text(encoding="utf-8"))
    assert "MongoDB" not in vocab
    assert "MLOps" not in vocab
    assert "Data Equity" in vocab
    assert "Python" in vocab


def test_vocabulary_is_sorted(real_profile, tmp_path):
    build(real_profile, tmp_path / "kb", tmp_path / "fe")
    vocab = json.loads((tmp_path / "kb" / "vocabulary.json").read_text(encoding="utf-8"))
    assert vocab == sorted(vocab)


def test_build_writes_frontend_profile_json(real_profile, tmp_path):
    build(real_profile, tmp_path / "kb", tmp_path / "fe")
    data = json.loads((tmp_path / "fe" / "profile.json").read_text(encoding="utf-8"))
    assert len(data["certifications"]) == 6
    assert data["skills"]["programming"]
    assert data["meta"]["name"] == "Domingo Berbel"


def test_only_the_default_kb_publishes_to_the_default_backend(tmp_path, monkeypatch):
    from scripts import build_kb

    kb, backend = tmp_path / "kb", tmp_path / "backend"
    monkeypatch.setattr(build_kb, "DEFAULT_KB_DIR", kb)
    monkeypatch.setattr(build_kb, "DEFAULT_BACKEND_DIR", backend)
    monkeypatch.setattr(build_kb, "DEFAULT_FRONTEND_DIR", tmp_path / "fe")
    assert build_kb.main(["--kb-dir", str(tmp_path / "test-kb")]) == 0
    assert not backend.exists()
    assert build_kb.main([]) == 0
    for name in ("vocabulary.json", "profile_facts.json"):
        assert (backend / name).read_bytes() == (kb / name).read_bytes()


def test_frontend_certifications_keep_the_shape_the_ui_expects(real_profile, tmp_path):
    """Certificaciones.jsx reads these keys directly."""
    build(real_profile, tmp_path / "kb", tmp_path / "fe")
    data = json.loads((tmp_path / "fe" / "profile.json").read_text(encoding="utf-8"))
    for cert in data["certifications"]:
        assert set(cert) >= {"id", "title", "issuer", "date", "image", "skills"}
        assert isinstance(cert["skills"], list)


def test_certification_images_resolve_to_real_files(real_profile, repo_root):
    for cert in real_profile.certifications:
        if cert.image is None:
            continue
        path = repo_root / "frontend" / "public" / cert.image.lstrip("/")
        assert path.exists(), f"{cert.id} image missing: {path}"


def test_build_is_atomic_on_failure(real_profile, tmp_path, monkeypatch):
    out = tmp_path / "kb"
    monkeypatch.setattr("scripts.build_kb._write_vocabulary", _boom)
    with pytest.raises(RuntimeError):
        build(real_profile, out, tmp_path / "fe")
    assert not out.exists(), "a partial KB was left behind"


def test_build_replaces_a_previous_corpus_cleanly(small_profile, tmp_path):
    out = tmp_path / "kb"
    build(small_profile, out, tmp_path / "fe")
    stale = out / "stale-entity.md"
    stale.write_text("---\nid: gone\n---\nremoved entity\n", encoding="utf-8")
    build(small_profile, out, tmp_path / "fe")
    assert not stale.exists(), "stale document survived a rebuild"


def test_real_corpus_covers_every_category(real_profile, tmp_path):
    build(real_profile, tmp_path / "kb", tmp_path / "fe")
    categories = set()
    for doc in (tmp_path / "kb").glob("*.md"):
        categories.add(parse_frontmatter(doc.read_text(encoding="utf-8"))[0]["category"])
    assert categories == {
        "role", "education", "project", "certification", "languages", "narrative", "skills",
    }


# --- skills index and facts --------------------------------------------------
# The `skills:` list used to reach no document at all, so the assistant denied
# skills he lists. These pin where each kind of evidence comes from.


def _evidence(real_profile, skill):
    from scripts.build_kb import skill_evidence

    return {(e.entity_id, e.kind) for e in skill_evidence(real_profile)[skill]}


def test_every_listed_skill_reaches_a_document(real_profile, tmp_path):
    build(real_profile, tmp_path / "kb", tmp_path / "fe")
    corpus = " ".join(p.read_text(encoding="utf-8") for p in (tmp_path / "kb").glob("skills--*.md"))
    for skill in real_profile.skills.all():
        assert f"- {skill}." in corpus, skill


def test_skill_used_at_work_is_linked_to_the_role(real_profile):
    assert ("role:data-equity", "work") in _evidence(real_profile, "Azure")
    assert ("project:portfolio-chatbot", "project") in _evidence(real_profile, "Docker")


def test_certified_but_unused_skill_says_so(real_profile, tmp_path):
    assert _evidence(real_profile, "Snowflake") == {("certification:snowflake-snowpro", "certification")}
    build(real_profile, tmp_path / "kb", tmp_path / "fe")
    line = next(
        l for l in (tmp_path / "kb" / "skills--data.md").read_text(encoding="utf-8").splitlines()
        if l.startswith("- Snowflake.")
    )
    assert "No role or project in the profile uses it." in line


def test_skill_without_evidence_is_still_listed_not_denied(real_profile, tmp_path):
    assert _evidence(real_profile, "Linux") == set()
    build(real_profile, tmp_path / "kb", tmp_path / "fe")
    text = (tmp_path / "kb" / "skills--cloud.md").read_text(encoding="utf-8")
    assert "- Linux. Listed among his skills" in text


def test_short_acronyms_do_not_match_inside_words(real_profile):
    # "Git" must not be evidenced by "GitHub", nor "R" by an ordinary word.
    assert _evidence(real_profile, "Git") == set()
    assert _evidence(real_profile, "R") == {
        ("role:suministros-medina", "work"),
        ("project:global-meat-market-analysis", "project"),
    }


def test_facts_link_skills_to_the_correct_entities(real_profile):
    from scripts.build_kb import facts_payload

    skills = facts_payload(real_profile)["skills"]
    assert {e["id"] for e in skills["ETL pipelines"]["evidence"]} == {"role:data-equity"}
    assert {e["id"] for e in skills["BM25"]["evidence"]} == {"project:portfolio-chatbot"}
    for skill in ("Docker Compose", "Azure CLI"):
        assert {e["id"] for e in skills[skill]["evidence"]} == {"project:portfolio-chatbot"}
    assert {e["kind"] for e in skills["Tableau"]["evidence"]} == {"study"}


def test_facts_carry_the_current_role_dates_and_only_the_public_email(real_profile):
    from scripts.build_kb import facts_payload

    facts = facts_payload(real_profile)
    assert facts["current_role"] == "role:data-equity"
    assert facts["email"] == real_profile.meta.emails[0]
    assert "emails" not in facts
    certs = {c["id"]: c for c in facts["certifications"]}
    assert certs["certification:kaggle-advanced-sql"]["expires"] is None
    assert certs["certification:snowflake-snowpro"]["expires"] == "2027-10"
    assert facts["skills"]["Linux"]["evidence"] == []
