#!/usr/bin/env python3
"""Generate everything downstream of `data/profile.yml`.

    data/profile.yml
          ├──→ data/kb/*.md                       one document per entity, for retrieval
          ├──→ data/kb/vocabulary.json            allowed proper nouns, for groundedness
          ├──→ data/kb/profile_facts.json         dates, ids and the skills index, for the service
          └──→ frontend/public/data/profile.json  certifications + skills, for the UI

The vocabulary and the facts are also written into `backend/`, the Docker
build context.

Usage:
    python scripts/build_kb.py            # validate and write
    python scripts/build_kb.py --check    # validate and report, write nothing

The rendered documents are what gets embedded and what the model reads, so they
are written as prose rather than dumped YAML — a key-value dump retrieves badly
and reads worse in an answer.

Generation is deterministic (same input, byte-identical output) and atomic
(builds into a temp directory and moves it into place only on full success), so
a failed run can never leave a half-written corpus for the backend to load.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
# `backend` on the path so this imports `app.profile_schema` — the same name the
# container uses. Importing it as `backend.app.profile_schema` here and `app.
# profile_schema` there would give two distinct module objects for one file.
for _path in (REPO_ROOT, REPO_ROOT / "backend"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from app.profile_schema import (  # noqa: E402
    Certification,
    Education,
    Profile,
    ProfileError,
    Project,
    Role,
    load_profile,
)

DEFAULT_PROFILE = REPO_ROOT / "data" / "profile.yml"
DEFAULT_KB_DIR = REPO_ROOT / "data" / "kb"
DEFAULT_FRONTEND_DIR = REPO_ROOT / "frontend" / "public" / "data"

# Docker builds from backend/ and cannot read data/kb/ directly.
DEFAULT_BACKEND_DIR = REPO_ROOT / "backend"

_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


@dataclass
class BuildResult:
    documents: list[Path] = field(default_factory=list)
    vocabulary_size: int = 0
    frontend_file: Path | None = None


# ── formatting helpers ──────────────────────────────────────────────────────


def format_date(value: str | None, *, fallback: str = "present") -> str:
    """'2025-10' → 'October 2025'; '2025' → '2025'; None → fallback."""
    if value is None:
        return fallback
    parts = value.split("-")
    if len(parts) == 1:
        return parts[0]
    return f"{_MONTHS[int(parts[1]) - 1]} {parts[0]}"


def format_date_short(value: str | None) -> str | None:
    """'2025-10' → 'Oct 2025'. The UI is dense by design; long months break it."""
    if value is None:
        return None
    parts = value.split("-")
    if len(parts) == 1:
        return parts[0]
    return f"{_MONTHS[int(parts[1]) - 1][:3]} {parts[0]}"


def _period(start: str, end: str | None) -> str:
    if end is None:
        return f"from {format_date(start)} to the present"
    return f"from {format_date(start)} to {format_date(end)}"


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items)


def _join(items: list[str]) -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + f" and {items[-1]}"


def _slug(entity_id: str) -> str:
    """'role:data-equity' → 'role--data-equity' (a safe filename)."""
    return entity_id.replace(":", "--")


def _frontmatter(entity_id: str, category: str, title: str) -> str:
    # Hand-rolled rather than yaml.dump so key order is fixed and output is
    # byte-stable across PyYAML versions.
    safe_title = title.replace('"', "'")
    return f'---\nid: {entity_id}\ncategory: {category}\ntitle: "{safe_title}"\n---\n'


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Split a rendered document into its frontmatter mapping and its body."""
    if not text.startswith("---\n"):
        return {}, text
    _, raw, body = text.split("---\n", 2)
    meta: dict[str, str] = {}
    for line in raw.splitlines():
        if not line.strip():
            continue
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip().strip('"')
    return meta, body


# ── per-category rendering ──────────────────────────────────────────────────


def _render_role(role: Role) -> tuple[str, str]:
    title = f"{role.title} at {role.company}"
    lines = [f"# {title}", ""]
    tense = "has been" if role.is_current else "was"
    current = " This is his current role." if role.is_current else ""
    lines.append(
        f"Domingo Berbel {tense} {role.title} at {role.company} in {role.location}, "
        f"{_period(role.start, role.end)}.{current}"
    )
    lines += ["", role.summary]
    if role.achievements:
        heading = "What he does in this role" if role.is_current else "What he did in this role"
        lines += ["", f"{heading}:", "", _bullets(role.achievements)]
    if role.stack:
        lines += ["", f"Technologies used in this role: {_join(role.stack)}."]
    return title, "\n".join(lines) + "\n"


def _render_education(edu: Education) -> tuple[str, str]:
    title = f"{edu.degree} — {edu.institution}"
    lines = [f"# {title}", ""]
    where = f" in {edu.location}" if edu.location else ""
    verb = "has been studying" if edu.end is None else "completed"
    lines.append(
        f"Domingo Berbel {verb} the {edu.degree} at {edu.institution}{where}, "
        f"{_period(edu.start, edu.end)}."
    )
    if edu.notes:
        lines += ["", edu.notes]
    if edu.grades:
        lines += ["", "Grades achieved:", ""]
        for grade in edu.grades:
            score = f"{grade.score:g}"
            distinction = f" — {grade.distinction}" if grade.distinction else ""
            lines.append(f"- {grade.subject}: {score} out of 10{distinction}")
    if edu.honours:
        lines += ["", "Honours and distinctions:", "", _bullets(edu.honours)]
    return title, "\n".join(lines) + "\n"


def _render_project(project: Project) -> tuple[str, str]:
    title = f"{project.name} ({project.year})"
    lines = [f"# {title}", "", project.summary]
    lines += ["", "The problem it addressed:", "", project.problem]
    lines += ["", "How he built it:", "", project.approach]
    lines += ["", "The outcome:", "", project.outcome]
    if project.stack:
        lines += ["", f"Technologies used: {_join(project.stack)}."]
    if project.repo:
        lines += ["", f"Source code: {project.repo}"]
    if project.live_url:
        lines.append(f"Live at: {project.live_url}")
    return title, "\n".join(lines) + "\n"


def _render_certification(cert: Certification) -> tuple[str, str]:
    title = f"{cert.title} — {cert.issuer}"
    lines = [f"# {title}", ""]
    validity = (
        f" It is valid until {format_date(cert.expires)}."
        if cert.expires
        else " It does not expire."
    )
    lines.append(
        f"Domingo Berbel earned the {cert.title} certification from {cert.issuer} "
        f"in {format_date(cert.date)}.{validity}"
    )
    if cert.skills:
        lines += ["", f"Skills covered by this certification: {_join(cert.skills)}."]
    return title, "\n".join(lines) + "\n"


def _render_languages(profile: Profile) -> tuple[str, str]:
    title = "Spoken languages"
    lines = [f"# {title}", "", "The languages Domingo Berbel speaks and at what level:", ""]
    for lang in profile.languages:
        lines.append(f"- {lang.language} — {lang.level}.")
    for lang in profile.languages:
        if lang.evidence:
            lines += ["", f"On his {lang.language}: {lang.evidence}"]
    return title, "\n".join(lines) + "\n"


def _render_narrative(key: str, text: str) -> tuple[str, str]:
    title = key.replace("_", " ").capitalize()
    return title, f"# {title}\n\n{text}\n"


# ── skills index ────────────────────────────────────────────────────────────
# `skills:` is the one part of the profile no entity document carried, so the
# assistant denied skills he lists (Linux, Bash, Docker Compose…) for want of a
# retrievable sentence. Each skill is rendered with where the profile shows it,
# kept apart by kind: having a certification in something is not having used it
# at work, and the answer has to be able to say which.

_SKILL_GROUP_TITLES = {
    "programming": "Programming languages",
    "data": "Data engineering and data platforms",
    "cloud": "Cloud, DevOps and tooling",
    "ml": "Machine learning and AI",
    "bi": "BI and data visualisation",
    "web": "Web development and APIs",
}

# A skill whose listed name never appears verbatim in the text that evidences
# it: "ETL pipelines" is what he lists, "ETL connections" is what the role says.
_SKILL_ALIASES = {"ETL pipelines": ("ETL",)}

# Evidence kinds, in the order they are rendered.
_EVIDENCE_KINDS = (
    ("work", "Work"),
    ("project", "Projects"),
    ("study", "Studies"),
    ("certification", "Certifications"),
)


@dataclass(frozen=True)
class Evidence:
    """One place the profile shows a skill: an entity id, a label and its kind."""

    entity_id: str
    label: str
    kind: str
    # Shorter wording for the skills documents. A degree name repeated on every
    # line ("Master's in Data Science, Big Data & ...") outweighed the role
    # documents in keyword search for "experiencia en Data Science".
    doc_label: str = ""


@dataclass(frozen=True)
class SkillGroup:
    """One `skills:` category with the evidence found for each of its skills."""

    key: str
    title: str
    skills: tuple[tuple[str, tuple[Evidence, ...]], ...]


def _mentions(skill: str, text: str) -> bool:
    """Whether `text` names `skill` as a whole term.

    Case-insensitive, except for short acronyms (R, SQL, Git…), where a
    lowercase match would be an ordinary word or part of one.
    """
    flags = 0 if len(skill) <= 3 else re.IGNORECASE
    return re.search(rf"(?<![\w-]){re.escape(skill)}(?![\w-])", text, flags) is not None


def _role_label(role: Role) -> str:
    current = " (current role)" if role.is_current else ""
    return f"{role.title} at {role.company}{current}"


def skill_evidence(profile: Profile) -> dict[str, tuple[Evidence, ...]]:
    """Every listed skill → where the profile shows it, deterministically ordered.

    An entity counts when its own stack or skills list names the skill, or when
    its text does. Narratives are left out on purpose: they describe how he
    works, not what he used where.
    """
    sources: list[tuple[Evidence, list[str], str]] = []
    for role in profile.roles:
        text = " ".join([role.summary, *role.achievements])
        sources.append((Evidence(f"role:{role.id}", _role_label(role), "work"), role.stack, text))
    for project in profile.projects:
        text = " ".join([project.summary, project.problem, project.approach, project.outcome])
        label = f"{project.name} ({project.year})"
        sources.append((Evidence(f"project:{project.id}", label, "project"), project.stack, text))
    for edu in profile.education:
        text = " ".join(
            [edu.degree, edu.notes or "", *edu.honours, *(g.subject for g in edu.grades)]
        )
        label = f"{edu.degree}, {edu.institution}"
        evidence = Evidence(f"education:{edu.id}", label, "study", doc_label=edu.institution)
        sources.append((evidence, [], text))
    for cert in profile.certifications:
        label = f"{cert.title} ({cert.issuer})"
        sources.append(
            (Evidence(f"certification:{cert.id}", label, "certification"), cert.skills, cert.title)
        )

    index: dict[str, tuple[Evidence, ...]] = {}
    for category in profile.skills.CATEGORIES:
        for skill in getattr(profile.skills, category):
            index[skill] = tuple(
                evidence
                for evidence, listed, text in sources
                if skill in listed
                or any(_mentions(term, text) for term in (skill, *_SKILL_ALIASES.get(skill, ())))
            )
    return index


def skill_groups(profile: Profile) -> list[SkillGroup]:
    evidence = skill_evidence(profile)
    return [
        SkillGroup(
            key=category,
            title=_SKILL_GROUP_TITLES.get(category, category.capitalize()),
            skills=tuple((s, evidence[s]) for s in getattr(profile.skills, category)),
        )
        for category in profile.skills.CATEGORIES
        if getattr(profile.skills, category)
    ]


def _render_skill_line(skill: str, evidence: tuple[Evidence, ...], *, short: bool = False) -> str:
    """One skill and where the profile shows it.

    `short` is for the search documents: there the study is named by its
    institution only. The facts keep the full degree for the skill lookup.
    """
    if not evidence:
        return (
            f"- {skill}. Listed among his skills; the profile does not tie it to a "
            "specific role, project, course or certification."
        )
    parts = []
    for kind, heading in _EVIDENCE_KINDS:
        labels = list(dict.fromkeys(
            (e.doc_label if short else "") or e.label for e in evidence if e.kind == kind
        ))
        if labels:
            parts.append(f"{heading}: {'; '.join(labels)}.")
    if not any(e.kind in ("work", "project") for e in evidence):
        parts.append("No role or project in the profile uses it.")
    return f"- {skill}. " + " ".join(parts)


def _render_skill_group(group: SkillGroup) -> tuple[str, str]:
    title = f"{group.title} skills" if not group.title.endswith("skills") else group.title
    lines = [
        f"# {title}",
        "",
        f"Skills Domingo Berbel lists under {group.title}, each with where the profile "
        "shows it: in his work, his projects, his studies or his certifications.",
        "",
        *(_render_skill_line(skill, evidence, short=True) for skill, evidence in group.skills),
    ]
    return title, "\n".join(lines) + "\n"


# ── public rendering entry point ────────────────────────────────────────────


def render_entity(entity: Any, category: str) -> str:
    """Render one entity as a Markdown document with frontmatter.

    Pure: no I/O, so it is unit-testable on its own.
    """
    if category == "role":
        title, body = _render_role(entity)
        entity_id = f"role:{entity.id}"
    elif category == "education":
        title, body = _render_education(entity)
        entity_id = f"education:{entity.id}"
    elif category == "project":
        title, body = _render_project(entity)
        entity_id = f"project:{entity.id}"
    elif category == "certification":
        title, body = _render_certification(entity)
        entity_id = f"certification:{entity.id}"
    elif category == "languages":
        title, body = _render_languages(entity)
        entity_id = "languages:spoken"
    elif category == "narrative":
        key, text = entity
        title, body = _render_narrative(key, text)
        entity_id = f"narrative:{key}"
    elif category == "skills":
        title, body = _render_skill_group(entity)
        entity_id = f"skills:{entity.key}"
    else:
        raise ValueError(f"unknown category: {category}")

    return _frontmatter(entity_id, category, title) + "\n" + body


def iter_entities(profile: Profile) -> list[tuple[Any, str]]:
    """Every entity paired with its category, in document order."""
    out: list[tuple[Any, str]] = []
    out += [(r, "role") for r in profile.roles]
    out += [(e, "education") for e in profile.education]
    out += [(p, "project") for p in profile.projects]
    out += [(c, "certification") for c in profile.certifications]
    out.append((profile, "languages"))
    out += [(item, "narrative") for item in profile.narrative.items()]
    out += [(group, "skills") for group in skill_groups(profile)]
    return out


# ── writing ─────────────────────────────────────────────────────────────────


def _write_vocabulary(profile: Profile, path: Path) -> int:
    vocab = sorted(profile.vocabulary())
    path.write_text(json.dumps(vocab, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return len(vocab)


def facts_payload(profile: Profile) -> dict[str, Any]:
    """Structured facts for the service, which has no access to the YAML.

    Dates keep their original precision ('YYYY' or 'YYYY-MM'). Tenures, validity and
    counts depend on the day of the question, so the service computes them
    rather than this build baking in a date that goes stale.

    Only the first email is carried: it is the public, professional address,
    the same one the site links to.
    """
    current = profile.current_role()
    evidence = skill_evidence(profile)
    return {
        "name": profile.meta.name,
        "headline": profile.meta.headline,
        "location": profile.meta.location,
        "linkedin": profile.meta.linkedin,
        "github": profile.meta.github,
        "email": profile.meta.emails[0] if profile.meta.emails else None,
        "current_role": f"role:{current.id}",
        "roles": [
            {
                "id": f"role:{r.id}",
                "title": r.title,
                "company": r.company,
                "location": r.location,
                "start": r.start,
                "end": r.end,
            }
            for r in profile.roles
        ],
        "education": [
            {
                "id": f"education:{e.id}",
                "degree": e.degree,
                "institution": e.institution,
                "start": e.start,
                "end": e.end,
            }
            for e in profile.education
        ],
        "projects": [
            {"id": f"project:{p.id}", "name": p.name, "year": p.year} for p in profile.projects
        ],
        "certifications": [
            {
                "id": f"certification:{c.id}",
                "title": c.title,
                "issuer": c.issuer,
                "date": c.date,
                "expires": c.expires,
            }
            for c in profile.certifications
        ],
        "skills": {
            skill: {
                "category": category,
                # The same sentence the skills document carries, so the
                # service's skill lookup cannot drift from the corpus wording.
                "line": _render_skill_line(skill, evidence[skill])[2:],
                "evidence": [
                    {"id": e.entity_id, "label": e.label, "kind": e.kind}
                    for e in evidence[skill]
                ],
            }
            for category in profile.skills.CATEGORIES
            for skill in getattr(profile.skills, category)
        },
        "languages": [
            {"language": lang.language, "level": lang.level} for lang in profile.languages
        ],
    }


def _write_facts(profile: Profile, path: Path) -> None:
    path.write_text(
        json.dumps(facts_payload(profile), indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def _frontend_payload(profile: Profile) -> dict[str, Any]:
    """Only what the UI actually renders. Not a dump of the whole profile."""
    return {
        "meta": {
            "name": profile.meta.name,
            "headline": profile.meta.headline,
            "location": profile.meta.location,
            "linkedin": profile.meta.linkedin,
            "github": profile.meta.github,
        },
        "certifications": [
            {
                "id": c.id,
                "title": c.title,
                "issuer": c.issuer,
                "date": format_date_short(c.date),
                "expires": format_date_short(c.expires),
                "image": c.image,
                "skills": list(c.skills),
            }
            for c in profile.certifications
        ],
        "skills": {category: list(getattr(profile.skills, category)) for category in profile.skills.CATEGORIES},
        "languages": [
            {"language": lang.language, "level": lang.level} for lang in profile.languages
        ],
    }


def build(
    profile: Profile, out_dir: Path, frontend_dir: Path, *, backend_dir: Path | None = None
) -> BuildResult:
    """Generate the corpus, vocabulary, facts and frontend payload.

    A temporary corpus (including a test fixture) must never overwrite the
    deployed profile. Only publish backend copies to an explicit destination.
    """
    out_dir = Path(out_dir)
    frontend_dir = Path(frontend_dir)
    tmp_dir = out_dir.parent / f".{out_dir.name}.tmp"

    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True)

    try:
        written: list[str] = []
        for entity, category in iter_entities(profile):
            text = render_entity(entity, category)
            entity_id = parse_frontmatter(text)[0]["id"]
            (tmp_dir / f"{_slug(entity_id)}.md").write_text(text, encoding="utf-8")
            written.append(_slug(entity_id))

        vocabulary_size = _write_vocabulary(profile, tmp_dir / "vocabulary.json")
        _write_facts(profile, tmp_dir / "profile_facts.json")

        frontend_dir.mkdir(parents=True, exist_ok=True)
        frontend_file = frontend_dir / "profile.json"
        frontend_file.write_text(
            json.dumps(_frontend_payload(profile), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        if backend_dir is not None:
            backend_dir.mkdir(parents=True, exist_ok=True)
            for name in ("vocabulary.json", "profile_facts.json"):
                shutil.copyfile(tmp_dir / name, backend_dir / name)
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    # Swap in. rmtree-then-replace leaves a brief window with no corpus, which is
    # acceptable for a build step and avoids merging stale documents into a new run.
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    os.replace(tmp_dir, out_dir)

    return BuildResult(
        documents=[out_dir / f"{name}.md" for name in written],
        vocabulary_size=vocabulary_size,
        frontend_file=frontend_dir / "profile.json",
    )


# ── CLI ─────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    parser.add_argument("--kb-dir", type=Path, default=DEFAULT_KB_DIR)
    parser.add_argument("--frontend-dir", type=Path, default=DEFAULT_FRONTEND_DIR)
    parser.add_argument(
        "--backend-dir", type=Path,
        help="Copy vocabulary and facts here (defaults to backend/ for the default KB only)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate and report without writing anything (for CI)",
    )
    args = parser.parse_args(argv)

    try:
        profile = load_profile(args.profile)
    except ProfileError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    entities = iter_entities(profile)
    if args.check:
        print(f"{args.profile} is valid.")
        print(f"  entities:   {len(entities)}")
        print(f"  vocabulary: {len(profile.vocabulary())} terms")
        print(f"  current:    {profile.current_role().title} at {profile.current_role().company}")
        return 0

    backend_dir = args.backend_dir
    if backend_dir is None and args.kb_dir.resolve() == DEFAULT_KB_DIR:
        backend_dir = DEFAULT_BACKEND_DIR
    result = build(profile, args.kb_dir, args.frontend_dir, backend_dir=backend_dir)
    print(f"wrote {len(result.documents)} documents to {args.kb_dir}")
    print(f"wrote {result.vocabulary_size} vocabulary terms")
    print(f"wrote {result.frontend_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
