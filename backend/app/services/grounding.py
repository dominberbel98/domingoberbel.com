"""Detect fabricated entities in a generated answer.

Deliberately a closed-vocabulary test, not natural language inference. Block A
already knows every technology, employer, institution and credential in the
profile, because they are structured fields in `profile.yml` rather than prose.
Anything entity-shaped in an answer that appears neither in the retrieved context
nor in that vocabulary is something the model invented.

This catches fabricated *entities*, not fabricated *claims*: "led a team of
twelve" is built from ordinary words and passes. That is the accepted limit. The
failure that reached production was a fabricated entity — the deployed assistant
credited Domingo with MongoDB experience that appears in none of its sources —
and a cheap check that always runs is worth more than an expensive one needing a
second model call.

## Why the check is language-aware

The corpus is English and the assistant answers in the language it was asked in,
so a Spanish answer is a translation of English source text. Exact string matching
cannot follow that. Measured against the real model, a Spanish answer about his
education flagged ten terms — `Máster`, `Estadística Avanzada`, `Investigación de
Mercados`, `Grado` — every one a faithful translation of corpus content. Left
unfixed, that forces a regeneration on every Spanish question, doubling cost and
latency and risking a worse answer.

The asymmetry that makes this tractable: **technology and product names are not
translated.** MongoDB, Kubernetes, PostgreSQL and Terraform read the same in both
languages. Academic and descriptive phrases often get translated. In Spanish
we allow those multiword phrases while still checking acronyms and names
with internal capitals, including when they open a sentence.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from app.services.profile_facts import technology_candidates
from app.services.retrieval import RetrievalIndex

__all__ = ["GroundingResult", "attribution_mismatches", "check_answer", "extract_candidate_entities"]

# Capitalised words, optionally joined into a multiword name by connectors.
# "and" is deliberately not a connector: it merges genuinely separate entities
# ("MongoDB and Cassandra" as one term) far more often than it joins a real name.
# Joins are spaces only, never newlines: a heading and the line under it are not
# one name ("Certificaciones\nTiene la Databricks").
_PROPER_NOUN = re.compile(
    r"\b[A-Z][\w&+-]*(?:[ \t]+(?:de|del|la|of|the)[ \t]+[A-Z][\w&+-]*|[ \t]+[A-Z][\w&+-]*)*"
)

# Markdown the model puts in front of a sentence's first word: list markers,
# numbering, headings, bold and quotes. Left in place, it hid the opener from the
# sentence-initial test — "- **Motor de recomendación**" flagged "Motor" and
# forced a full regeneration of a correct answer.
_LINE_PREFIX = re.compile(r"^(?:[-*+>#]+\s+|\d+[.)]\s+|[*_`\"'(¿¡]+)+")

# Lowercase product names, but only where the shape is unambiguous: a dot or a
# digit ("node.js", "log4j", "python3"). A bare hyphen is NOT enough — English and
# Spanish write ordinary compounds that way ("day-to-day", "credit-risk",
# "machine-learning"), and treating those as product names produced far more
# false positives than real detections. Nothing is lost: genuinely hyphenated
# libraries like scikit-learn are declared in profile.yml, so they are in the
# vocabulary and would never be flagged, while the fabrications that matter
# (MongoDB, Kubernetes, PostgreSQL) are capitalised and caught by _PROPER_NOUN.
_TECH_SHAPE = re.compile(r"\b[a-z][a-z0-9]*(?:[-.][a-z0-9]*\d[a-z0-9]*|\.[a-z0-9]+)+\b")

_SPLIT_PARTS = re.compile(r"[\s.\-]+")

# Words that carry no entity meaning, so they never count as a fabrication.
# Accents are folded before lookup, so unaccented spellings match too.
_COMMON_WORDS = frozenset(
    """
    a about after all also am an and any are as at be been being both but by can could
    did do does doing during each for from further had has have having he her here
    hers him his how i if in into is it its me more most my no nor not of off on once
    one only or other our out over own same she should so some such than that the
    their them then there these they this those through to too under until up very was
    we were what when where which while who whom why will with within would you your
    domingo berbel
    ademas al algo alguna algunas alguno algunos ante antes aqui asi aun aunque bien
    cada casi como con contra cual cuales cuando de del desde donde dos durante el ella
    ellas ellos en entre era eran es esa ese eso esta estan estas este esto estos ha
    hace hacia han hasta hay incluso la las le les lo los mas me mi mientras mucho muy
    nada ni no nos o os otra otras otro otros para pero poco por porque pues que quien
    quienes se segun sea ser si sin sobre solo son su sus tambien tanto te tiene tienen
    toda todas todo todos tras tu tus un una unas uno unos y ya
    enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre
    diciembre lunes martes miercoles jueves viernes sabado domingo
    january february march april may june july august september october november
    december monday tuesday wednesday thursday friday saturday sunday
    spain madrid seville sevilla almeria berlin bratislava slovakia germany england
    espana espanol ingles english spanish european europe erasmus
    data scientist science
    master grado licenciatura ingenieria universidad titulacion asignatura asignaturas
    matricula honor calificacion calificaciones nota notas estadistica marketing
    formacion experiencia proyecto proyectos empresa trabajo puesto rol
    tfm tfg ai ia ml bi etl ux ui kpi kpis crm b2b b2c
    """.split()
)

# "Not only" and "no tiene problemas" can affirm experience with a product.
# Apply the same exclusions before and after the product name.
_DENIAL_EXCLUSIONS = (
    r"(?!\s+(?:only|just|solo|solamente|unicamente|(?:es|son)\s+lo\s+unico|"
    r"(?:(?:tiene|hay)\s+)?problemas?|problems?|trouble|dudas?|doubt)\b)"
)
_DENIAL = re.compile(
    r"(?:\b(?:no|not|never|neither|nor|without|none|cannot|nunca|ni|sin|tampoco|ningun|ninguna|ninguno)\b"
    r"|n['’]t\b)" + _DENIAL_EXCLUSIONS
)
_CLAUSE_BREAK = re.compile(r"—|\b(?:but|however|pero|sino|aunque|sin embargo)\b")
_COORDINATION = re.compile(r",|\b(?:and|or|y|o)\b", re.IGNORECASE)
# Words that can introduce a subject without making it the object of a verb:
# "Para Kubernetes y MongoDB no hay experiencia", "As for X and Y, neither is…".
# Accent-folded. A verb ("usa", "trabaja") is never here, so "trabaja con MongoDB
# y Kubernetes no consta" still flags MongoDB.
_TOPIC_WORDS = frozenset(
    """para sobre respecto de del a al en cuanto caso con el la los las lo su sus
    perfil tecnologias herramientas as for regarding to about in his the profile case
    of technologies tools both ambos ambas""".split()
)
# "Use" can also be a verb. Accept it only as part of the noun phrase.
_TOPIC_NOUN = re.compile(r"\b(?:el uso de|(?:his|the) use of)\b")
_NEGATED_PREDICATE = re.compile(
    r"[ \t]+(?:(?:itself|there (?:is|are))\s+)?"
    r"(?:no\b|not\b|tampoco\b|neither\b|ninguno\b|ninguna\b|"
    r"(?:is|are|was|were|does|do|has|have)(?:\s+not|n['’]t)\b)"
    + _DENIAL_EXCLUSIONS
)
# Keep a label with its negative predicate across sentence and clause splits.
_DENIED_LABEL = re.compile(r"[:—](?=" + _NEGATED_PREDICATE.pattern + r")")
_NAME_WORD = re.compile(r"\w+(?:[.-]\w+)*(?:\+\+|#)?")
_CONJUNCTIONS = frozenset({"and", "or", "nor", "y", "e", "o", "u", "ni"})

# Only a lowercase final s is plural. AWS and OS are distinct from AW and O.
_ACRONYM = re.compile(r"\b([A-Z][A-Z0-9]+)s?\b")

# Spanish morphology on accent-folded text. In a Spanish answer the model
# sometimes capitalises an ordinary word mid-sentence ("comercio Internacional"),
# which read as an entity and cost the sentence. Product names do not take these
# endings; the ambiguous ones (-ica, -a: Vertica, Kafka) are deliberately left out.
_SPANISH_WORD = re.compile(
    r"^[a-z]{3,}(?:al|ales|cion|ciones|ado|ada|ados|adas|ivo|iva|ivos|ivas|mente|idad|idades|encia|ancia)$"
)


def _fold(text: str) -> str:
    stripped = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in stripped if not unicodedata.combining(c))


@dataclass
class GroundingResult:
    ok: bool
    unsupported: list[str] = field(default_factory=list)


def _sentences(text: str) -> list[str]:
    """Sentences and list items, with leading markdown removed."""
    fragments = (_LINE_PREFIX.sub("", f.strip()) for f in re.split(r"(?<=[.!?:;])\s+|\n+", text))
    return [f for f in fragments if f]


def _has_internal_capital(word: str) -> bool:
    return any(c.isupper() for c in word[1:])


def _sentence_initial_terms(text: str) -> set[str]:
    """Words capitalised only because they open a sentence or a list item."""
    initials: set[str] = set()
    for fragment in _sentences(text):
        match = re.match(r"[A-Z][\w&+-]*", fragment)
        # A leading capital is grammatical. Internal capitals in MongoDB or
        # LLM still identify a name, including at the start of a list item.
        if match and not _has_internal_capital(match.group(0)):
            initials.add(_fold(match.group(0)))
    return initials


def _paired_names(question: str, answer_words: set[str]) -> set[str]:
    """Names on either side of a conjunction, independent of the question's verb.

    In "¿Utiliza Kubernetes y MongoDB?", Kubernetes may look like an ordinary
    sentence opener in the reply. Count it only if repeated as a name there.
    """
    groups = [_NAME_WORD.findall(part) for part in _COORDINATION.split(question)]
    capitals = {word.casefold(): word for word in answer_words if word[0].isupper()}
    paired: set[str] = set()
    for left, right in zip(groups, groups[1:]):
        if left and right:
            pair = (left[-1], right[0])
            # "¿Qué estudió y dónde?" must not turn "Estudió" into a product.
            if all(w[0].isupper() for w in pair) or all(w.casefold() in capitals for w in pair):
                paired.update(capitals[w.casefold()] for w in pair if w.casefold() in capitals)
    return paired


def _denial_before(before: str, after: str, asked_names: set[str]) -> bool:
    """Share a negation across a list of names, stopping at a new predicate."""
    parts = _COORDINATION.split(before)
    if _DENIAL.search(parts[-1]):
        return True
    # Check the whole item, even for one component of "AWS SageMaker".
    item = parts[-1] + " " + _COORDINATION.split(after, maxsplit=1)[0]
    for previous in reversed(parts[:-1]):
        if any(w not in asked_names for w in _NAME_WORD.findall(item)):
            break
        if _DENIAL.search(previous):
            return True
        item = previous
    return False


def _only_denied(term: str, text: str, asked_names: set[str]) -> bool:
    """Require a local denial for every mention of a visitor-supplied name.

    "He uses MongoDB, not Kubernetes" must not license both products. A
    negation after the name only counts in forms like "X is not listed".
    """
    name = re.compile(rf"(?<!\w){re.escape(_fold(term))}(?!\w)")
    # "- **X:** no consta", "- **X**: no consta" and "- X: no consta"
    # must all reach the same clause, regardless of Markdown or token splits.
    plain = _DENIED_LABEL.sub("", _fold(text.replace("**", "")))
    mentioned = False
    for sentence in _sentences(plain):
        for clause in _CLAUSE_BREAK.split(sentence):
            for match in name.finditer(clause):
                mentioned = True
                before, after = clause[: match.start()], clause[match.end() :]
                if _denial_before(before, after, asked_names):
                    continue
                # The whole subject must be a list of names. Splitting the
                # prefix at "and" would lose the verb in "he uses Azure and
                # MongoDB, Kubernetes is not listed". A comma can introduce a
                # new subject, as in "En su perfil, X e Y no constan".
                predicate = _NEGATED_PREDICATE.search(after)
                if not predicate:
                    return False
                # Check the lead even when the negation immediately follows
                # the name: "usa X no Y" is an assertion about X.
                lead = _TOPIC_NOUN.sub(" ", before.rsplit(",", 1)[-1])
                between = after[: predicate.start()]
                if any(
                    w not in asked_names and w not in _CONJUNCTIONS and w not in _TOPIC_WORDS
                    for w in _NAME_WORD.findall(lead)
                ) or any(
                    w not in asked_names and w not in _CONJUNCTIONS
                    for w in _NAME_WORD.findall(between)
                ):
                    return False
    return mentioned


def extract_candidate_entities(text: str) -> list[str]:
    """Pull entity-shaped strings out of a passage, in order of appearance."""
    if not text:
        return []

    initials = _sentence_initial_terms(text)
    found: list[str] = []
    seen: set[str] = set()

    for raw in _PROPER_NOUN.findall(text):
        term = raw.strip().strip(",.;:!?")
        if not term:
            continue
        folded = _fold(term)
        if folded in _COMMON_WORDS or folded in seen:
            continue
        # A single word appearing only sentence-initially is grammar, not an entity.
        if " " not in term and folded in initials:
            continue
        seen.add(folded)
        found.append(term)

    for raw in _TECH_SHAPE.findall(text):
        folded = _fold(raw)
        if folded in _COMMON_WORDS or folded in seen:
            continue
        seen.add(folded)
        found.append(raw)

    return found


def _parts(term: str) -> list[str]:
    return [p for p in _SPLIT_PARTS.split(term) if p and p not in {"de", "del", "la", "of", "the"}]


def check_answer(
    answer: str,
    retrieved_texts: list[str],
    vocabulary: frozenset[str],
    language: str = "en",
    question: str = "",
) -> GroundingResult:
    """Flag entities in `answer` supported by neither the context nor the profile.

    A term the visitor wrote in `question` is allowed only where the answer
    denies it ("there is no record of Kubernetes"), never where it asserts it.

    Returns ok when the vocabulary is empty: a failed vocabulary load should
    degrade to permissive rather than reject every answer the service produces.
    """
    if not answer.strip() or not vocabulary:
        return GroundingResult(ok=True)

    haystack = _fold(" ".join(retrieved_texts))
    allowed = {_fold(term) for term in vocabulary}
    # A compound can draw its parts from separate entries, e.g. "LLMs" and
    # "OpenAI API" support "LLM APIs". Preserve case until plural removal.
    acronyms = set(_ACRONYM.findall(" ".join([*retrieved_texts, *vocabulary])))
    asked = _fold(question)
    initials = _sentence_initial_terms(answer)
    translated = language != "en"

    def supported(term: str) -> bool:
        folded = _fold(term)
        if folded in allowed:
            return True
        acronym = _ACRONYM.fullmatch(term)
        if acronym:
            return acronym[1] in acronyms or bool(re.search(rf"\b{folded}\b", haystack))
        return folded in haystack

    unsupported: list[str] = []
    candidates = extract_candidate_entities(answer)
    # "Kubernetes lo usa en producción" looks like a grammatical opener.
    # A product explicitly queried by the visitor still needs evidence, even
    # at the start of a bullet or if the model changed its capitalisation.
    asked_names = set()
    if question:
        words = set(_NAME_WORD.findall(answer))
        folded_words = {word.casefold() for word in words}
        products = technology_candidates(question)
        products.extend(sorted(_paired_names(question, words)))
        for term in products:
            # Only distinctive casing (MongoDB, AWS) warrants matching a
            # lowercase echo. "Clientes" in a question can just mean clients.
            echoed = term in words or (_has_internal_capital(term) and term.casefold() in folded_words)
            if term in words:
                asked_names.add(_fold(term))
            if echoed and term not in candidates:
                candidates.append(term)
    for term in candidates:
        if supported(term):
            continue

        # In a translated answer, a multiword capitalised phrase is almost always
        # a rendering of English corpus text rather than an invention. Product
        # names, the class that matters, survive translation as single tokens.
        # Judged before the opener is stripped below, or "- Estadística Avanzada"
        # loses its first word and "Avanzada" is flagged on its own.
        if translated and " " in term:
            # Translations can contain acronyms but cannot justify a new one
            # or an unsupported product name such as "MongoDB APIs".
            if all(
                not _has_internal_capital(p) or supported(p) or _fold(p) in _COMMON_WORDS
                for p in _parts(term)
            ):
                continue
        if translated and _SPANISH_WORD.match(_fold(term)):
            continue

        # "Creating ETL": the opener of a sentence was glued to the name after
        # it. Judge the name alone.
        first, _, rest = term.partition(" ")
        if rest and _fold(first) in initials:
            term = rest
            if supported(term):
                continue

        folded = _fold(term)
        if (
            asked and re.search(rf"(?<!\w){re.escape(folded)}(?!\w)", asked)
            and _only_denied(term, answer, asked_names)
        ):
            continue

        # A compound whose every part is individually accounted for is a
        # rephrasing, not an invention: the model writes "machine-learning" and
        # "customer-scoring" for things the corpus spells with a space. A genuine
        # fabrication still fails, because a part is missing — "mongo-db" has no
        # "mongo".
        parts = _parts(term)
        if parts and all(supported(p) or _fold(p) in _COMMON_WORDS for p in parts):
            continue

        if term not in unsupported:
            unsupported.append(term)

    return GroundingResult(ok=not unsupported, unsupported=unsupported)


# The generated names are often much longer than what fits in a sentence.
# Only use a shorthand when its project exists in this version of the profile.
_PROJECT_ALIASES = {
    "project:tfm-tourism-recommender": ("TUI", "TFM", "master's thesis", "trabajo de fin de máster"),
    "project:portfolio-chatbot": (
        "portfolio", "portafolio", "chatbot", "asistente RAG", "RAG assistant"
    ),
    "project:laliga-dashboard": ("La Liga", "LaLiga"),
    "project:credit-scoring": ("credit scoring", "scoring crediticio"),
    "project:product-recommender": ("product recommender", "recomendador de productos"),
}

# A comparison can name a technology precisely to distinguish it from the
# one deployed. Only diagnostics skip these, never the entity check above.
_CONTRAST = re.compile(r"\b(?:rather than|instead of|en vez de|en lugar de)\b")


def _mentions(text: str, name: str) -> bool:
    return bool(name and re.search(rf"(?<!\w){re.escape(_fold(name))}(?!\w)", text))


def attribution_mismatches(
    answer: str, facts: dict[str, Any], index: RetrievalIndex
) -> list[tuple[str, str]]:
    """Diagnostic only. Co-occurrence does not prove a false attribution.

    Check single-entity statements against the whole index, including entries
    outside the retrieval window. Omit comparisons and explicit denials.
    """
    if not facts or not facts["skills"]:
        return []
    entities = [(r["id"], (r["company"], r.get("title", ""))) for r in facts["roles"]]
    entities.extend(
        (p["id"], (p["name"], *_PROJECT_ALIASES.get(p["id"], ())))
        for p in facts["projects"]
    )
    # Longest first so "Docker Compose" does not also count as "Docker".
    skills = {_fold(s): s for s in facts["skills"] if s}
    alternatives = "|".join(re.escape(s) for s in sorted(skills, key=len, reverse=True))
    mentions = re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)")
    mismatches = []
    for fragment in re.split(r"(?<=[.!?])\s+|\n+", answer):
        sentence = _fold(fragment).replace("’", "'")
        if not sentence or _DENIAL.search(sentence) or _CONTRAST.search(sentence):
            continue
        ids = {
            eid for eid, names in entities if any(_mentions(sentence, name) for name in names)
        }
        if len(ids) != 1:
            continue
        entity_id = ids.pop()
        doc = index.get(entity_id)
        if doc is None:
            continue  # Cannot rule out a literal mention in a missing entry.
        source = _fold(doc.text)
        for term in dict.fromkeys(mentions.findall(sentence)):
            skill = skills[term]
            evidence = facts["skills"][skill]["evidence"]
            if not any(e["id"] == entity_id for e in evidence) and not _mentions(source, skill):
                mismatches.append((entity_id, skill))
    return mismatches
