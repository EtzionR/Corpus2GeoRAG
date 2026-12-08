"""Dig deeper (P2-82): when it runs (by itself or asked for), what it reads, what the answer says. LLM faked."""
import pytest
from langchain_core.messages import AIMessage

import deep
import pipeline
from evidence import build_evidence
from planner import EntityMention, QueryPlan
from resolver import resolve
from retrieve import retrieve
from writer import DEEP_PROMPT, Answer, WriteDraft, answered_level


class FakeLLM:
    """Records what it was asked to write and how; answers with a fixed draft. Any other call (understand, the
    resolver's pick) gets no usable answer, so those steps use their rules."""

    def __init__(self, draft=None, cost=0.01):
        self.draft = draft or WriteDraft(answer="Wagner Group fighters attacked Bakhmut [S1].", answered="yes")
        self.cost, self.schema = cost, None
        self.messages, self.kwargs, self.calls = None, None, 0

    def with_structured_output(self, schema, **kwargs):
        self.schema = schema
        if schema is WriteDraft:
            self.kwargs = kwargs
        return self

    def invoke(self, messages):
        if self.schema is not WriteDraft:
            return {"raw": AIMessage(content=""), "parsed": None, "parsing_error": None}
        self.calls += 1
        self.messages = messages
        raw = AIMessage(content="", response_metadata={"model_name": "fake/model", "token_usage": {"cost": self.cost}},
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
    first = build_evidence(plan, retrieve(plan, res, vr6_index), vr6_index)
    pack = deep.gather(plan, res, first, vr6_index)
    texts = [p.text for p in pack.passages if p.kind == "paragraph"]
    # never less than the first answer read
    assert {p.text_id for p in first.passages if p.kind != "summary"} <= {p.text_id for p in pack.passages}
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


def test_events_named_after_a_subject_are_read_whole(vr6_index):
    # "Vuhledar" -> "Battle of Vuhledar": here, Bakhmut -> its battle and the attacks on it, not "Article about ..."
    assert deep.named_articles(vr6_index, ["Bakhmut"]) == ["Battle of Bakhmut", "Attacks on Bakhmut"]
    plan = _plan("Who defended Bakhmut?", ("Bakhmut", "LOC"))
    res = resolve(plan, vr6_index)
    pack = deep.gather(plan, res, build_evidence(plan, retrieve(plan, res, vr6_index), vr6_index), vr6_index)
    texts = [p.text for p in pack.passages if p.kind == "paragraph"]
    # read because it is in an event named after Bakhmut, though it has none of the question's words
    assert "Telegram posts claimed Bakhmut was captured." in texts


def test_titles_with_the_questions_words_stand_in_when_the_subjects_are_broad(vr6_index):
    assert deep.titled_articles(vr6_index, "Who won the battle for Bakhmut?") == ["Battle of Bakhmut"]
    assert deep.titled_articles(vr6_index, "What did Russia and Ukraine do?") == []   # country words alone


def test_a_broad_subject_does_not_crowd_out_a_specific_one(vr6_index, monkeypatch):
    plan = _plan("Where were Bakhmut and Ukraine mentioned?", ("Bakhmut", "LOC"), ("Ukraine", "LOC"), type="about")
    res = resolve(plan, vr6_index)
    first = build_evidence(plan, retrieve(plan, res, vr6_index), vr6_index)

    def texts():
        return [p.text for p in deep.gather(plan, res, first, vr6_index).passages if p.kind == "paragraph"]

    assert any(t.startswith("Ukraine is mentioned here") for t in texts())
    monkeypatch.setattr(deep, "BROAD_TEXTS", 20)   # Ukraine (30 paragraphs) is broad, Bakhmut (12) is not
    assert not any(t.startswith("Ukraine is mentioned here") for t in texts())
    assert any(t.startswith("Bakhmut is mentioned here") for t in texts())


def test_the_deeper_answer_is_written_by_the_deep_model_from_more_text(vr6_index):
    writer = FakeLLM()
    out = pipeline.run("Dig deeper", vr6_index, None, deep_llm=writer,
                       history=[turn("Who attacked Bakhmut?", status="answered")])
    r = out["result"]
    assert writer.messages[0] == ("system", DEEP_PROMPT)
    assert writer.kwargs["method"] == "json_schema"   # Claude Sonnet 5.5 refuses a forced tool call
    assert r.meta.search == "deeper" and r.shape == "deeper" and r.dig_deeper is None
    assert r.answer.startswith("I dug deeper for this answer") and r.answer_plain.startswith("I dug deeper")
    assert r.citations and r.citations[0].id == "S1"
    assert "Wagner Group fighters attacked Bakhmut." in writer.messages[1][1]


# --- when it runs --------------------------------------------------------------------------------

def test_answered_level_is_read_leniently():
    assert [answered_level(v) for v in ('"Partly"', "partially", "No.", "no", "yes", None, "")] == \
        ["partly", "partly", "no", "no", "yes", "yes", "yes"]


def test_says_not_answered():
    for text in ("The passages do not name the commander.", "The corpus doesn't say who ordered it.",
                 "No information about this is given.", "It is not stated which units fought there."):
        assert deep.says_not_answered(text), text
    for text in ("Wagner Group fighters attacked Bakhmut [S1].", "Not only Bakhmut but Soledar was hit.",
                 "Snow fell on Bakhmut."):
        assert not deep.says_not_answered(text), text


def _setup(gi, question="Who defended Bakhmut?"):
    plan = _plan(question, ("Bakhmut", "LOC"), relations=["ATTACKED"])
    res = resolve(plan, gi)
    pack = build_evidence(plan, retrieve(plan, res, gi), gi)
    return plan, res, pack


def test_an_incomplete_answer_with_more_text_in_the_corpus_is_dug_into(vr6_index):
    plan, res, pack = _setup(vr6_index)
    answer = Answer(text="The passages do not say who defended Bakhmut.", status="answered", grounded=True,
                    shape=pack.shape, answered="no")
    assert "Bakhmut" in deep.should_dig(plan, res, pack, answer, vr6_index)


def test_no_digging_for_a_full_answer_a_where_question_or_an_off_topic_one(vr6_index):
    plan, res, pack = _setup(vr6_index)
    full = Answer(text="Wagner Group fighters attacked Bakhmut [S1].", status="answered", grounded=True,
                  shape=pack.shape, answered="yes")
    assert deep.should_dig(plan, res, pack, full, vr6_index) is None
    # "partly" alone isn't enough: the answer must also say what the passages don't say
    partly = full.model_copy(update={"answered": "partly"})
    assert deep.should_dig(plan, res, pack, partly, vr6_index) is None
    says = partly.model_copy(update={"text": "The passages do not name who defended it."})
    assert deep.should_dig(plan, res, pack, says, vr6_index)
    where = plan.model_copy(update={"type": "entity_places"})   # a "where" question: the map is the answer
    assert deep.should_dig(where, res, pack, says, vr6_index) is None
    off = plan.model_copy(update={"type": "out_of_scope", "in_scope": False})
    empty = Answer(text="I don't know.", status="out_of_scope", grounded=False, shape=pack.shape)
    assert deep.should_dig(off, res, pack, empty, vr6_index) is None


def test_overview_questions_are_told_apart_from_questions_for_one_fact():
    for q in ("What happened in Kharkiv?", "what's happening in Kherson", "What is going on in Bakhmut?",
              "What happened on 24 February 2022?", "Tell me about Bakhmut", "Can you tell me more about Mariupol?",
              "And what happened in Izium?", "What do you know about the Wagner Group?", "Describe the Siege of Mariupol",
              "Give me an overview of the Kursk incursion", "History of Crimea"):
        assert deep.is_overview(q), q
    for q in ("Who commanded the defence of Mariupol?", "Which Russian forces fought at Bakhmut?",
              "What sank the cruiser Moskva?", "Tell me who ordered the withdrawal from Avdiivka",
              "Who attacked Mariupol in May 2022?", "When did Kherson fall?", "What weapons were used in Bucha?",
              "Where is Avdiivka?", "", None):
        assert not deep.is_overview(q), q


def test_an_overview_question_is_not_dug_into(vr6_index):
    """"What happened in Kharkiv?" dug deeper every time (18-20 s and a Sonnet call): an overview's first answer
    nearly always notes a gap. The same incomplete answer to a question for one fact is still dug into."""
    plan, res, pack = _setup(vr6_index, "What happened in Bakhmut?")
    says = Answer(text="The passages do not say who defended Bakhmut.", status="answered", grounded=True,
                  shape=pack.shape, answered="partly")
    assert deep.should_dig(plan, res, pack, says, vr6_index) is None
    fact = plan.model_copy(update={"question": "Who defended Bakhmut?"})
    assert deep.should_dig(fact, res, pack, says, vr6_index)


SHORT = WriteDraft(answer="The passages do not say who defended Bakhmut.", answered="no")
FULL = WriteDraft(answer="Wagner Group fighters attacked Bakhmut [S1].", answered="yes")


@pytest.fixture
def fixed_plan(monkeypatch):
    """Step ① as if the LLM read the question: "Who defended Bakhmut?", about Bakhmut."""
    def understand(question, **kw):
        return _plan(question, ("Bakhmut", "LOC"), relations=["ATTACKED"])
    monkeypatch.setattr(pipeline, "understand", understand)
    monkeypatch.setattr(deep, "understand", understand)


def test_auto_digs_deeper_in_the_same_call_and_says_so(vr6_index, fixed_plan):
    first, deeper = FakeLLM(SHORT, cost=0.001), FakeLLM(FULL, cost=0.02)
    out = pipeline.run("Who defended Bakhmut?", vr6_index, first, deep_llm=deeper)
    r = out["result"]
    assert first.calls == 1 and deeper.calls == 1 and deeper.messages[0] == ("system", DEEP_PROMPT)
    assert r.answer.startswith(deep.notice(["Bakhmut"]) + "\n\n")
    assert "Wagner Group fighters attacked Bakhmut" in r.answer
    assert r.meta.search == "deeper" and r.shape == "deeper" and r.dig_deeper is None
    assert r.meta.llm_calls == 2 and r.meta.cost_usd == pytest.approx(0.021)   # both answers are paid for
    assert out["first"]["result"].answer == SHORT.answer   # the first answer stays in the trace
    assert any("the first answer was" in n for n in r.notes)


def test_a_full_answer_is_not_dug_into(vr6_index, fixed_plan):
    out = pipeline.run("Who defended Bakhmut?", vr6_index, FakeLLM(FULL), deep_llm=NoLLM())
    assert out["result"].meta.search == "normal" and "first" not in out


def test_when_the_deeper_answer_fails_the_first_one_stands(vr6_index, fixed_plan):
    broken = FakeLLM(cost=0.0)
    broken.draft = None   # the deep model answers nothing usable, twice
    out = pipeline.run("Who defended Bakhmut?", vr6_index, FakeLLM(SHORT), deep_llm=broken)
    assert broken.calls == 2
    assert out["result"].answer == SHORT.answer and out["result"].meta.search == "normal" and "first" not in out


def test_later_returns_the_first_answer_now_and_the_deeper_one_when_asked(vr6_index, fixed_plan):
    out = pipeline.run("Who defended Bakhmut?", vr6_index, FakeLLM(SHORT), deep_llm=NoLLM(), deep_dive="later")
    r = out["result"]
    assert r.answer == f"{SHORT.answer}\n\n{deep.digging(['Bakhmut'])}" and r.meta.search == "normal"
    assert r.dig_deeper.prompt == "Dig deeper" and r.dig_deeper.question == "Who defended Bakhmut?"
    # the UI sends the prompt, with this turn in the history
    deeper = FakeLLM(FULL)
    history = [{"query": "Who defended Bakhmut?", "response": r.model_dump(mode="json", exclude_none=True)}]
    second = pipeline.run(r.dig_deeper.prompt, vr6_index, FakeLLM(SHORT), history=history, deep_llm=deeper,
                          deep_dive="later")["result"]
    assert deeper.calls == 1 and second.meta.search == "deeper"
    assert second.answer.startswith(deep.notice(["Bakhmut"])) and "Wagner Group fighters" in second.answer


def test_off_never_digs(vr6_index, fixed_plan):
    r = pipeline.run("Who defended Bakhmut?", vr6_index, FakeLLM(SHORT), deep_llm=NoLLM(), deep_dive="off")["result"]
    assert r.answer == SHORT.answer and r.dig_deeper is None
    with pytest.raises(ValueError):
        pipeline.run("Who defended Bakhmut?", vr6_index, FakeLLM(SHORT), deep_dive="sometimes")


def test_the_notice_names_the_subjects_but_not_a_country(vr6_index):
    plan = _plan("Which generals were killed in Ukraine?", ("Ukraine", "LOC"), ("Bakhmut", "LOC"))
    assert deep.about_line(vr6_index, resolve(plan, vr6_index)) == ["Bakhmut"]
    only = _plan("Which generals were killed in Ukraine?", ("Ukraine", "LOC"))
    assert deep.about_line(vr6_index, resolve(only, vr6_index)) == []   # still digs; the notice names nothing
    assert deep.notice([]) == "I dug deeper for this answer, reading more of the corpus."
