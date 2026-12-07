"""Dig deeper (P2-82): when it's asked for, what it reads, when it's offered. LLM faked."""
from langchain_core.messages import AIMessage

import deep
import pipeline
from evidence import build_evidence
from planner import EntityMention, QueryPlan
from resolver import resolve
from retrieve import retrieve
from writer import DEEP_PROMPT, Answer, WriteDraft, answered_level


class FakeLLM:
    """Records what it was asked and how; answers with a fixed draft."""

    def __init__(self, draft=None):
        self.draft = draft or WriteDraft(answer="Wagner Group fighters attacked Bakhmut [S1].", answered="yes")
        self.messages, self.kwargs, self.calls = None, None, 0

    def with_structured_output(self, schema, **kwargs):
        assert schema is WriteDraft
        self.kwargs = kwargs
        return self

    def invoke(self, messages):
        self.calls += 1
        self.messages = messages
        raw = AIMessage(content="", response_metadata={"model_name": "fake/deep", "token_usage": {"cost": 0.01}},
                        usage_metadata={"input_tokens": 5000, "output_tokens": 300, "total_tokens": 5300})
        return {"raw": raw, "parsed": self.draft, "parsing_error": None}


class NoLLM:
    def with_structured_output(self, *a, **kw):
        raise AssertionError("no LLM call expected")


def turn(query, **response):
    return {"query": query, "response": {"answer": "...", "geo_locations": [], **response}}


# --- asked for? ----------------------------------------------------------------------------------

def test_dig_deeper_digs_into_the_previous_question():
    history = [turn("Who was in charge?"), turn("Who attacked Bakhmut?", status="answered")]
    for typed in ("Dig deeper", "dig deeper please", "Try harder", "Can you look deeper into it?", "go deeper."):
        ask = deep.requested(typed, history)
        assert ask.question == "Who attacked Bakhmut?" and not ask.stop, typed
        assert ask.history == history[:1]   # the question is understood with the history it was asked with


def test_a_question_typed_after_dig_deeper_is_the_one_dug_into():
    ask = deep.requested("Dig deeper: who commanded the Black Sea Fleet?", [])
    assert ask.question == "who commanded the Black Sea Fleet?" and not ask.stop


def test_other_questions_are_not_requests_to_dig_deeper():
    for q in ("Where is Dnipro?", "Go further east from Kyiv: which towns are there?", "Why did Russia dig in?",
              "Tell me about number 2"):
        assert deep.requested(q, [turn("Who attacked Bakhmut?")]) is None, q


def test_nothing_to_dig_into():
    assert deep.requested("Dig deeper", []).stop == deep.WHAT
    outside = deep.requested("Dig deeper", [turn("How do I make pasta?", status="out_of_scope")])
    assert outside.stop == deep.OUTSIDE and outside.status == "out_of_scope"
    again = deep.requested("Dig deeper", [turn("Who attacked Bakhmut?"), turn("Dig deeper", meta={"search": "deeper"})])
    assert again.stop == deep.ALREADY
    # an earlier "dig deeper" that had nothing to dig into is skipped
    skipped = deep.requested("dig deeper", [turn("Who attacked Bakhmut?"), turn("dig deeper on that")])
    assert skipped.question == "Who attacked Bakhmut?"


def test_off_topic_is_refused_without_any_llm_call(vr6_index):
    out = pipeline.run("Dig deeper", vr6_index, NoLLM(), deep_llm=NoLLM(),
                       history=[turn("Who won the 2018 World Cup?", status="out_of_scope")])
    r = out["result"]
    assert r.status == "out_of_scope" and r.answer == deep.OUTSIDE and r.meta.llm_calls == 0


# --- what it reads -------------------------------------------------------------------------------

def _plan(question, *entities, **fields):
    return QueryPlan(question=question, type=fields.pop("type", "relation"), source="llm",
                     entities=[EntityMention(text=t, name=t, kind=k) for t, k in entities], **fields)


def test_gather_reads_whole_paragraphs_that_match_the_question(vr6_index):
    plan = _plan("Who attacked Bakhmut?", ("Bakhmut", "LOC"), relations=["ATTACKED"])
    res = resolve(plan, vr6_index)
    pack = deep.gather(plan, res, build_evidence(plan, retrieve(plan, res, vr6_index), vr6_index), vr6_index)
    texts = [p.text for p in pack.passages if p.kind == "paragraph"]
    assert "Wagner Group fighters attacked Bakhmut." in texts
    assert "Russian Armed Forces launched drone attacks on Bakhmut in 2023." in texts
    # elsewhere in the corpus, a paragraph that only mentions Bakhmut, without the question's words, is left out
    assert "Bakhmut is mentioned here, paragraph 3." not in texts
    assert [p.id for p in pack.passages if p.kind == "paragraph"] == [f"S{i}" for i in range(1, len(texts) + 1)]
    assert pack.shape == "deeper" and all(p.offset == 0 for p in pack.passages if p.kind == "paragraph")


def test_gather_reads_the_subjects_own_article_in_order_within_the_budget(vr6_index):
    plan = _plan("Who led the Battle of Bakhmut?", ("Battle of Bakhmut", "EVENT"), type="about")
    res = resolve(plan, vr6_index)
    first = build_evidence(plan, retrieve(plan, res, vr6_index), vr6_index)
    pack = deep.gather(plan, res, first, vr6_index)
    article = [p for p in pack.passages if p.kind == "paragraph" and p.article == "Battle of Bakhmut"]
    assert [vr6_index.text(p.text_id)["index"] for p in article] == [0, 1, 2]
    small = deep.gather(plan, res, first, vr6_index, budget_words=12)
    assert sum(p.words for p in small.passages if p.kind == "paragraph") <= 12


def test_the_deeper_answer_is_written_by_the_deep_model_from_more_text(vr6_index):
    writer = FakeLLM()
    out = pipeline.run("Dig deeper", vr6_index, None, deep_llm=writer,
                       history=[turn("Who attacked Bakhmut?", status="answered")])
    r = out["result"]
    assert writer.messages[0] == ("system", DEEP_PROMPT)
    assert writer.kwargs["method"] == "json_schema"   # Claude Sonnet 5.5 refuses a forced tool call
    assert r.meta.search == "deeper" and r.shape == "deeper" and r.dig_deeper is None
    assert r.citations and r.citations[0].id == "S1"
    assert "Wagner Group fighters attacked Bakhmut." in writer.messages[1][1]


# --- when it's offered ---------------------------------------------------------------------------

def test_answered_level_is_read_leniently():
    assert [answered_level(v) for v in ('"Partly"', "partially", "No.", "no", "yes", None, "")] == \
        ["partly", "partly", "no", "no", "yes", "yes", "yes"]


def test_says_not_answered():
    for text in ("The passages do not name the commander.", "The corpus doesn't say who ordered it.",
                 "No information about this is given.", "It is not stated which units fought there."):
        assert deep.says_not_answered(text), text
    for text in ("Wagner Group fighters attacked Bakhmut [S1].", "Not only Bakhmut but Soledar was hit."):
        assert not deep.says_not_answered(text), text


def _setup(gi, question="Who defended Bakhmut?"):
    plan = _plan(question, ("Bakhmut", "LOC"), relations=["ATTACKED"])
    res = resolve(plan, gi)
    pack = build_evidence(plan, retrieve(plan, res, gi), gi)
    return plan, res, pack


def test_an_incomplete_answer_with_more_text_in_the_corpus_is_offered_a_deeper_search(vr6_index):
    plan, res, pack = _setup(vr6_index)
    answer = Answer(text="The passages do not say who defended Bakhmut.", status="answered", grounded=True,
                    shape=pack.shape, answered="no")
    dig = deep.offer(plan, res, pack, answer, vr6_index)
    assert dig is not None and dig.question == "Who defended Bakhmut?" and dig.prompt == "Dig deeper"
    assert "Bakhmut" in dig.about


def test_no_offer_for_a_full_answer_or_an_off_topic_question(vr6_index):
    plan, res, pack = _setup(vr6_index)
    full = Answer(text="Wagner Group fighters attacked Bakhmut [S1].", status="answered", grounded=True,
                  shape=pack.shape, answered="yes")
    assert deep.offer(plan, res, pack, full, vr6_index) is None
    # "partly" alone isn't enough: the answer must also say what the passages don't say
    partly = full.model_copy(update={"answered": "partly"})
    assert deep.offer(plan, res, pack, partly, vr6_index) is None
    says = partly.model_copy(update={"text": "The passages do not name who defended it."})
    assert deep.offer(plan, res, pack, says, vr6_index) is not None
    where = plan.model_copy(update={"type": "entity_places"})   # a "where" question: the map is the answer
    assert deep.offer(where, res, pack, says, vr6_index) is None
    off = plan.model_copy(update={"type": "out_of_scope", "in_scope": False})
    empty = Answer(text="I don't know.", status="out_of_scope", grounded=False, shape=pack.shape)
    assert deep.offer(off, res, pack, empty, vr6_index) is None


def test_the_offer_is_in_the_result_and_at_the_end_of_the_answer(vr6_index):
    plan, res, pack = _setup(vr6_index)
    writer = FakeLLM(WriteDraft(answer="The passages do not say who defended Bakhmut.", answered="no"))
    # steps ⑤ and ⑥ as pipeline.run() runs them, on a fixed plan
    from result import build_result
    from writer import write
    answer = write(plan, pack, writer)
    assert answer.answered == "no"
    r = build_result(plan, res, retrieve(plan, res, vr6_index), pack, answer, vr6_index)
    dig = deep.offer(plan, res, pack, answer, vr6_index)
    deep.attach(r, dig)
    assert r.dig_deeper.question == "Who defended Bakhmut?"
    assert r.answer.endswith(f"({deep.TAKES}).") and "type “dig deeper”" in r.answer_plain
