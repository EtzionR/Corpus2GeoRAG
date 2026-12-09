"""② Resolve: names in a plan -> graph groups and articles. The LLM (for picking) is faked."""
from langchain_core.messages import AIMessage

from planner import Concept, ConceptCandidate, EntityMention, FollowUp, QueryPlan
from resolver import CandidatePick, Resolution, resolve, resolve_name


def plan_with(*entities, concepts=(), follow_up=None, question="q"):
    return QueryPlan(question=question, type="about", source="llm", follow_up=follow_up, concepts=list(concepts),
                     entities=[EntityMention(text=t, name=n, kind=k) for t, n, k in entities])


def one(gi, text, name=None, kind="UNKNOWN", llm=None):
    res = Resolution()
    return resolve_name(text, name or text, kind, gi, "q", llm, res), res


class FakePicker:
    def __init__(self, choice):
        self.choice, self.messages = choice, None

    def with_structured_output(self, schema, **kwargs):
        assert schema is CandidatePick
        return self

    def invoke(self, messages):
        self.messages = messages
        raw = AIMessage(content="", response_metadata={"model_name": "fake/model", "token_usage": {"cost": 0.0}},
                        usage_metadata={"input_tokens": 120, "output_tokens": 5, "total_tokens": 125})
        return {"raw": raw, "parsed": CandidatePick(choice=self.choice), "parsing_error": None}


def test_exact_match_returns_the_whole_group(vr6_index):
    r, _ = one(vr6_index, "Zelenskyy", kind="PER")
    assert (r.status, r.how, r.picked_by, r.group.id) == ("resolved", "exact", "only match", "Zelenskyy")
    assert "Volodymyr Zelenskyy" in r.group.names


def test_normalized_spelling(vr6_index):
    r, _ = one(vr6_index, "kyiv", kind="LOC")
    assert (r.how, r.group.id) == ("normalized", "Kyiv")


def test_typed_text_is_tried_when_the_plan_spelling_fails(vr6_index):
    r, _ = one(vr6_index, text="Kiev", name="Kyyiv", kind="LOC")
    assert r.group.id == "Kyiv"


def test_words_match_finds_a_longer_name(vr6_index):
    r, _ = one(vr6_index, "Zelensky")     # only "Volodymyr Zelensky" contains the word
    assert (r.how, r.group.id) == ("normalized", "Zelenskyy") or (r.how, r.group.id) == ("words", "Zelenskyy")


def test_fuzzy_fixes_a_typo(vr6_index):
    r, _ = one(vr6_index, "Kharkov", kind="LOC")
    assert (r.how, r.group.id) == ("fuzzy", "Kharkiv")


def test_fuzzy_never_matches_on_generic_words_alone(vr6_index):
    r, res = one(vr6_index, "Russian Air Force", kind="ORG")
    assert r.status == "not_found"                 # not "Ukrainian Air Force"
    assert "no graph node or article matches" in res.notes[0]


def test_an_event_resolves_to_its_article(vr6_index):
    r, _ = one(vr6_index, "Battle of Bakhmut", kind="EVENT")
    assert (r.how, r.article.title, r.article.paragraphs) == ("article", "Battle of Bakhmut", 3)
    assert r.article.lead_sentence.startswith("The Battle of Bakhmut was a major battle")
    assert r.group is None


def test_the_expected_kind_filters_candidates(vr6_index):
    r, _ = one(vr6_index, "Bakhmut", kind="LOC")
    assert r.group.type == "LOC"


def test_several_comparable_matches_without_an_llm_take_the_strongest(vr6_index):
    r, _ = one(vr6_index, "Avdiivka")     # a plant (6 texts) and an industrial zone (5)
    assert r.picked_by == "strongest" and r.group.id == "Avdiivka Coke Plant"
    assert [g.id for g in r.alternatives] == ["Avdiivka Industrial Zone"]


def test_the_llm_picks_between_comparable_matches(vr6_index):
    picker = FakePicker("Avdiivka Industrial Zone")
    r, res = one(vr6_index, "Avdiivka", llm=picker)
    assert r.picked_by == "llm" and r.group.id == "Avdiivka Industrial Zone"
    assert [g.id for g in r.alternatives] == ["Avdiivka Coke Plant"]
    assert res.llm_calls[0].step == "resolve"
    sent = picker.messages[1][1]
    assert "id: Avdiivka Coke Plant | ORG" in sent and "id: Avdiivka Industrial Zone | LOC, industrial" in sent


def test_an_unsure_llm_falls_back_to_the_strongest(vr6_index):
    r, _ = one(vr6_index, "Avdiivka", llm=FakePicker("unsure"))
    assert r.picked_by == "strongest" and r.group.id == "Avdiivka Coke Plant"


def test_concept_candidates_need_a_firm_match(vr6_index):
    plan = plan_with(concepts=[Concept(text="the Russian military", candidates=[
        ConceptCandidate(name="General Staff", kind="ORG"),
        ConceptCandidate(name="Ministry of Defence of the Russian Federation", kind="ORG")])])
    res = resolve(plan, vr6_index)
    found = {c.name: c.status for c in res.concepts[0].candidates}
    assert found == {"General Staff": "resolved", "Ministry of Defence of the Russian Federation": "not_found"}


def test_a_follow_up_item_becomes_a_resolved_entity(vr6_index):
    plan = plan_with(follow_up=FollowUp(kind="item", item_number=2, target_id="Kiev", target_label="Kiev"))
    res = resolve(plan, vr6_index)
    assert res.entities[0].group.id == "Kyiv"


# --- An article the question names (P2-83) ----------------------------------------------------

import pytest  # noqa: E402

from resolver import named_articles  # noqa: E402


@pytest.fixture(scope="module")
def titled_index():
    """The stand-in graph plus the articles of the 2026-12-09 corpus update (and look-alikes)."""
    from conftest import build_vr6_graph
    from graph_index import GraphIndex
    G = build_vr6_graph()
    G.add_node("Crimean Bridge", type="LOC", latitude=45.3, longitude=36.5, place_type="bridge", importance=0.6,
               address="Crimean Bridge", geometry_wkt="POINT (36.5 45.3)")
    G.add_node("Bucha", type="LOC", latitude=50.5, longitude=30.2, place_type="town", importance=0.5,
               address="Bucha, Ukraine", geometry_wkt="POINT (30.2 50.5)")
    G.add_node("Iran", type="LOC", latitude=32.0, longitude=53.0, place_type="country", importance=0.9,
               address="Iran", geometry_wkt="POINT (53 32)")
    G.add_node("counteroffensive", type="ORG")   # the real graph has this junk one-paragraph node
    G.add_node("TEXT_8999", type="TEXT", text_id=8999, text="counteroffensive", source="Junk", index=0, title=None,
               sub_title=None)
    G.add_edge("counteroffensive", "TEXT_8999", weight=1, relations={"IN_THE_TEXT": [{"start": 0, "end": 16}]})
    n = 9000
    for title, paragraphs in [("2026 Crimean Bridge attacks", 3), ("Crimean Bridge", 2), ("2023 Crimean Bridge explosion", 2),
                              ("2026 Ukrainian counteroffensives", 3), ("2023 Ukrainian counteroffensive", 4),
                              ("Peace negotiations in the Russo-Ukrainian war (2022–present)", 4),
                              ("Peace negotiations in the Russo-Ukrainian war", 2), ("Bucha massacre", 2),
                              ("2024 northern Kharkiv offensive", 2), ("2026 Iran war", 2),
                              ("Attacks in Russia during the Russo-Ukrainian war (2022–present)", 2)]:
        for i in range(paragraphs):
            G.add_node(f"TEXT_{n}", type="TEXT", text_id=n, text=f"{title}, paragraph {i}.", source=title, index=i,
                       title=None, sub_title=None)
            for place in ("Crimean Bridge", "Bucha", "Iran"):
                if place in title:
                    G.add_edge(place, f"TEXT_{n}", weight=1, relations={"IN_THE_TEXT": [{"start": 0, "end": 1}]})
            n += 1
    return GraphIndex(G)


@pytest.mark.parametrize("question, titles", [
    ("Tell me about the Crimean Bridge attacks", ["2026 Crimean Bridge attacks"]),
    ("Show me the locations connected to the 2026 Crimean Bridge attacks.", ["2026 Crimean Bridge attacks"]),
    ("Which settlements did Ukraine recapture in the 2026 counteroffensives?", ["2026 Ukrainian counteroffensives"]),
    # "(2022–present)" covers 2026; the copy without years fits too but says less
    ("What happened in the peace negotiations in 2026?", ["Peace negotiations in the Russo-Ukrainian war (2022–present)"]),
    ("Tell me about the peace negotiations", ["Peace negotiations in the Russo-Ukrainian war (2022–present)",
                                              "Peace negotiations in the Russo-Ukrainian war"]),
    ("Which Russian units were in Bucha during the massacre?", ["Bucha massacre"]),
    ("Who commanded the 2023 Ukrainian counteroffensive?", ["2023 Ukrainian counteroffensive"]),
    # a node's own article is found by its name, not here; one word, another year or a missing word: nothing
    ("Tell me about the Crimean Bridge", []),
    ("What happened to the Crimean Bridge in November 2026?", []),
    ("Tell me about the counteroffensive", []),
    ("What happened in the counteroffensives in 2024?", []),
    ("Tell me about the Kharkiv offensive", []),
    ("What was Operation Whale?", []),
    # "Russia" is a real word of a title (found on the real graph); a year with a name (a node) is not enough
    ("Drone attacks in Kharkiv in 2024", []),
    ("Drone attacks in Russia in 2024", ["Attacks in Russia during the Russo-Ukrainian war (2022–present)"]),
    ("What did Iran do in 2026?", []),
])
def test_the_article_a_question_names_is_found_by_its_title_words(titled_index, question, titles):
    assert named_articles(question, titled_index) == titles


def test_a_named_article_replaces_the_part_of_its_title_the_plan_had(titled_index):
    plan = plan_with(("Crimean Bridge", "Crimean Bridge", "LOC"), question="Tell me about the Crimean Bridge attacks")
    res = resolve(plan, titled_index)
    assert [(e.name, e.kind) for e in plan.entities] == [("2026 Crimean Bridge attacks", "EVENT")]
    assert res.entities[0].article.title == "2026 Crimean Bridge attacks" and "instead of 'Crimean Bridge'" in res.notes[0]


@pytest.mark.parametrize("typed", ["tell me about crimian bridge attacks", "Tell me about the Kerch bridge attacks"])
def test_a_typo_or_another_name_finds_the_title_through_the_llms_spelling(titled_index, typed):
    # the owner typed "crimian"; step ① spells it "Crimean Bridge" (and "Kerch bridge" too)
    assert named_articles(typed, titled_index) == []
    plan = plan_with((typed.split("about ")[1].removeprefix("the ").removesuffix(" attacks"), "Crimean Bridge", "EVENT"),
                     question=typed)
    res = resolve(plan, titled_index)
    assert [(e.name, e.kind) for e in plan.entities] == [("2026 Crimean Bridge attacks", "EVENT")]
    assert res.entities[0].article.title == "2026 Crimean Bridge attacks"


def test_a_list_of_events_naming_one_becomes_its_places_and_drops_the_guessed_concept(titled_index):
    plan = QueryPlan(question="Which settlements did Ukraine recapture in the 2026 counteroffensives?", type="event_list",
                     source="llm", entities=[EntityMention(text="Ukraine", name="Ukraine", kind="LOC")],
                     concepts=[Concept(text="the 2026 counteroffensives",
                                       candidates=[ConceptCandidate(name="General Staff", kind="ORG")])])
    resolve(plan, titled_index)
    assert plan.type == "event_places" and plan.concepts == []
    assert [e.name for e in plan.entities] == ["2026 Ukrainian counteroffensives", "Ukraine"]


def test_a_who_question_keeps_its_place_and_reads_the_article_too(titled_index):
    plan = plan_with(("Bucha", "Bucha", "LOC"), question="Which Russian units were in Bucha during the massacre?")
    plan.type = "relation"
    resolve(plan, titled_index)
    assert [e.name for e in plan.entities] == ["Bucha massacre", "Bucha"]


def test_an_article_the_plan_already_names_changes_nothing(titled_index):
    plan = plan_with(("2023 Ukrainian counteroffensive", "2023 Ukrainian counteroffensive", "EVENT"),
                     question="Who commanded the 2023 Ukrainian counteroffensive?")
    res = resolve(plan, titled_index)
    assert len(plan.entities) == 1 and res.notes == []
    follow = plan_with(question="Tell me about the Crimean Bridge attacks")
    follow.type = "follow_up"
    resolve(follow, titled_index)
    assert follow.entities == []
