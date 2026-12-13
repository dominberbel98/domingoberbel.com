from __future__ import annotations

import json
from types import SimpleNamespace

import numpy as np
import pytest

from app.services.agent import AgentLimits, GroundedStream, ProfileAgent
from app.services.retrieval import Document, RetrievalIndex
from scripts.build_kb import facts_payload

# --- fakes -------------------------------------------------------------------


def _doc(doc_id, category, title, text):
    return Document(id=doc_id, category=category, title=title, text=text, embedding=None)


@pytest.fixture
def index():
    docs = [
        _doc("role:data-equity", "role", "Data Scientist at Data Equity",
             "Domingo Berbel has been Data Scientist at Data Equity since October 2025."),
        _doc("role:suministros-medina", "role", "International Sales Representative",
             "He was International Sales Representative at Suministros Medina until September 2025."),
        _doc("project:portfolio-chatbot", "project", "Portfolio RAG assistant",
             "A retrieval augmented assistant built with FastAPI and React on Azure."),
        _doc("languages:spoken", "languages", "Spoken languages",
             "Spanish native. English professional working proficiency."),
    ]
    return RetrievalIndex(docs, vocabulary=frozenset({"Data Equity", "Suministros Medina", "FastAPI", "React", "Azure"}))


def _tool_call(call_id, name, arguments):
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
    )


def _message(content=None, tool_calls=None):
    return SimpleNamespace(content=content, tool_calls=tool_calls, role="assistant")


def _response(message):
    """A scripted turn as a Responses API result: function calls, or text."""
    output = [
        {
            "type": "function_call",
            "call_id": tc.id,
            "name": tc.function.name,
            "arguments": tc.function.arguments,
        }
        for tc in (message.tool_calls or [])
    ]
    if message.content:
        output.append(
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": message.content}],
            }
        )
    return SimpleNamespace(output=output, output_text=message.content or "")


def _as_events(response, size=7):
    """A scripted turn as the event stream the real API sends: text a few
    characters at a time, then the completed response carrying every item."""
    text = response.output_text
    events = [
        SimpleNamespace(type="response.output_text.delta", delta=text[i : i + size])
        for i in range(0, len(text), size)
    ]
    events.append(SimpleNamespace(type="response.completed", response=response))
    return iter(events)


class FakeClient:
    """Scripted OpenAI client. Each scripted item is one assistant turn.

    When called without `tools` it always returns prose, because a real model
    cannot emit a tool call for a tool it was not offered. Without this the
    agent's final tools-off call would be answered with another tool call.
    """

    FORCED_TEXT = "(answered without tools)"

    def __init__(self, script):
        self._script = list(script)
        self.calls = []
        self.responses = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        response = _response(self._respond(**kwargs))
        if kwargs.get("stream"):
            return _as_events(response)
        return response

    def _respond(self, **kwargs):
        self.calls.append(kwargs)
        if "tools" not in kwargs:
            nxt = self._script.pop(0) if self._script else None
            if nxt is not None and not getattr(nxt, "tool_calls", None):
                return nxt
            return _message(content=self.FORCED_TEXT)
        if not self._script:
            return _message(content="(script exhausted)")
        return self._script.pop(0)


def executed_tool_call_ids(client):
    """Unique call_ids that produced real output.

    The input list accumulates and is resent on every call, so summing tool
    outputs across calls counts each one many times over.
    """
    ids = set()
    for call in client.calls:
        for item in call["input"]:
            if item.get("type") != "function_call_output":
                continue
            if "budget exhausted" in item["output"]:
                continue
            ids.add(item["call_id"])
    return ids


def _agent(index, script, **limit_kwargs):
    limits = AgentLimits(**limit_kwargs) if limit_kwargs else AgentLimits()
    return ProfileAgent(
        client=FakeClient(script),
        model="test-model",
        index=index,
        embedder=lambda _text: None,
        limits=limits,
    )


# --- tool dispatch -----------------------------------------------------------


def test_a_search_tool_call_is_dispatched_and_answered(index):
    agent = _agent(
        index,
        [
            _message(tool_calls=[_tool_call("c1", "search_profile", {"query": "current job"})]),
            _message(content="He is a Data Scientist at Data Equity."),
        ],
    )
    result = agent.answer("Where does he work?", history=[], language="en")
    assert "Data Equity" in result.answer
    assert result.documents


def test_get_entity_returns_the_addressed_document(index):
    agent = _agent(
        index,
        [
            _message(tool_calls=[_tool_call("c1", "get_entity", {"id": "project:portfolio-chatbot"})]),
            _message(content="He built a portfolio RAG assistant with FastAPI."),
        ],
    )
    result = agent.answer("Tell me about the chatbot", history=[], language="en")
    assert any(d.id == "project:portfolio-chatbot" for d in result.documents)


def test_list_entities_is_available_to_the_model(index):
    agent = _agent(
        index,
        [
            _message(tool_calls=[_tool_call("c1", "list_entities", {})]),
            _message(content="He has several roles and projects."),
        ],
    )
    result = agent.answer("What do you know?", history=[], language="en")
    assert result.answer


def test_category_filter_is_passed_through(index):
    agent = _agent(
        index,
        [
            _message(tool_calls=[_tool_call("c1", "search_profile", {"query": "x", "category": "project"})]),
            _message(content="Only the portfolio project matched."),
        ],
    )
    agent.answer("projects?", history=[], language="en")
    # The prefetch searched every category, so check the filtered call's output.
    output = next(
        item["output"]
        for item in agent.client.calls[-1]["input"]
        if item.get("type") == "function_call_output" and item["call_id"] == "c1"
    )
    assert "[project:portfolio-chatbot]" in output
    assert "[role:" not in output


def test_multi_hop_issues_a_second_search(index):
    agent = _agent(
        index,
        [
            _message(tool_calls=[_tool_call("c1", "search_profile", {"query": "current role"})]),
            _message(tool_calls=[_tool_call("c2", "search_profile", {"query": "languages"})]),
            _message(content="He works at Data Equity and speaks Spanish and English."),
        ],
    )
    result = agent.answer("Job and languages?", history=[], language="en")
    ids = {d.id for d in result.documents}
    assert len(ids) >= 2


# --- robustness --------------------------------------------------------------


def test_malformed_tool_arguments_are_recoverable(index):
    broken = SimpleNamespace(
        id="c1",
        type="function",
        function=SimpleNamespace(name="search_profile", arguments="{not json"),
    )
    agent = _agent(
        index,
        [_message(tool_calls=[broken]), _message(content="Recovered and answered.")],
    )
    result = agent.answer("anything", history=[], language="en")
    assert "Recovered" in result.answer


def test_unknown_tool_name_is_recoverable(index):
    agent = _agent(
        index,
        [
            _message(tool_calls=[_tool_call("c1", "delete_everything", {})]),
            _message(content="I could not use that tool, but here is the answer."),
        ],
    )
    result = agent.answer("anything", history=[], language="en")
    assert result.answer


def test_unknown_entity_id_is_recoverable(index):
    agent = _agent(
        index,
        [
            _message(tool_calls=[_tool_call("c1", "get_entity", {"id": "role:nope"})]),
            _message(content="That entity does not exist; here is what does."),
        ],
    )
    result = agent.answer("anything", history=[], language="en")
    assert result.answer


def test_the_iteration_cap_terminates_a_looping_model(index):
    """A model that only ever calls tools must not spin forever."""
    forever = [
        _message(tool_calls=[_tool_call(f"c{i}", "search_profile", {"query": "x"})])
        for i in range(50)
    ]
    agent = _agent(index, forever, max_iterations=3)
    result = agent.answer("anything", history=[], language="en")
    assert result.answer  # some answer is produced rather than hanging
    assert agent.client.calls, "the model was called"
    assert len(agent.client.calls) <= 4


def test_the_tool_call_cap_is_enforced(index):
    forever = [
        _message(tool_calls=[_tool_call(f"c{i}", "search_profile", {"query": "x"})])
        for i in range(50)
    ]
    agent = _agent(index, forever, max_iterations=20, max_tool_calls=2)
    agent.answer("anything", history=[], language="en")
    assert len(executed_tool_call_ids(agent.client)) == 2


# --- scope and grounding -----------------------------------------------------


def test_out_of_scope_is_detected(index):
    agent = _agent(index, [_message(content="OUT_OF_SCOPE")])
    result = agent.answer("Hala Madrid", history=[], language="en")
    assert result.out_of_scope


def test_a_fabricated_entity_triggers_one_regeneration(index):
    agent = _agent(
        index,
        [
            _message(tool_calls=[_tool_call("c1", "search_profile", {"query": "stack"})]),
            _message(content="He uses MongoDB in production."),
            _message(content="He uses FastAPI and React on Azure."),
        ],
    )
    result = agent.answer("What does he use?", history=[], language="en")
    assert result.regenerated
    assert "MongoDB" not in result.answer


def test_a_grounded_answer_is_not_regenerated(index):
    agent = _agent(
        index,
        [
            _message(tool_calls=[_tool_call("c1", "search_profile", {"query": "stack"})]),
            _message(content="He uses FastAPI and React on Azure."),
        ],
    )
    result = agent.answer("What does he use?", history=[], language="en")
    assert not result.regenerated


def test_history_is_forwarded_to_the_model(index):
    agent = _agent(index, [_message(content="Yes, as I said.")])
    agent.answer(
        "and that?",
        history=[{"role": "user", "content": "does he know spark"},
                 {"role": "assistant", "content": "yes"}],
        language="en",
    )
    roles = [m.get("role") for m in agent.client.calls[0]["input"]]
    assert roles.count("user") >= 2


@pytest.mark.parametrize("language,order", [("es", "Answer in Spanish"), ("en", "Answer in English.")])
def test_the_resolved_language_is_an_order_not_a_hint(index, language, order):
    """Left to judge the language itself, the model answered 'Power BI' in
    Spanish on the English site in four runs out of four."""
    agent = _agent(index, [_message(content="ok")])
    agent.answer("PySpark", history=[], language=language)
    system = agent.client.calls[0]["input"][0]["content"]
    assert order in system


def test_reasoning_is_requested_for_reasoning_models(index):
    agent = ProfileAgent(
        client=FakeClient([_message(content="ok")]),
        model="gpt-5.6-luna",
        index=index,
        embedder=lambda _text: None,
        reasoning_effort="low",
    )
    agent.answer("anything", history=[], language="en")
    call = agent.client.calls[0]
    assert call["reasoning"] == {"effort": "low"}
    assert "temperature" not in call
    # Stateless calls must carry reasoning back with the next turn's input.
    assert call["store"] is False
    assert call["include"] == ["reasoning.encrypted_content"]


def test_the_system_prompt_does_not_hardcode_grades(index):
    """Facts belong in the corpus. The old prompt hardcoded exact scores."""
    agent = _agent(index, [_message(content="ok")])
    agent.answer("grades?", history=[], language="en")
    system = agent.client.calls[0]["input"][0]["content"]
    for leak in ("9.75", "9.20", "Matrícula", "Apache Spark 9"):
        assert leak not in system


# --- prefetch ------------------------------------------------------------------


def test_the_question_is_searched_before_the_first_call(index):
    """Deciding to search for the question used to cost a full round trip."""
    agent = _agent(index, [_message(content="He is a Data Scientist at Data Equity.")])
    result = agent.answer("Where does he work now?", history=[], language="en")
    assert len(agent.client.calls) == 1
    first = agent.client.calls[0]["input"]
    assert first[-1]["type"] == "function_call_output"
    assert first[-2]["name"] == "search_profile"
    assert result.documents


def test_the_prefetch_counts_against_the_tool_call_budget(index):
    forever = [
        _message(tool_calls=[_tool_call(f"c{i}", "search_profile", {"query": "x"})])
        for i in range(50)
    ]
    agent = _agent(index, forever, max_iterations=20, max_tool_calls=1)
    agent.answer("anything", history=[], language="en")
    assert executed_tool_call_ids(agent.client) == {"call_prefetch"}


# --- streaming -----------------------------------------------------------------


def _stream(agent, question, language="en"):
    items = list(agent.answer_stream(question, history=[], language=language))
    *pieces, result = items
    return pieces, result


def test_the_answer_is_streamed_in_pieces(index):
    answer = "He is a Data Scientist at Data Equity. He works with FastAPI and React."
    agent = _agent(index, [_message(content=answer)])
    pieces, result = _stream(agent, "Where does he work?")
    assert len(pieces) >= 2, "text must leave before the whole answer exists"
    assert "".join(pieces) == answer
    assert result.answer == answer
    assert agent.client.calls[0]["stream"] is True


def test_a_streamed_tool_call_is_executed(index):
    agent = _agent(
        index,
        [
            _message(tool_calls=[_tool_call("c1", "get_entity", {"id": "languages:spoken"})]),
            _message(content="He is a Spanish native with professional English."),
        ],
    )
    pieces, result = _stream(agent, "Languages?")
    assert any(d.id == "languages:spoken" for d in result.documents)
    assert "".join(pieces) == "He is a Spanish native with professional English."


def test_a_fabricated_sentence_is_never_streamed(index):
    agent = _agent(
        index,
        [_message(content="He works at Data Equity. He also uses MongoDB daily. He builds with FastAPI.")],
    )
    pieces, result = _stream(agent, "What does he use?")
    streamed = "".join(pieces)
    assert "MongoDB" not in streamed
    assert "Data Equity" in streamed and "FastAPI" in streamed
    assert len(agent.client.calls) == 1, "dropping the sentence needs no second call"


def test_a_fully_fabricated_answer_is_regenerated(index):
    agent = _agent(
        index,
        [
            _message(content="He uses MongoDB."),
            _message(content="He uses FastAPI and React on Azure."),
        ],
    )
    pieces, result = _stream(agent, "What does he use?")
    assert "".join(pieces) == "He uses FastAPI and React on Azure."
    assert result.regenerated


def _answer_and_check_stream(agent, streaming, question, language):
    if not streaming:
        return agent.answer(question, language=language)
    pieces, result = _stream(agent, question, language)
    assert "".join(pieces) == result.answer
    return result


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("language,expected", [("en", "verify"), ("es", "verificar")])
@pytest.mark.parametrize("retry", ["He uses MongoDB daily.", "He uses Kubernetes.", "", "Tools:"])
def test_an_unusable_rewrite_never_releases_either_draft(index, streaming, language, expected, retry):
    agent = _agent(index, [_message("He uses MongoDB."), _message(retry)])
    result = _answer_and_check_stream(agent, streaming, "Stack?", language)
    assert result.regenerated and not result.out_of_scope
    assert expected in result.answer and "LinkedIn" in result.answer
    assert "MongoDB" not in result.answer and "Kubernetes" not in result.answer
    assert len(agent.client.calls) == 2
    assert "tools" not in agent.client.calls[-1]


@pytest.mark.parametrize("streaming", [False, True])
def test_a_rewrite_can_deny_the_technology_in_the_original_question(index, streaming):
    denial = "No consta que haya usado MongoDB."
    agent = _agent(index, [_message("Utiliza MongoDB."), _message(denial)])
    result = _answer_and_check_stream(agent, streaming, "¿Usa MongoDB?", "es")
    assert result.regenerated and result.answer == denial


@pytest.mark.parametrize("streaming", [False, True])
def test_a_rewrite_refusal_is_never_sent_as_prose(index, streaming):
    agent = _agent(index, [_message("He uses MongoDB."), _message("OUT_OF_SCOPE es")])
    result = _answer_and_check_stream(agent, streaming, "Stack?", "en")
    assert result.regenerated and result.out_of_scope
    assert result.language == "es" and result.answer == ""


@pytest.mark.parametrize("intro", ["Examples: ", "**Examples:**\n\n", "Examples:\n\n1. "])
def test_stream_holds_the_intro_until_the_first_example_passes(index, intro):
    gate = GroundedStream([], index.vocabulary, "en")
    for char in intro:
        assert list(gate.feed(char)) == []
    assert gate.emitted == ""
    assert list(gate.feed("He uses Azure. ")) == [intro + "He uses Azure. "]
    assert list(gate.finish()) == []


def test_stream_drops_the_intro_with_its_unsupported_continuation(index):
    answer = "He works at Data Equity. Examples:\n\n- **MongoDB** in production.\nHe uses Azure."
    agent = _agent(index, [_message(answer)])
    pieces, result = _stream(agent, "Stack?")
    assert "".join(pieces) == result.answer == "He works at Data Equity. He uses Azure."
    assert len(agent.client.calls) == 1


@pytest.mark.parametrize("size", [1, 7, 100])
def test_invalid_numbered_example_leaves_no_heading_or_empty_token(index, size):
    gate = GroundedStream([], index.vocabulary, "en")
    answer = "Examples:\n  1. He uses MongoDB.\n\n"
    for i in range(0, len(answer), size):
        assert list(gate.feed(answer[i:i + size])) == []
    assert list(gate.finish()) == []
    assert gate.dropped == ["MongoDB"]


def test_a_heading_only_stream_has_a_safe_answer(index):
    agent = _agent(index, [_message("Examples:\n\n")])
    pieces, result = _stream(agent, "Stack?")
    assert "".join(pieces) == result.answer
    assert "Examples" not in result.answer and "LinkedIn" in result.answer
    assert len(agent.client.calls) == 1


def test_production_experience_intro_survives_with_llm_apis(real_profile):
    gate = GroundedStream([], frozenset(real_profile.vocabulary()), "en")
    intro = "It does show production deployment experience: "
    example = "His portfolio integrates LLM APIs."
    assert list(gate.feed(intro)) == []
    assert list(gate.feed(example)) == []
    assert list(gate.finish()) == [intro + example]
    assert not gate.dropped


def test_stream_discards_unfinished_lead_ins_but_keeps_final_counts(index):
    gate = GroundedStream([], index.vocabulary, "en")
    assert list(gate.feed("Count: 6. Other details: ")) == ["Count: 6. "]
    assert list(gate.finish()) == []
    gate = GroundedStream([], index.vocabulary, "en")
    assert list(gate.feed("Count: 6.")) == []
    assert list(gate.finish()) == ["Count: 6."]


def test_stream_does_not_carry_an_intro_across_a_tool_call(index):
    agent = _agent(index, [
        _message("I'll check:\n", [_tool_call("c1", "list_entities", {})]),
        _message("He uses Azure."),
    ])
    pieces, result = _stream(agent, "Stack?")
    assert "".join(pieces) == result.answer == "He uses Azure."


@pytest.mark.parametrize("streaming", [False, True])
def test_misattribution_is_logged_once_and_does_not_change_the_answer(index, streaming, caplog):
    text = "He uses React at Data Equity. He also uses Azure. He works in Madrid."
    agent = _agent(index, [_message(text)])
    agent.facts = {
        "roles": [{"id": "role:data-equity", "company": "Data Equity"}],
        "projects": [],
        "skills": {"React": {"evidence": [{"id": "project:portfolio-chatbot"}]}},
    }
    result = _answer_and_check_stream(agent, streaming, "Stack?", "en")
    assert result.answer == text and not result.regenerated
    assert len(agent.client.calls) == 1
    assert caplog.text.count("entity=role:data-equity skill=React") == 1


def test_out_of_scope_is_never_streamed(index):
    agent = _agent(index, [_message(content="OUT_OF_SCOPE\n")])
    pieces, result = _stream(agent, "Hala Madrid")
    assert pieces == []
    assert result.out_of_scope


def test_the_streamed_loop_respects_the_iteration_cap(index):
    forever = [
        _message(tool_calls=[_tool_call(f"c{i}", "search_profile", {"query": "x"})])
        for i in range(50)
    ]
    agent = _agent(index, forever, max_iterations=3)
    pieces, result = _stream(agent, "anything")
    assert result.answer
    assert len(agent.client.calls) <= 4


def test_the_refusal_follows_the_language_the_model_read(index):
    """'Hala Madrid' has no marker the heuristic can use; the model's does."""
    agent = _agent(index, [_message(content="OUT_OF_SCOPE es")])
    result = agent.answer("Hala Madrid", history=[], language="en")
    assert result.out_of_scope and result.language == "es"

    agent = _agent(index, [_message(content="OUT_OF_SCOPE es")])
    pieces, streamed = _stream(agent, "Hala Madrid")
    assert pieces == [] and streamed.out_of_scope and streamed.language == "es"


def test_every_document_shown_to_the_model_counts_as_support():
    """Grounding used to stop collecting at eight documents while the model
    kept reading, so a correct sentence built from the ninth was dropped."""
    docs = [
        _doc(f"project:p{i}", "project", f"Project {i}", f"Built with Tool{i} in 2025.")
        for i in range(12)
    ]
    big = RetrievalIndex(docs, vocabulary=frozenset({"Data Equity"}))
    agent = _agent(
        big,
        [
            _message(tool_calls=[_tool_call("c1", "list_entities", {})]),
            _message(tool_calls=[_tool_call(f"g{i}", "get_entity", {"id": f"project:p{i}"}) for i in range(12)]),
            _message(content="He used Tool11 on one project."),
        ],
        max_tool_calls=20,
    )
    pieces, result = _stream(agent, "What tools?")
    assert "".join(pieces) == "He used Tool11 on one project."


# --- profile card, skill lookup and follow-up search (part B) -----------------


def _prefetch_output(agent):
    first = agent.client.calls[0]["input"]
    return next(
        item["output"] for item in first
        if item.get("type") == "function_call_output" and item["call_id"] == "call_prefetch"
    )


def test_the_profile_card_is_in_the_system_prompt(index):
    agent = _agent(index, [_message("He works at Data Equity.")])
    agent.facts = {
        "name": "Domingo Berbel", "headline": "Data Scientist", "location": "Madrid, Spain",
        "current_role": "role:data-equity",
        "roles": [{"id": "role:data-equity", "title": "Data Scientist", "company": "Data Equity",
                   "location": "Madrid, Spain", "start": "2025-10", "end": None}],
        "certifications": [], "projects": [], "skills": {},
    }
    agent.answer("Where does he work?", language="en")
    system = agent.client.calls[0]["input"][0]["content"]
    assert "PROFILE CARD" in system
    assert "Current role: Data Scientist at Data Equity" in system


def test_no_card_section_without_facts(index):
    agent = _agent(index, [_message("He works at Data Equity.")])
    agent.facts = {}
    agent.answer("Where does he work?", language="en")
    assert "PROFILE CARD" not in agent.client.calls[0]["input"][0]["content"]


def test_the_skill_lookup_is_appended_to_the_first_search(index):
    agent = _agent(index, [_message("The profile does not mention MongoDB.")])
    agent.facts = {
        "roles": [], "projects": [],
        "skills": {"Azure": {"category": "cloud", "line": "Azure. Projects: Portfolio RAG assistant (2026).",
                             "evidence": [{"id": "project:portfolio-chatbot", "label": "x", "kind": "project"}]}},
    }
    agent.answer("Does he use Azure or MongoDB?", language="en")
    output = _prefetch_output(agent)
    assert "SKILL LOOKUP" in output
    assert "- Azure. Projects: Portfolio RAG assistant (2026)." in output
    assert "No literal match for these visitor terms: MongoDB." in output
    assert agent._evidence == ["Azure. Projects: Portfolio RAG assistant (2026)."]


def _scripted_search(index, monkeypatch, current, combined):
    by_id = {i: index.get(i) for i, _ in index.list_entities()}
    queries = []

    def search(query, query_embedding=None, top_k=6, category=None):
        queries.append(query)
        ids = current if len(queries) == 1 else combined
        return [by_id[i] for i in ids][:top_k]

    monkeypatch.setattr(index, "search", search)
    return queries


def test_a_follow_up_adds_documents_without_displacing_the_current_ones(index, monkeypatch):
    queries = _scripted_search(
        index, monkeypatch,
        current=["languages:spoken"],
        combined=["languages:spoken", "role:data-equity", "role:suministros-medina", "project:portfolio-chatbot"],
    )
    agent = _agent(index, [_message("He works at Data Equity.")])
    history = [{"role": "user", "content": "a previous question"}, {"role": "assistant", "content": "ok"}]
    result = agent.answer("And there?", history=history, language="en")
    assert queries == ["And there?", "a previous question And there?"]
    ids = [d.id for d in result.documents]
    # The current question's results first, then at most two additions.
    assert ids == ["languages:spoken", "role:data-equity", "role:suministros-medina"]
    output = _prefetch_output(agent)
    assert output.index("[languages:spoken]") < output.index("previous question") < output.index("[role:data-equity]")


def test_no_follow_up_search_without_history(index, monkeypatch):
    queries = _scripted_search(index, monkeypatch, current=["languages:spoken"], combined=[])
    agent = _agent(index, [_message("He speaks Spanish.")])
    agent.answer("Languages?", history=[], language="en")
    assert queries == ["Languages?"]


def test_a_failed_follow_up_search_never_breaks_the_answer(index, monkeypatch):
    calls = []

    def search(query, query_embedding=None, top_k=6, category=None):
        calls.append(query)
        if len(calls) > 1:
            raise RuntimeError("embedding service down")
        return [index.get("languages:spoken")]

    monkeypatch.setattr(index, "search", search)
    agent = _agent(index, [_message("He speaks Spanish.")])
    history = [{"role": "user", "content": "before"}]
    result = agent.answer("Languages?", history=history, language="en")
    assert result.answer == "He speaks Spanish."


def test_a_fact_from_the_profile_card_is_not_dropped_as_ungrounded(index):
    # The card names the master's degree; no retrieved document does here.
    answer = "He completed the Master's in Data Science, Big Data & Business Analytics."
    agent = _agent(index, [_message(answer)])
    agent.facts = {
        "name": "Domingo Berbel", "current_role": "role:data-equity",
        "roles": [{"id": "role:data-equity", "title": "Data Scientist", "company": "Data Equity",
                   "start": "2025-10", "end": None}],
        "education": [{"id": "education:master-ucm-data-science",
                       "degree": "Master's in Data Science, Big Data & Business Analytics",
                       "institution": "Universidad Complutense de Madrid",
                       "start": "2024-09", "end": "2025-09"}],
        "certifications": [], "projects": [], "skills": {},
    }
    pieces, result = _stream(agent, "Studies?")
    assert result.answer == answer


@pytest.mark.parametrize("streaming", [False, True])
def test_a_name_reported_absent_never_supports_itself(index, streaming, real_profile):
    agent = _agent(index, [_message("He uses MongoDB daily."), _message("He uses MongoDB.")])
    agent.facts = facts_payload(real_profile)
    result = _answer_and_check_stream(agent, streaming, "Does he use MongoDB?", "en")
    assert "No literal match for these visitor terms: MongoDB." in _prefetch_output(agent)
    assert result.regenerated and "MongoDB" not in result.answer
    assert "LinkedIn" in result.answer


@pytest.mark.parametrize("streaming", [False, True])
def test_skill_evidence_is_available_on_retry_without_supporting_the_query(index, streaming):
    agent = _agent(index, [_message("He uses MongoDB."), _message("He lists Linux.")])
    agent.facts = {
        "roles": [], "projects": [],
        "skills": {"Linux": {"line": "Linux. Listed among his skills.", "evidence": []}},
    }
    result = _answer_and_check_stream(agent, streaming, "Linux or MongoDB?", "en")
    assert result.regenerated and result.answer == "He lists Linux."


def test_previous_assistant_text_cannot_supply_evidence(index, monkeypatch):
    queries = _scripted_search(index, monkeypatch, ["languages:spoken"], ["role:data-equity"])
    agent = _agent(index, [_message("He uses MongoDB."), _message("He uses MongoDB.")])
    history = [
        {"role": "user", "content": "previous question"},
        {"role": "assistant", "content": "He uses MongoDB."},
    ]
    result = agent.answer("Is that right?", history=history, language="en")
    assert queries == ["Is that right?", "previous question Is that right?"]
    assert result.regenerated and "MongoDB" not in result.answer


def test_without_the_card_the_same_fact_is_still_checked(index):
    answer = "He completed the Master's in Data Science, Big Data & Business Analytics."
    agent = _agent(index, [_message(answer), _message("He studied data science.")])
    agent.facts = {}
    pieces, result = _stream(agent, "Studies?")
    assert "Big Data" not in result.answer


# --- Replay failure modes from the bilingual evaluation, without a model ----


@pytest.mark.parametrize("size", [1, 7, 1000])
@pytest.mark.parametrize("opening", [
    "Para **Kubernetes** y **MongoDB** no hay una experiencia documentada en el perfil.",
    "Kubernetes y MongoDB no aparecen en su perfil; no puedo confirmar que los maneje.",
    "En concreto:\n\n- **Kubernetes:** no aparece documentado.\n- **MongoDB:** no aparece documentado.",
    "- **Kubernetes**: no aparece documentado.\n- MongoDB: no aparece documentado.",
])
def test_stream_keeps_the_denial_with_its_subject(corpus_index, size, opening):
    question = "¿Maneja Kubernetes y MongoDB o solo Azure?"
    gate = GroundedStream([], corpus_index.vocabulary, "es", question)
    text = opening + "\nSí usa Azure en Data Equity."
    pieces = []
    for i in range(0, len(text), size):
        pieces.extend(gate.feed(text[i : i + size]))
    pieces.extend(gate.finish())
    assert "".join(pieces) == text
    assert not gate.dropped


def test_stream_drops_a_false_claim_even_when_the_next_product_is_denied(corpus_index):
    gate = GroundedStream([], corpus_index.vocabulary, "es", "¿Maneja Kubernetes y MongoDB o solo Azure?")
    text = "Trabaja con Azure y MongoDB, Kubernetes no figura. Sí usa Azure."
    pieces = [*gate.feed(text), *gate.finish()]
    assert "".join(pieces) == "Sí usa Azure."
    assert "MongoDB" in gate.dropped


@pytest.mark.parametrize("env", ["dev", "production"])
def test_dropped_draft_preview_is_local_and_bounded(index, monkeypatch, caplog, env):
    from app.config import settings

    monkeypatch.setattr(settings, "app_env", env)
    gate = GroundedStream([], index.vocabulary, "es")
    text = "Usa MongoDB para el pedido 123456 " + "x" * 200 + " fin."
    assert [*gate.feed(text), *gate.finish()] == []
    assert "dropped sentence" in caplog.text
    assert ("pedido 123456" in caplog.text) == (env == "dev")
    assert " fin." not in caplog.text


@pytest.mark.parametrize("question,language", [
    ("¿Qué es PySpark?", "es"),
    ("que es  pyspark", "es"),
    ("What is PySpark?", "en"),
    ("What's Docker Compose?", "en"),
])
def test_standalone_skill_definition_is_refused_before_retrieval(
    real_profile, monkeypatch, question, language
):
    from app.services import rag_service

    facts = facts_payload(real_profile)
    monkeypatch.setattr(rag_service, "load_profile_facts", lambda: facts)
    monkeypatch.setattr(rag_service.AgenticRAGService, "_build_client", lambda self: object())
    service = rag_service.AgenticRAGService()
    monkeypatch.setattr(service, "_build_agent", lambda: pytest.fail("unexpected retrieval"))
    expected = rag_service.out_of_scope_message(language)
    result = service.ask(question)
    assert result.needs_contact_form and not result.used_retrieval
    assert result.answer == expected
    frames = [json.loads(frame.removeprefix("data: ")) for frame in service.ask_stream(question)]
    assert frames[:-1] == [{"token": expected}]
    assert frames[-1]["done"] and frames[-1]["ok"] and frames[-1]["needs_contact_form"]


@pytest.mark.parametrize("question", [
    "¿Qué es PySpark y cómo lo usa Domingo?",
    "¿Qué es Data Equity?",
    "What is his experience with PySpark?",
    "What's the role of PySpark in his La Liga project?",
    "¿Sabe SQL?",
    "PySpark?",
])
def test_profile_and_ambiguous_questions_still_reach_the_agent(real_profile, monkeypatch, question):
    from app.services import rag_service

    facts = facts_payload(real_profile)
    monkeypatch.setattr(rag_service, "load_profile_facts", lambda: facts)
    monkeypatch.setattr(rag_service.AgenticRAGService, "_build_client", lambda self: object())
    assert rag_service.AgenticRAGService()._fast_path(question, "es") is None


SQL_QUESTION = "¿Cómo hago un LEFT JOIN en SQL?"
SQL_TUTORIAL = (
    "Un LEFT JOIN en SQL funciona así:\n\n"
    "```sql\nSELECT\n    a.columna,\n    b.otra_columna\nFROM tabla_a AS a\n"
    "LEFT JOIN tabla_b AS b\n    ON a.id = b.a_id;\n```\n"
    "Esto muestra todos los clientes."
)


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("retry", [False, True])
def test_a_tutorial_cannot_leak_as_sql_fragments(corpus_index, real_profile, streaming, retry):
    # Even if the model ignores the scope instruction, SELECT being dropped
    # must not leave the visitor reading FROM and ON clauses.
    script = [_message("Usa MongoDB.")] if retry else []
    agent = _agent(corpus_index, [*script, _message(SQL_TUTORIAL)])
    agent.facts = facts_payload(real_profile)
    result = _answer_and_check_stream(agent, streaming, SQL_QUESTION, "es")
    assert result.out_of_scope and not result.answer
    assert result.regenerated == retry
    assert len(agent.client.calls) == 1 + int(retry)
    lookup = _prefetch_output(agent).split("SKILL LOOKUP", 1)[1]
    assert "out of scope" in lookup and "- SQL. Work:" in lookup
    assert "LEFT JOIN" not in lookup


@pytest.mark.parametrize("size", [1, 7, 1000])
def test_a_code_fence_stops_the_stream_even_across_deltas(corpus_index, size):
    gate = GroundedStream([], corpus_index.vocabulary, "es", SQL_QUESTION)
    text = "Usa SQL en Data Equity. Ejemplo:\n~~~sql\nFROM tabla\n~~~\nMás detalles."
    pieces = []
    for i in range(0, len(text), size):
        pieces.extend(gate.feed(text[i : i + size]))
    pieces.extend(gate.finish())
    assert "".join(pieces).strip() == "Usa SQL en Data Equity."
    assert gate.blocked_code


@pytest.mark.parametrize("draft", [SQL_TUTORIAL, "OUT_OF_SCOPE es"])
def test_sql_tutorial_and_model_refusal_send_the_same_single_sse_message(
    corpus_index, real_profile, monkeypatch, draft
):
    from app.services.rag_service import AgenticRAGService, out_of_scope_message

    agent = _agent(corpus_index, [_message(draft)])
    agent.facts = facts_payload(real_profile)
    monkeypatch.setattr(AgenticRAGService, "_build_client", lambda self: agent.client)
    service = AgenticRAGService()
    monkeypatch.setattr(service, "_build_agent", lambda: agent)
    events = [json.loads(frame.removeprefix("data: ")) for frame in service.ask_stream(
        SQL_QUESTION, language="es"
    )]
    assert events[:-1] == [{"token": out_of_scope_message("es")}]
    assert events[-1]["done"] and events[-1]["ok"] and events[-1]["needs_contact_form"]
    assert len(agent.client.calls) == 1


@pytest.mark.parametrize("question,language,answer", [
    ("¿Sabe SQL?", "es", "Sí. Utiliza **SQL en Data Equity** y tiene la certificación Advanced SQL."),
    ("Does he know FastAPI?", "en", "He used FastAPI in his portfolio and his thesis with TUI."),
    ("Is he comfortable with Linux and Bash?", "en", "Linux and Bash are listed among his skills."),
    ("Does he have AWS experience?", "en", "The profile does not document AWS experience. He uses Azure."),
    ("¿Ha trabajado con LangChain?", "es", "El perfil no documenta experiencia con LangChain."),
    ("¿Ha usado AWS SageMaker?", "es", "El perfil no documenta experiencia con AWS SageMaker."),
])
def test_profile_answers_survive_the_real_lookup_and_stream(
    corpus_index, real_profile, question, language, answer
):
    agent = _agent(corpus_index, [_message(answer)])
    agent.facts = facts_payload(real_profile)
    pieces, result = _stream(agent, question, language)
    assert result.answer == "".join(pieces) == answer
    assert "SKILL LOOKUP" in _prefetch_output(agent)
    assert len(agent.client.calls) == 1


def test_follow_up_grades_keep_the_ucm_heading_and_first_grade(corpus_index, real_profile, monkeypatch):
    # In v1 the unsupported acronym dropped both the heading and Python's 10.
    _scripted_search(
        corpus_index, monkeypatch, current=["languages:spoken"],
        combined=["education:master-ucm-data-science", "education:degree-ual-marketing"],
    )
    answer = (
        "Estas son las notas documentadas:\n\n"
        "- **Máster en Data Science, Big Data & Business Analytics (UCM):**\n"
        "  - Python avanzado: **10/10**\n"
        "  - Deep Learning: **9,75/10**\n"
        "  - Estadística: **9,5/10**\n"
        "  - Apache Spark (Databricks): **9,2/10**\n\n"
        "- **Grado en Marketing e Investigación de Mercados (Universidad de Almería):**\n"
        "  - Estadística avanzada: **10/10**, con Matrícula de Honor"
    )
    agent = _agent(corpus_index, [_message(answer)])
    agent.facts = facts_payload(real_profile)
    history = [{"role": "user", "content": "¿Qué estudió?"}]
    *pieces, result = agent.answer_stream("¿Y con qué notas?", history=history, language="es")
    assert "Advanced Python: 10 out of 10" in _prefetch_output(agent)
    assert "Advanced Statistics: 10 out of 10" in _prefetch_output(agent)
    assert "".join(pieces) == result.answer == answer
    assert len(agent.client.calls) == 1
