from __future__ import annotations

import pytest

from app.services.grounding import (
    attribution_mismatches,
    check_answer,
    extract_candidate_entities,
)
from app.services.retrieval import Document, RetrievalIndex
from scripts.build_kb import facts_payload

VOCAB = frozenset(
    {
        "Data Equity",
        "Suministros Medina",
        "Python",
        "PySpark",
        "SQL",
        "Snowflake",
        "Power BI",
        "scikit-learn",
        "Azure",
        "FastAPI",
        "Universidad Complutense de Madrid",
    }
)

CONTEXT = [
    "Domingo Berbel has been Data Scientist at Data Equity in Madrid since October 2025.",
    "Technologies used in this role: Python, SQL, PySpark, Power BI, scikit-learn and Azure.",
]


# --- extraction (pure) -------------------------------------------------------


def test_extract_ignores_sentence_initial_words():
    found = extract_candidate_entities("The model was trained. However it failed.")
    assert "The" not in found
    assert "However" not in found


def test_extract_finds_a_capitalised_technology_mid_sentence():
    assert "MongoDB" in extract_candidate_entities("He uses MongoDB for storage.")


def test_extract_finds_multiword_proper_nouns():
    found = extract_candidate_entities("He worked at Data Equity on dashboards.")
    assert "Data Equity" in found


def test_extract_ignores_common_english_capitals():
    found = extract_candidate_entities("He works on Monday and in January in Spain.")
    for word in ("Monday", "January"):
        assert word not in found


def test_extract_catches_dotted_lowercase_product_names():
    assert "node.js" in extract_candidate_entities("He uses node.js daily.")


def test_extract_ignores_plain_hyphenated_compounds():
    """A bare hyphen is how both languages write ordinary compounds. Treating them
    as product names caused far more false positives than real detections; legitimate
    hyphenated libraries are declared in profile.yml and so sit in the vocabulary."""
    found = extract_candidate_entities("He works day-to-day on credit-risk and machine-learning.")
    assert found == []


# --- check_answer ------------------------------------------------------------


def test_flags_a_fabricated_technology():
    """The exact production failure: MongoDB appears nowhere in the profile."""
    answer = (
        "Domingo applies expertise in Python, PySpark, SQL, Snowflake, MongoDB, "
        "and cloud infrastructure."
    )
    result = check_answer(answer, CONTEXT, VOCAB)
    assert not result.ok
    assert "MongoDB" in result.unsupported


def test_accepts_the_same_answer_without_the_fabrication():
    answer = "Domingo applies expertise in Python, PySpark, SQL and Snowflake."
    result = check_answer(answer, CONTEXT, VOCAB)
    assert result.ok, result.unsupported


def test_accepts_entities_present_in_the_vocabulary():
    answer = "He works at Data Equity building Power BI dashboards with scikit-learn."
    assert check_answer(answer, CONTEXT, VOCAB).ok


def test_accepts_entities_present_only_in_the_retrieved_context():
    """Context is authoritative even for terms absent from the vocabulary."""
    answer = "He has been in Madrid since October 2025."
    assert check_answer(answer, CONTEXT, VOCAB).ok


def test_does_not_flag_his_own_name():
    assert check_answer("Domingo Berbel is a Data Scientist.", CONTEXT, VOCAB).ok


def test_flags_a_fabricated_employer():
    result = check_answer("He previously worked at Globex Corporation.", CONTEXT, VOCAB)
    assert not result.ok
    assert any("Globex" in term for term in result.unsupported)


def test_is_permissive_when_the_vocabulary_is_empty():
    """A failed vocabulary load must not block every answer."""
    result = check_answer("He uses MongoDB.", CONTEXT, frozenset())
    assert result.ok


def test_reports_every_unsupported_term():
    answer = "He uses MongoDB and Cassandra in production."
    result = check_answer(answer, CONTEXT, VOCAB)
    assert {"MongoDB", "Cassandra"} <= set(result.unsupported)


def test_an_empty_answer_is_grounded():
    assert check_answer("", CONTEXT, VOCAB).ok


def test_does_not_flag_terms_differing_only_by_case():
    answer = "He uses python and fastapi."
    assert check_answer(answer, CONTEXT, VOCAB).ok


# --- false positives observed against the real model -------------------------


def test_hyphenated_compounds_of_known_words_are_not_fabrications():
    """gpt-5.6-luna writes 'machine-learning' and 'customer-scoring' for things the
    corpus spells with a space. Flagging them forced a regeneration that dropped
    real content from the answer."""
    context = [
        "Domingo Berbel has been Data Scientist at Data Equity since October 2025.",
        "Builds and ships data science for international clients.",
        "He builds customer scoring models with machine learning to optimise campaigns.",
        "He works on the orchestration and execution of AI agents for companies.",
    ]
    answer = (
        "He applies machine-learning to customer-scoring, works on AI-agent "
        "orchestration, and has a data-science background."
    )
    result = check_answer(answer, context, VOCAB)
    assert result.ok, result.unsupported


def test_a_hyphenated_fabrication_is_still_caught():
    result = check_answer("He uses Mongo-DB for storage.", CONTEXT, VOCAB)
    assert not result.ok
    assert any("Mongo" in term for term in result.unsupported)


# --- language awareness ------------------------------------------------------


SPANISH_CONTEXT = [
    "Domingo Berbel completed the Bachelor's in Marketing and Market Research at "
    "Universidad de Almeria. Advanced Statistics: 10 out of 10 — Matricula de Honor.",
    "Domingo Berbel completed the Master's in Data Science, Big Data & Business "
    "Analytics at Universidad Complutense de Madrid. Advanced Python: 10 out of 10.",
]


def test_a_spanish_answer_is_not_flagged_for_translating_corpus_terms():
    """Measured against the real model: a Spanish answer about his education
    flagged ten terms, every one a faithful translation of English corpus text."""
    answer = (
        "Domingo tiene un Máster en Data Science por la Universidad Complutense de "
        "Madrid y un Grado en Marketing e Investigación de Mercados. Obtuvo "
        "Matrícula de Honor en Estadística Avanzada y un 10 en Python Avanzado."
    )
    result = check_answer(answer, SPANISH_CONTEXT, VOCAB, language="es")
    assert result.ok, result.unsupported


def test_a_fabricated_technology_is_still_caught_in_a_spanish_answer():
    """Product names survive translation, so the class that matters stays covered."""
    answer = "Domingo utiliza MongoDB y Kubernetes en su trabajo diario."
    result = check_answer(answer, SPANISH_CONTEXT, VOCAB, language="es")
    assert not result.ok
    assert "MongoDB" in result.unsupported
    assert "Kubernetes" in result.unsupported


def test_spanish_sentence_openers_are_not_entities():
    answer = "Además trabaja en Madrid. También habla inglés. Sin embargo, no más."
    assert check_answer(answer, SPANISH_CONTEXT, VOCAB, language="es").ok


def test_hyphenated_common_words_are_not_entities():
    """'day-to-day' and 'credit-risk' both triggered pointless regenerations."""
    answer = "He works with data day-to-day on credit-risk models."
    assert check_answer(answer, CONTEXT, VOCAB).ok


def test_markdown_list_openers_are_not_entities():
    """'- **Motor de recomendación**' flagged 'Motor' and forced a regeneration
    of a correct Spanish answer in production."""
    answer = (
        "Proyectos destacados:\n\n"
        "- **Motor de recomendación** de productos.\n"
        "1. **Scoring** de crédito.\n"
        "### Certificaciones\n"
        "Tiene la certificación de Snowflake."
    )
    assert check_answer(answer, SPANISH_CONTEXT, VOCAB, language="es").ok


def test_a_name_does_not_span_a_line_break():
    found = extract_candidate_entities("He studied there.\nPython is his main language.")
    assert all("\n" not in term for term in found)


# --- questions, denials and glued openers ------------------------------------


def test_denying_a_technology_the_visitor_asked_about_is_grounded():
    """'Has he used Kubernetes?' must be answerable with 'no'."""
    answer = "There is no record of Kubernetes in his profile. He deploys on Azure."
    assert check_answer(answer, CONTEXT, VOCAB, question="Has he used Kubernetes?").ok


def test_a_spanish_denial_is_grounded_too():
    answer = "No consta que haya usado TensorFlow."
    assert check_answer(answer, CONTEXT, VOCAB, "es", question="¿Ha usado TensorFlow?").ok


def test_asserting_a_technology_the_visitor_asked_about_is_still_flagged():
    """Echoing the question is only safe as a denial: the visitor naming
    Kubernetes is not evidence that he used it."""
    answer = "Yes, he has used Kubernetes in production."
    result = check_answer(answer, CONTEXT, VOCAB, question="Has he used Kubernetes?")
    assert result.unsupported == ["Kubernetes"]


def test_a_term_the_visitor_did_not_ask_about_is_flagged_even_when_denied():
    answer = "He has not used Kubernetes."
    assert not check_answer(answer, CONTEXT, VOCAB, question="What does he deploy on?").ok


@pytest.mark.parametrize("language,question,answer", [
    ("es", "¿Sabe Kubernetes y MongoDB?", "Usa MongoDB, no Kubernetes."),
    ("es", "¿Sabe Kubernetes y MongoDB?", "No utiliza Azure, pero sí MongoDB."),
    ("es", "¿Sabe Kubernetes?", "- **Kubernetes** lo usa en producción."),
    ("es", "¿Usa MongoDB?", "No solo usa MongoDB."),
    ("es", "¿Usa MongoDB?", "Utiliza MongoDB sin problema."),
    ("es", "¿Usa MongoDB?", "Sin embargo sí usa MongoDB."),
    ("es", "¿Usa MongoDB?", "No usa Azure y trabaja con MongoDB."),
    ("en", "Does he know Kubernetes?", "Kubernetes is part of his stack."),
    ("en", "Has he used MongoDB?", "He uses mongodb daily."),
    ("en", "Does he use MongoDB?", "He uses not only MongoDB but also SQL."),
    ("en", "Does he use MongoDB?", "He does not use MongoDB at work but uses MongoDB at home."),
    ("en", "Does he know MongoDB?", "He does not use Mongo."),  # A substring is not the term.
    # A coordinated negation further on cannot cover a name used as an object.
    ("es", "¿Usa MongoDB o Docker?", "Usa MongoDB y Docker no aparece."),
    ("en", "Does he use MongoDB?", "He uses MongoDB and Kubernetes is not listed."),
    ("es", "¿Maneja Kubernetes y MongoDB o solo Azure?",
     "Trabaja con Azure y MongoDB, Kubernetes no figura."),
    ("en", "Does he use MongoDB or Kubernetes?",
     "He uses Azure and MongoDB, Kubernetes is not listed."),
    ("es", "¿Usa MongoDB?", "MongoDB y su uso no tienen límites."),
    ("es", "¿Usa MongoDB?", "MongoDB, en cambio no requiere licencia."),
    ("es", "¿Utiliza Kubernetes y MongoDB?", "Kubernetes lo usa a diario."),
    ("es", "¿Usa MongoDB?", "No usa Python y sí trabaja con Azure y MongoDB."),
    ("en", "Does he use MongoDB?", "He uses MongoDB not Azure."),
    ("es", "¿Usa MongoDB?", "- **MongoDB:** lo usa a diario."),
    ("es", "¿Usa MongoDB?", "- **MongoDB**: lo usa a diario."),
    # A verb before the name makes it an object, whatever is denied after it.
    ("es", "¿Usa MongoDB o Kubernetes?", "Trabaja con MongoDB y Kubernetes no consta."),
    ("es", "¿Usa MongoDB o Kubernetes?", "Para producción usa MongoDB y Kubernetes no consta."),
    ("es", "¿Usa MongoDB o Azure?", "Trabaja con MongoDB no con Azure."),
    ("es", "¿Usa MongoDB o Kubernetes?", "Con MongoDB y Kubernetes no tiene problemas."),
    ("es", "¿Usa MongoDB o Kubernetes?", "MongoDB y Kubernetes no son lo único que domina."),
    ("en", "Does he use MongoDB and Kubernetes?", "He uses MongoDB and Kubernetes, neither is documented."),
    ("en", "Does he use MongoDB?", "He does use MongoDB — not Azure."),
])
def test_visitor_terms_cannot_hide_in_an_opener_or_an_unrelated_denial(language, question, answer):
    assert not check_answer(answer, CONTEXT, VOCAB, language, question).ok


@pytest.mark.parametrize("language,question,answer", [
    ("es", "¿Sabe Kubernetes y MongoDB?", "No consta que use Kubernetes ni MongoDB."),
    ("es", "¿Usa MongoDB, Kubernetes o AWS?", "No menciona MongoDB, Kubernetes o AWS."),
    ("es", "¿Conoce MongoDB?", "**MongoDB** no figura en su perfil. Sí utiliza SQL."),
    ("en", "Does he know Kubernetes?", "Kubernetes isn't mentioned in his profile."),
    ("en", "Does he use MongoDB and Kubernetes?", "There is no record of MongoDB and Kubernetes."),
    ("en", "Does he have AWS experience?", "He uses Azure. However, AWS itself is not named."),
    # The negation after a coordinated subject (the live case that dropped a
    # correct denial and left "no puedo confirmar que los maneje." on its own).
    ("es", "¿Maneja Kubernetes y MongoDB o solo Azure?",
     "Kubernetes y MongoDB no aparecen en su perfil; sí usa Azure."),
    ("es", "¿Usa AWS SageMaker o Kubernetes?", "AWS SageMaker y Kubernetes no constan en el perfil."),
    ("en", "Does he use Kubernetes or MongoDB?", "Kubernetes and MongoDB are not documented."),
    ("en", "Does he use Kubernetes, MongoDB or AWS?", "Kubernetes, MongoDB and AWS are not listed."),
    ("es", "¿Maneja Kubernetes y MongoDB o solo Azure?",
     "En concreto:\n\n- **Kubernetes:** no aparece documentado.\n- **MongoDB:** no aparece documentado."),
    ("es", "¿Usa AWS SageMaker o Kubernetes?", "- AWS SageMaker: no consta en el perfil."),
    ("en", "Does he use MongoDB?", "- **MongoDB**: not documented."),
    ("es", "¿Usa Kubernetes y MongoDB?", "Kubernetes y MongoDB: no constan en su perfil."),
    ("es", "¿Usa Kubernetes y MongoDB?", "En su perfil, Kubernetes y MongoDB no constan."),
    ("es", "¿Utiliza Kubernetes y MongoDB?", "Kubernetes y MongoDB no aparecen en el perfil."),
    ("es", "¿Kubernetes y MongoDB?", "Kubernetes y MongoDB no constan."),
    ("es", "¿Usa kubernetes y mongodb?", "Kubernetes y MongoDB no constan."),
    ("es", "¿Usa MongoDB?", "En su perfil MongoDB no figura."),
    ("es", "¿Usa AWS SageMaker o MongoDB?", "No menciona MongoDB o AWS SageMaker."),
    # The exact sentence the live model wrote, three runs in a row: a topic
    # word ("Para") before the coordinated subject.
    ("es", "¿Maneja Kubernetes y MongoDB o solo Azure?",
     "Para **Kubernetes** y **MongoDB** no hay una experiencia documentada en el perfil."),
    ("es", "¿Maneja Kubernetes y MongoDB?", "En cuanto a Kubernetes y MongoDB, no hay experiencia documentada."),
    ("en", "Does he handle Kubernetes and MongoDB?", "As for Kubernetes and MongoDB, neither is documented."),
    ("en", "Does he handle Kubernetes and MongoDB, or only Azure?",
     "For **Kubernetes** and **MongoDB**, there is no documented professional experience."),
    ("es", "¿Usa MongoDB y Kubernetes?", "Respecto a MongoDB y Kubernetes, ninguna de las dos consta."),
    ("es", "¿Usa MongoDB y Kubernetes?", "El uso de MongoDB y Kubernetes no consta en el perfil."),
    ("en", "Does he use MongoDB and Kubernetes?", "His use of MongoDB and Kubernetes is not documented."),
    ("en", "Does he use MongoDB and Kubernetes?",
     "- **Kubernetes** — not documented.\n- **MongoDB** — not listed."),
])
def test_an_explicit_denial_can_still_name_the_requested_product(language, question, answer):
    assert check_answer(answer, CONTEXT, VOCAB, language, question).ok


@pytest.mark.parametrize("question,answer", [
    ("¿Sabe Inglés?", "Habla inglés con competencia profesional."),
    ("¿Ha trabajado con Clientes internacionales?", "Sí, ha trabajado con clientes internacionales."),
    ("¿Qué estudió y dónde?", "Estudió en Madrid."),
])
def test_visitor_capitalisation_does_not_make_an_ordinary_word_a_product(question, answer):
    assert check_answer(answer, CONTEXT, VOCAB, "es", question).ok


def test_an_acronym_plural_is_supported_by_its_singular():
    assert check_answer("He builds PySpark and SQL pipelines and APIs.",
                        CONTEXT + ["He exposes the model through an API."], VOCAB).ok


@pytest.mark.parametrize("term", ["LLM APIs", "LLMs", "LLM-APIs", "LLMs and APIs"])
def test_acronym_parts_can_come_from_different_sources(term):
    result = check_answer(f"He uses {term}.", ["The OpenAI API."], VOCAB | {"LLMs"})
    assert result.ok, result.unsupported


@pytest.mark.parametrize("language", ["en", "es"])
@pytest.mark.parametrize("term", ["XYZ APIs", "LLM XYZs", "AWS APIs", "MongoDB APIs"])
def test_compound_acronyms_still_require_evidence_for_each_part(term, language):
    result = check_answer(f"He uses {term}.", ["OpenAI API, LLMs, AW."], VOCAB, language)
    assert not result.ok


def test_an_acronym_is_not_supported_by_a_substring():
    assert not check_answer("He knows AWS.", ["He draws charts."], VOCAB).ok


def test_mixed_case_products_do_not_hide_at_the_start_of_a_list_item():
    assert not check_answer("Tools:\n- **MongoDB** in production.", CONTEXT, VOCAB).ok


def test_a_sentence_opener_glued_to_a_name_is_judged_on_the_name():
    """'Creating ETL connections' read as the entity 'Creating ETL'."""
    answer = "He works at Data Equity. Creating ETL connections is part of it."
    assert check_answer(answer, CONTEXT + ["ETL connections"], VOCAB).ok


def test_a_translated_list_item_keeps_its_multiword_name_whole():
    """Production, 2026-10-21: stripping the opener before the translation rule
    turned '- Estadística Avanzada' into a lone 'Avanzada' and dropped the line."""
    answer = (
        "Domingo estudió:\n\n"
        "- **Máster Oficial en Gestión Estratégica**, Universidad de Sevilla.\n"
        "  - Estadística Avanzada: **10/10**, Matrícula de Honor\n"
        "  - Python Avanzado: 10\n"
    )
    result = check_answer(answer, SPANISH_CONTEXT, VOCAB, language="es")
    assert result.ok, result.unsupported


def test_a_capitalised_spanish_word_is_not_an_entity():
    answer = "Trabajó en comercio Internacional y formación Avanzada con Python."
    assert check_answer(answer, SPANISH_CONTEXT, VOCAB, language="es").ok


def test_spanish_morphology_does_not_excuse_a_product_name():
    for product in ("MongoDB", "Kafka", "Vertica", "Kubernetes"):
        answer = f"Domingo utiliza {product} a diario."
        assert not check_answer(answer, SPANISH_CONTEXT, VOCAB, language="es").ok, product


@pytest.fixture
def attribution_index():
    return RetrievalIndex([
        Document("role:data-equity", "role", "Data Scientist", "Uses SQL and GitHub Actions."),
        Document("project:tfm-tourism-recommender", "project", "TFM with TUI", "Uses FastAPI."),
        Document("project:portfolio-chatbot", "project", "Portfolio RAG assistant", "Uses BM25."),
    ])


def test_attribution_identifies_one_project_even_if_named_twice(real_profile, attribution_index):
    text = "En el TFM con TUI usó **BM25** y FastAPI. En Data Equity utiliza Snowflake."
    assert attribution_mismatches(text, facts_payload(real_profile), attribution_index) == [
        ("project:tfm-tourism-recommender", "BM25"),
        ("role:data-equity", "Snowflake"),
    ]


@pytest.mark.parametrize("text", [
    "He uses Azure at Data Equity.",  # evidence in the structured index
    "He uses GitHub Actions at Data Equity.",  # literal mention, not Git
    "Snowflake is not listed at Data Equity.",
    "En Data Equity no consta el uso de Snowflake.",
    "He used BM25 in his portfolio and FastAPI in his TUI project.",
    "The Portfolio RAG assistant is a RAG system rather than a deep learning deployment.",
    "En el TFM utilizó FastAPI en lugar de Docker.",
    "En Data Equity usa Azure y en su asistente RAG usa Azure Container Apps.",
    "He has worked at Data Equity. His portfolio uses BM25.",
    "He used BM25 and Docker.",
])
def test_attribution_avoids_unsupported_inferences(text, real_profile, attribution_index):
    assert attribution_mismatches(text, facts_payload(real_profile), attribution_index) == []


def test_attribution_distinguishes_compound_skills(real_profile, attribution_index):
    text = "He used Docker Compose in the TUI project."
    assert attribution_mismatches(text, facts_payload(real_profile), attribution_index) == [
        ("project:tfm-tourism-recommender", "Docker Compose"),
    ]
