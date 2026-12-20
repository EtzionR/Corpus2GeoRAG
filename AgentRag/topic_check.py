"""Between steps ③ and ④: did what the question asks about happen at each place, or is the place only named near the word?
(DECISIONS_LOG P2-84)

"Drone attacks in this bounding box" found every place in the box that shares a paragraph with the word "drone": 205 places,
of which about 75 had a drone attack (checked by hand, 2026-12-20). The rest were shelled the same day, or are the home of a
drone unit, or share the name of a village in another region. Two steps decide:
  1. code    - the place and the topic must stand in the same sentence or in neighbouring ones
  2. the LLM - says what those sentences report at the place, then whether that is what was asked; and which region the text
               puts the place in, which code compares with the map pin's region
Only for lists of places (more than LIST_MIN_PLACES). If the LLM can't be reached, a stricter word rule decides instead.
"""
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Literal, Optional

import openai
from langchain_core.exceptions import OutputParserException
from pydantic import BaseModel, Field, ValidationError

import dates as D
import graph_tools as T
from evidence import LIST_MIN_PLACES, sentence_ranges
from graph_index import GraphIndex
from llm_calls import structured_call
from planner import QueryPlan
from retrieve import Retrieval, ToolStep, topic_words

MAX_GAP = 1          # sentences between the place and the topic word
TEXTS_PER_PLACE = 6
BATCH = 4            # places per call; the calls run side by side
MAX_CHECKED = 240    # places checked by the LLM; beyond them the word rule decides
WORKERS = 40
EVENT_WORDS = re.compile(r"\b(attack|assault|str(?:ike|uck|iking)|hit|bomb|shell|destroy|damag|target|explo|kill|injur|wound|crash|drop)\w*", re.I)
_REGION = re.compile(r"([A-Z][\w'’-]+)\s+(?:Oblast|Krai|Region)|\b(Crimea|Sevastopol)\b", re.I)


class PlaceCheck(BaseModel):
    place: str = Field(description="The place's name, copied.")
    what: str = Field(description="What the texts say happened at this place, in under 12 words; 'nothing' if it is named for another reason.")
    happened_there: bool
    text: int = Field(default=0, description="The number of the text that says so most clearly; 0 if none does.")
    region_in_text: str = Field(default="", description="The oblast, region or city the text or the article's title puts this place in, "
                                                        "if it says so ('Crimea', 'Kherson Oblast', 'Dnipro'); otherwise empty.")


# Answers already given, by what was asked about which texts: a follow-up about the same box ("who carried them out?") and a
# repeated question get the same places again, at once.
_checked: dict[tuple, list] = {}


class Checks(BaseModel):
    places: list[PlaceCheck]


PROMPT = """You check search results for a map. You get what the user asked about and numbered places, each with short texts that name it (with the
article's title). For every place, in order, first say what its texts report AT that place, then whether that is what
was asked about:
- happened_there true: a text says it happened at that place, right next to it, or to something or someone there. For attacks:
  something or someone there was hit, struck, bombed or targeted, or the attack was shot down on its way there. For a large place
  (an oblast, a river, a road), anywhere in it or on it counts. One text that says so is enough, whatever the others say.
- happened_there false: it happened somewhere else in the text, or the place is named for another reason (other fighting or
  shelling, where a unit is based); or the thing asked about was only seen, used, jammed, stored or made there. A drone factory
  or drone base hit by missiles, or by means the text doesn't name, is not a drone attack.
- region_in_text: copy the region or city only if the text or title says where THIS place is.
Use only the texts. Give exactly one entry per place."""


def region_of(gi: GraphIndex, address: Optional[str]) -> Optional[str]:
    m = _REGION.search(address or "")
    return _same((m[1] or m[2])) if m else None


def _same(region: str) -> str:
    r = region.lower().replace("zaporizhzhia", "zaporizhia").replace("’", "'")
    return "crimea" if r == "sevastopol" else r


def other_region(gi: GraphIndex, said: str, gid: str) -> bool:
    """The text puts the place in another region than its pin: a place of the same name (Druzhne, Crimea, pinned in Donetsk)."""
    pin = region_of(gi, gi.group(gid).place.address if gi.group(gid).place else None)
    if not said.strip() or not pin:
        return False
    m = _REGION.search(said)
    if m:
        return _same(m[1] or m[2]) != pin
    city = gi.group_of.get(said.strip())   # "Dnipro": the region of the city the text is about
    if not city or city == gid or not gi.group(city).place:
        return False
    home = region_of(gi, gi.group(city).place.address)
    return home is not None and home != pin


def near(gi: GraphIndex, gid: str, keywords: list[str], dated: Optional[set] = None) -> list[tuple[float, T.Pointer, str]]:
    """The place's texts where the topic stands within MAX_GAP sentences of its name, closest first."""
    out = []
    for p in T.mentions(gi, gid):
        if dated is not None and p.text_id not in dated:
            continue
        text = gi.text(p.text_id)["text"]
        words = T.keyword_spans(text, keywords)
        if not words:
            continue
        ranges = sentence_ranges(text)

        def at(spans):
            return [(i, s) for s in spans for i, (a, b) in enumerate(ranges) if a <= s[0] < b]
        gap, dist, i, j, ps, ks = min((abs(i - j), abs(ps[0] - ks[0]), i, j, ps, ks) for i, ps in at(p.spans) for j, ks in at(words))
        if gap > MAX_GAP:
            continue
        a, b = ranges[min(i, j)][0], ranges[max(i, j)][1]
        event = bool(EVENT_WORDS.search(text[a:b]))
        out.append((gap - 0.5 * event + dist / 10000, T.Pointer(text_id=p.text_id, spans=sorted([ps, ks])), text[a:b]))
    return sorted(out, key=lambda c: c[0])


def by_words(found: list) -> bool:
    """The rule without an LLM: one sentence names the place, the topic and something happening."""
    return any(score < 0 for score, _, _ in found)   # gap 0 and an event word


def topic_of(plan: QueryPlan) -> str:
    """What to look for, the same for every wording of the question: "drone attacks", "protest"."""
    words = " ".join(topic_words(plan.keywords))
    attack = "ATTACKED" in plan.relations or any(k.lower().startswith(("attack", "strike")) for k in plan.keywords)
    return f"{words} attacks" if attack and "attack" not in words else words


def check(plan: QueryPlan, ret: Retrieval, gi: GraphIndex, llm) -> Retrieval:
    if plan.type != "area_topic" or len(ret.places) <= LIST_MIN_PLACES or not plan.keywords:
        return ret
    start = time.time()
    keywords = topic_words(plan.keywords)
    # "in 2025": only texts dated in 2025 can prove it, and only they are cited
    dated = set(D.texts_in(gi, plan.period)) if plan.period and D.has_dates(gi) else None
    found = {h.group.id: near(gi, h.group.id, keywords, dated) for h in ret.places}
    close = [h for h in ret.places if found[h.group.id]]
    asked, rest = close[:MAX_CHECKED] if llm else [], close[MAX_CHECKED:] if llm else close
    keep = {h.group.id for h in rest if by_words(found[h.group.id])}
    batches = [asked[i:i + BATCH] for i in range(0, len(asked), BATCH)]
    wrong_pin, unreachable, topic, proof = [], 0, topic_of(plan), {}

    def ask(batch):
        body = "\n".join(f"{n}. {h.group.id}\n" + "\n".join(
            f"   text {i} [{gi.text(p.text_id)['source']}]: {text[:600]}"
            for i, (_, p, text) in enumerate(found[h.group.id][:TEXTS_PER_PLACE], 1)) for n, h in enumerate(batch, 1))
        if (topic, body) in _checked:
            return _checked[topic, body], None
        for _ in (1, 2):
            try:
                draft, call = structured_call(llm, Checks, [("system", PROMPT), ("human", f"ASKED ABOUT: {topic}\n\n{body}")],
                                              step="check")
            except (ValidationError, OutputParserException, ValueError):
                continue
            except openai.APIError:
                return None, None
            if not isinstance(draft, Checks):
                continue
            # matched by name: the model sometimes adds places it only read about in the texts
            by_name = {a.place.strip().lower(): a for a in reversed(draft.places)}
            answers = [by_name.get(h.group.id.lower()) for h in batch]
            if None not in answers:
                _checked[topic, body] = answers
                return answers, call
        return None, None

    with ThreadPoolExecutor(WORKERS) as pool:
        for batch, (answers, call) in zip(batches, pool.map(ask, batches)):
            if call:
                ret.llm_calls.append(call)
            if answers is None:
                unreachable += len(batch)
                keep |= {h.group.id for h in batch if by_words(found[h.group.id])}
                continue
            for h, a in zip(batch, answers):
                if a.happened_there and other_region(gi, a.region_in_text, h.group.id):
                    wrong_pin.append(h.group.id)
                elif a.happened_there:
                    keep.add(h.group.id)
                    proof[h.group.id] = a.text
    before = len(ret.places)
    kept = [h for h in ret.places if h.group.id in keep]
    for h in kept:   # count and cite only the texts where the place and the topic stand together
        pointers = [p for _, p, _ in found[h.group.id]]
        n = proof.get(h.group.id, 0)
        if 1 < n <= min(len(pointers), TEXTS_PER_PLACE):   # the text that proves it is read and cited first
            pointers.insert(0, pointers.pop(n - 1))
        h.records, h.pointers, h.pointers_total = len(pointers), pointers[:T.MAX_POINTERS], len(pointers)
    ret.places, ret.checked = kept, topic
    ret.dropped = before - len(kept)
    ret.steps.append(ToolStep(tool="topic check", params={"keywords": keywords, "calls": len(batches)},
                              found=f"{len(kept)} of {before} places", seconds=round(time.time() - start, 2)))
    ret.notes.append(f"{before} places share a paragraph with {', '.join(keywords)}; at {len(kept)} the text reports it happening there")
    if wrong_pin:
        ret.notes.append(f"left out, the text is about a place of the same name elsewhere: {', '.join(wrong_pin)}")
    if unreachable:
        ret.notes.append(f"{unreachable} places were checked by the word rule only: the LLM didn't answer")
    return ret
