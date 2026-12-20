"""A follow-up becomes a complete question (followup.py), and a topic list keeps only places where it happened (topic_check.py)."""
import httpx
import networkx as nx
import openai
import pytest

import followup
import topic_check
from dates import parse_period
from followup import FullQuestion, complete, item_number
from graph_index import GraphIndex
from langchain_core.messages import AIMessage
from planner import Area, PlanDraft, QueryPlan, understand
from resolver import Resolution
from retrieve import retrieve
from topic_check import Checks, PlaceCheck

BOX = Area(kind="polygon", coordinates=[[[36.0, 47.0], [39.0, 47.0], [39.0, 49.5], [36.0, 49.5], [36.0, 47.0]]])
HISTORY = [{"query": "Drone attacks in this bounding box", "response": {
    "geo_locations": [{"number": 1, "id": "Donetsk", "label": "Donetsk"}, {"number": 3, "id": "Mariupol", "label": "Mariupol"}],
    "meta": {"area": {"kind": "polygon", "coordinates": BOX.coordinates}}}}]


class Fake:
    """Answers each structured call with reply(schema, message); records the messages."""

    def __init__(self, reply):
        self.reply, self.sent = reply, []

    def with_structured_output(self, schema, **kwargs):
        fake = self

        class _Call:
            def invoke(self, messages):
                fake.sent.append(messages[-1][1])
                out = fake.reply(schema, messages[-1][1])
                if isinstance(out, Exception):
                    raise out
                return {"raw": AIMessage(content=""), "parsed": out, "parsing_error": None}
        return _Call()


def down():
    return openai.APIConnectionError(request=httpx.Request("POST", "http://x"))


def test_a_follow_up_by_number_keeps_the_topic():
    llm = Fake(lambda s, m: FullQuestion(depends_on_chat=True, question="Drone attacks in Mariupol"))
    full = complete("Give me more data about point 3", None, HISTORY, llm)
    assert (full.question, full.area, full.history) == ("Drone attacks in Mariupol", None, [])
    assert full.note == "understood as: Drone attacks in Mariupol"
    assert "Q1: Drone attacks in this bounding box" in llm.sent[0] and "3. Mariupol" in llm.sent[0]


def test_the_marked_area_comes_back_from_the_chat_unless_a_new_one_is_marked():
    llm = Fake(lambda s, m: FullQuestion(depends_on_chat=True, question="Missile attacks in this bounding box", about_marked_area=True))
    assert complete("what about missiles?", None, HISTORY, llm).area == BOX
    new = Area(kind="point", coordinates=[30.5, 50.4])
    assert complete("what about missiles?", new, HISTORY, llm).area == new


def test_the_words_this_bounding_box_are_enough_when_the_llm_forgets_the_area():
    q = "Who carried out the drone attacks in this bounding box?"
    llm = Fake(lambda s, m: FullQuestion(depends_on_chat=True, question=q, about_marked_area=False))
    assert complete("Who carried them out?", None, HISTORY, llm).area == BOX
    draft = PlanDraft(type="relation", keywords=["drone"], relations=["ATTACKED"], refers_to_map=False)
    plan = understand(q, area=BOX, llm=Fake(lambda s, m: draft))
    assert plan.type == "area_topic" and plan.area == BOX


def test_a_complete_question_stays_as_typed():
    llm = Fake(lambda s, m: FullQuestion(depends_on_chat=False, question="What happened in the city of Odesa?"))
    full = complete("What happened in Odesa?", None, HISTORY, llm)
    assert full.question == "What happened in Odesa?" and full.note is None and full.history == []


@pytest.mark.parametrize("question, history", [("Where is Kyiv?", HISTORY), ("show me more", HISTORY), ("Tell me about number 900", HISTORY),
                                               ("Give me more data about point 3", [])])
def test_no_call_when_there_is_nothing_to_complete(question, history):
    llm = Fake(lambda s, m: pytest.fail("no LLM call expected"))
    full = complete(question, None, history, llm)
    assert full.question == question and full.history == history


def test_if_the_llm_is_down_the_question_goes_on_as_it_is():
    full = complete("more about point 3", None, HISTORY, Fake(lambda s, m: down()))
    assert full.question == "more about point 3" and full.history == HISTORY


def test_numbers_are_read_in_the_usual_wordings():
    assert [item_number(q) for q in ("point 3", "number four", "#12", "location number 7", "Drone attacks in 2024")] == [3, 4, 12, 7, None]


# --- The topic check -----------------------------------------------------------------------------------------------------

def drone_graph() -> GraphIndex:
    """12 places in the box: P0-P9 hit by drones; "Far" only shares the paragraph; "Druzhne" is the one in Crimea."""
    G, tid = nx.Graph(), [0]

    def add(text, names):
        n = f"TEXT_{tid[0]}"
        G.add_node(n, type="TEXT", text_id=tid[0], text=text, source="Timeline", index=tid[0], title=None, sub_title=None)
        tid[0] += 1
        for name in names:
            if name not in G:
                G.add_node(name, type="LOC", latitude=48.0 + len(G) / 1000, longitude=37.0, place_type="town", importance=0.1,
                           address=f"{name}, Donetsk Oblast, Ukraine")
            i = text.index(name)
            G.add_edge(name, n, weight=1, relations={"IN_THE_TEXT": [{"start": i, "end": i + len(name)}]})
    for k in range(10):
        add(f"A drone struck a depot in Plac{'abcdefghij'[k]}.", [f"Plac{'abcdefghij'[k]}"])
    add("A drone hit a bus. The driver lived. Nobody else was hurt. Mortars fell on Farville.", ["Farville"])
    add("Missile systems near Druzhne, Crimea, were hit by a drone.", ["Druzhne"])
    return GraphIndex(G)


def run_check(gi, llm):
    plan = QueryPlan(question="Drone attacks in this bounding box", type="area_topic", keywords=["drone"], relations=["ATTACKED"],
                     area=BOX, source="llm")
    ret = retrieve(plan, Resolution(), gi)
    assert len(ret.places) == 12
    return topic_check.check(plan, ret, gi, llm)


def judge(schema, message):
    names = [line.split(". ", 1)[1] for line in message.splitlines() if line[:1].isdigit()]
    return Checks(places=[PlaceCheck(place="Bystander", what="", happened_there=True)] + [   # an extra place it only read about
        PlaceCheck(place=n, what="hit", happened_there=n != "Placa", region_in_text="Crimea" if n == "Druzhne" else "", text=1)
        for n in names])


@pytest.fixture(autouse=True)
def forget():
    topic_check._checked.clear()


def test_only_places_where_it_happened_are_kept():
    ret = run_check(drone_graph(), Fake(judge))
    names = {h.group.id for h in ret.places}
    assert names == {f"Plac{c}" for c in "bcdefghij"}        # not Placa (the LLM), Farville (too far), Druzhne (another region)
    assert ret.checked == "drone attacks" and ret.dropped == 3
    assert any("same name elsewhere: Druzhne" in n for n in ret.notes)


def test_the_same_question_again_asks_the_llm_nothing():
    gi, llm = drone_graph(), Fake(judge)
    first = run_check(gi, llm)
    calls = len(llm.sent)
    assert [h.group.id for h in run_check(gi, llm).places] == [h.group.id for h in first.places] and len(llm.sent) == calls


@pytest.mark.parametrize("llm", [None, Fake(lambda s, m: down())])
def test_without_the_llm_the_word_rule_decides(llm):
    names = {h.group.id for h in run_check(drone_graph(), llm).places}
    assert "Farville" not in names and {f"Plac{c}" for c in "abcdefghij"} <= names


def test_with_a_period_only_texts_dated_in_it_prove_a_place(monkeypatch):
    gi = drone_graph()
    monkeypatch.setattr(topic_check.D, "has_dates", lambda g: True)
    monkeypatch.setattr(topic_check.D, "texts_in", lambda g, period: {1, 2})       # only Placb's and Placc's paragraphs
    plan = QueryPlan(question="Drone attacks in this bounding box", type="area_topic", keywords=["drone"], relations=["ATTACKED"],
                     area=BOX, source="llm")
    ret = retrieve(plan, Resolution(), gi)
    plan.period = parse_period(["in 2025"])
    assert {h.group.id for h in topic_check.check(plan, ret, gi, Fake(judge)).places} == {"Placb", "Placc"}
