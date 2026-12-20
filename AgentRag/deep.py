"""Dig deeper: a second, slower try at a question the first answer couldn't fully answer (DECISIONS_LOG P2-82).

A normal answer reads a small evidence pack (600-800 words for a fact), chosen by the graph's links. Some answers
are in the corpus but spread over an article: who commanded the defence of Mariupol is in "Siege of Mariupol",
in a few of its many paragraphs. Digging deeper reads whole paragraphs from the articles about the question's
subjects (their own articles and those named after them, like "Battle of Vuhledar"), and paragraphs elsewhere that
mention a subject together with the question's words, up to DEEP_BUDGET_WORDS. It writes the answer with
agent.DEEP_MODEL and writer.DEEP_PROMPT. Citations are checked as in any answer, so the answer still says nothing
the corpus doesn't.

When it runs (owner's decision, 2026-12-07): automatically, when an answer about the war says its material doesn't
answer the question and the corpus has more text about the question's subjects (should_dig()); not for an overview
("What happened in Kharkiv?", "Tell me about Bakhmut": owner, 2026-12-08). The answer then
starts with a notice that the agent dug deeper. A UI that can show two answers in a row asks for deep_dive="later":
the first answer comes back at once with Result.dig_deeper, and the UI sends dig_deeper.prompt for the deeper one.
Typing "dig deeper" also works, for a question the automatic check passed over. A question outside the corpus is
never dug into.
"""
import re
import time
from dataclasses import dataclass, field
from typing import Optional

import dates as D
import graph_tools as T
from evidence import EvidencePack, Passage, build_evidence
from graph_index import GraphIndex, normalize
from planner import PLACE_SEEKING, Area, QueryPlan, _response_of, understand
from resolver import Resolution, resolve
from result import build_result
from retrieve import Retrieval, retrieve
from schema import DigDeeper, Result
from writer import DEEP_PROMPT, Answer, write

DEEP_BUDGET_WORDS = 4000      # whole paragraphs the deeper answer reads (a normal fact reads 600 words)
MIN_MORE_PARAGRAPHS = 3       # dig deeper only if the corpus has at least this many more paragraphs
MAX_POOL = 30000              # paragraphs scored at most ("Russia" is mentioned in far more)
BROAD_TEXTS = 2000            # a subject in more paragraphs than this (Ukraine, Russia, Russian Armed Forces) is broad
NAMED_ARTICLES = 3            # articles named after a subject read, at most, per subject
LEAD_SHARE = 0.4              # share of the budget kept for the main event article ("Snake Island campaign")
DEEP_DIVE_MODES = ("auto", "later", "off")

WHAT = "Dig deeper into what? Ask a question first, then type “dig deeper” to search more of the corpus for it."
ALREADY = ("That answer already came from a deeper search, so there is nothing more to dig. A narrower question, "
           "about one person, place or event, may find more.")
OUTSIDE = ("That question is outside what the corpus covers (the Russia-Ukraine war), so there is nothing deeper "
           "to search.")
NOTHING_MORE = "A deeper search found no more text about this in the corpus than the answer above already used."


def notice(about: list[str]) -> str:
    """The first line of a deeper answer."""
    return f"I dug deeper for this answer, reading more of the corpus about {' and '.join(about)}." if about else \
        "I dug deeper for this answer, reading more of the corpus."


def digging(about: list[str]) -> str:
    """The last line of a first answer when the deeper one follows (deep_dive="later")."""
    return f"I'm digging deeper into the corpus about {' and '.join(about)} for a fuller answer…" if about else \
        "I'm digging deeper into the corpus for a fuller answer…"


# --- Asked for? --------------------------------------------------------------------------------

# "dig deeper", "try harder", "can you look deeper into it?", "Dig deeper: who commanded ...?" ("go further" is not one:
# "go further east" is a question about places)
_DIG = re.compile(r"^\s*(?:(?:please|ok(?:ay)?|so|now)[\s,]+)?(?:(?:can|could|would|will) you\s+)?(?:please\s+)?"
                  r"(?:(?:dig|look|search|try|think|go)\s+(?:a\s+(?:bit|little)\s+)?(?:deeper|harder)"
                  r"|(?:dig|look|search)\s+further)\b(?P<rest>.*)$", re.I | re.S)
_ON = re.compile(r"^(?:on|into|in|about|for|at)\s+", re.I)
_NOTHING_NAMED = re.compile(r"^(?:(?:it|this|that|the (?:last|previous) (?:one|question|answer)|please|again|now)"
                            r"[\s.!?,]*)*$", re.I)


@dataclass
class Ask:
    question: str = ""                              # the question to dig into
    history: list = field(default_factory=list)     # the chat history it was asked with
    area: Optional[dict] = None                     # the marked area that question was about
    stop: Optional[str] = None                      # nothing to dig into, and why (answered without an LLM)
    status: str = "no_data"


def _query_of(turn) -> str:
    return (turn.get("query") if isinstance(turn, dict) else getattr(turn, "query", "")) or ""


def requested(question: str, history: Optional[list]) -> Optional[Ask]:
    """None if the question isn't a request to dig deeper. Otherwise the question to dig into: the one typed after
    "dig deeper:", or else the last question of the chat history that wasn't itself a request to dig deeper."""
    m = _DIG.match(question or "")
    if not m:
        return None
    rest = _ON.sub("", m["rest"].lstrip(" \t\n:;,.!?-").rstrip())
    if len(rest.split()) >= 3 and not _NOTHING_NAMED.match(rest):
        return Ask(question=rest, history=list(history or []))
    history = list(history or [])
    for i in range(len(history) - 1, -1, -1):
        response = _response_of(history[i])
        if (response.get("meta") or {}).get("search") == "deeper":
            return Ask(stop=ALREADY)
        if _DIG.match(_query_of(history[i])):   # an earlier "dig deeper" that had nothing to dig into
            continue
        if response.get("status") == "out_of_scope":
            return Ask(stop=OUTSIDE, status="out_of_scope")
        meta = response.get("meta") or {}   # a follow-up is dug into as the complete question it was understood as
        return Ask(question=meta.get("understood_as") or _query_of(history[i]), history=history[:i], area=meta.get("area"))
    return Ask(stop=WHAT)


# --- What the question is about ----------------------------------------------------------------

def subjects(res: Resolution) -> tuple[list[str], list[str]]:
    """The articles and the graph groups the question is about: its resolved names and concepts."""
    articles, groups = [], []
    for n in list(res.entities) + [c for rc in res.concepts for c in rc.candidates]:
        if n.status != "resolved":
            continue
        if n.article:
            articles.append(n.article.title)
        if n.group:
            groups.append(n.group.id)
            if n.group.own_article:
                articles.append(n.group.own_article)
    return list(dict.fromkeys(articles)), list(dict.fromkeys(groups))


# A question word's start -> how the corpus says it. "Who commanded ..." finds "led", "general", "in charge".
_SENSES = [
    (("command", "charge", "led", "lead", "head", "chief", "general"),
     r"command|in charge|led\b|lead|head|chief|general|colonel|officer"),
    (("defen", "hold", "held"), r"defen|garrison|held\b|hold"),
    (("withdr", "retreat", "pull", "abandon"), r"withdr|retreat|pull(?:ed|ing)? (?:out|back)|abandon"),
    (("order", "decid", "decision"), r"order|decid|decision|instruct"),
    (("kill", "die", "died", "dead", "death"), r"kill|died|dead\b|death|casualt"),
    (("attack", "assault", "fought", "fight", "strike", "shell"), r"attack|assault|fought|fight|strike|offensive|shell"),
    (("force", "troop", "unit", "army", "brigade", "regiment", "battalion"),
     r"forces|troops|brigade|regiment|battalion|division|corps|units?\b|army"),
    (("mutin", "rebel", "revolt", "uprising"), r"mutin|rebel|revolt|uprising"),
    (("captur", "took", "taken", "fell", "fall", "occup", "control"), r"captur|took|taken|fell\b|fall of|occup|control"),
]
_RELATION_SENSES = {"LEADS": "command", "ATTACKED": "attack", "DIED_IN": "kill", "CONTROLS": "captur"}
# words that say nothing about which paragraph answers: question words, and words every paragraph of the corpus has
_PLAIN = {"who", "whom", "whose", "what", "which", "when", "where", "why", "how", "the", "was", "were", "did", "does",
          "is", "are", "and", "for", "with", "that", "this", "from", "about", "tell", "during", "into", "there",
          "their", "have", "has", "been", "after", "before", "many", "much", "more", "most", "some", "any", "other",
          "also", "they", "them", "know", "give", "show", "list", "name", "names", "happened", "happen", "war",
          "russia", "russian", "russians", "ukraine", "ukrainian", "ukrainians", "ukraine's", "russia's", "please"}
_COUNTRY_WORDS = {"russia", "russian", "russians", "ukraine", "ukrainian", "ukrainians"}


def terms(question: str, relations: list[str], subject_words: set[str]) -> list[re.Pattern]:
    """The question's own words (and their usual wording in the corpus), to rank paragraphs by."""
    out: dict[str, re.Pattern] = {}
    for key in (_RELATION_SENSES[r] for r in relations if r in _RELATION_SENSES):
        triggers, pattern = next(s for s in _SENSES if key in s[0])
        out[pattern] = re.compile(rf"\b(?:{pattern})", re.I)
    for w in re.findall(r"[a-z0-9']+", question.lower()):
        if w in _PLAIN or w in subject_words:
            continue
        sense = next((s for s in _SENSES if w.startswith(s[0])), None)
        if not sense and len(w) < 4 and not w.isdigit():
            continue
        if sense:
            out[sense[1]] = re.compile(rf"\b(?:{sense[1]})", re.I)
        elif w.isdigit():
            out[w] = re.compile(rf"\b{w}\b")
        else:
            stem = w[:max(4, len(w) - 2)]
            out[stem] = re.compile(rf"\b{re.escape(stem)}", re.I)
    return list(out.values())


def _has_person(gi: GraphIndex, text_id: int) -> bool:
    return any(gi.G.nodes[m].get("type") == "PER" for m in gi.G.neighbors(f"TEXT_{text_id}"))


# --- More text ---------------------------------------------------------------------------------

def _texts(gi: GraphIndex, gid: str) -> int:
    return len({tid for name in gi.groups.get(gid, []) for tid in gi.text_ids.get(name, [])})


_EVENT_TITLE = re.compile(r"^(?:battle|battles|siege|sinking|capture|liberation|fall|defen[cs]e|attack|attacks|"
                          r"bombing|massacre|occupation|offensive)\b|\b(?:campaign|offensive|counteroffensives?|"
                          r"incursion|invasion|attacks?|massacre|strikes?|explosion|bombing|siege|uprising|"
                          r"rebellion)\b")


def _question_words(question: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", question.lower()) if (len(w) >= 4 or w.isdigit()) and w not in _PLAIN}


def named_articles(gi: GraphIndex, names: list[str], question: str = "", most: int = NAMED_ARTICLES) -> list[str]:
    """Articles about an event named after one subject (names: its names in the graph): Vuhledar -> "Battle of
    Vuhledar", Snake Island -> "Snake Island campaign". Titles with more of the question's words first ("Battle of
    Kyiv (2022)" for a question about 2022), then the shortest ("Battle of X" before "Second Battle of X")."""
    words = _question_words(question)
    found = set()
    for name in dict.fromkeys(names):
        key = normalize(name)
        if len(key) < 4:
            continue
        pattern = re.compile(rf"(?<!\w){re.escape(key)}(?!\w)")
        found |= {title for norm, title in gi.article_by_norm.items()
                  if norm != key and pattern.search(norm) and _EVENT_TITLE.search(norm)}
    return sorted(found, key=lambda t: (-sum(1 for w in words if re.search(rf"(?<!\w){w}(?!\w)", normalize(t))),
                                        len(t), t))[:most]


def _is_country(gi: GraphIndex, gid: str) -> bool:
    return any(gi.G.nodes[n].get("place_type") == "country" for n in gi.groups.get(gid, [gid])[:1] if n in gi.G)


def about_line(gi: GraphIndex, res: Resolution) -> list[str]:
    """What the notice says the agent read more about: the question's subjects, not countries ("about Ukraine" says
    nothing in a corpus about the war)."""
    articles, groups = subjects(res)
    return [x for x in (articles or groups) if not _is_country(gi, x)][:2]


def titled_articles(gi: GraphIndex, question: str, most: int = 2) -> list[str]:
    """For a question with only broad subjects: the articles whose title has at least two of its words, at least one
    of them not a country ("overall Russian commander of the invasion in 2022" -> "2022 Russian invasion of Ukraine")."""
    words = _question_words(question) | {w for w in re.findall(r"[a-z]+", question.lower()) if w in _COUNTRY_WORDS}
    if not words - _COUNTRY_WORDS:
        return []
    scored = []
    for norm, title in gi.article_by_norm.items():
        hit = {w for w in words if re.search(rf"(?<!\w){w}(?!\w)", norm)}
        if len(hit) >= 2 and hit - _COUNTRY_WORDS:
            scored.append((-len(hit), len(title), title))
    return [t for *_, t in sorted(scored)[:most]]



def gather(plan: QueryPlan, res: Resolution, pack: EvidencePack, gi: GraphIndex,
           budget_words: int = DEEP_BUDGET_WORDS) -> EvidencePack:
    """The evidence for a deeper answer: the first pack's places, people and summaries, and in place of its few
    passages, whole paragraphs (up to budget_words), in three takes: the paragraphs the first answer read (up to
    half the budget), the best of the main event article (up to LEAD_SHARE), then the best from anywhere: the
    subjects' own articles, the events named after them, and paragraphs elsewhere that mention a subject with the
    question's words. Ranked by the question's words, and by naming two of the question's subjects at once. They
    are given to the LLM in article order, so each article reads as it was written."""
    own, groups = subjects(res)
    narrow = [g for g in groups if _texts(gi, g) <= BROAD_TEXTS]
    # P2-82: events named after a subject ("Snake Island campaign", "Battle of Vuhledar"; not after a country: too
    # many), read before the subjects' own articles; with only broad subjects, the articles whose title has the
    # question's words ("List of Russian generals killed during the Russo-Ukrainian war")
    named = [t for g in groups if not _is_country(gi, g) for t in named_articles(gi, gi.groups.get(g, []), plan.question)]
    if not narrow and not named:
        named = titled_articles(gi, plan.question)
    articles = list(dict.fromkeys(named + own))
    in_article: dict[int, str] = {}
    for t in articles:
        for tid in gi.articles.get(t, []):
            in_article.setdefault(tid, t)
    mentioned: dict[int, list[str]] = {}
    spans: dict[int, list[list[int]]] = {}
    for gid in groups:
        for p in T.mentions(gi, gid)[:MAX_POOL]:
            mentioned.setdefault(p.text_id, []).append(gid)
            spans.setdefault(p.text_id, []).extend(p.spans)
    if narrow:   # a paragraph found only through "Ukraine" or "Russia" doesn't crowd out those about "Snake Island"
        mentioned = {tid: gids for tid, gids in mentioned.items() if any(g in narrow for g in gids)}
    first = {p.text_id for p in pack.passages if p.kind != "summary"}
    subject_words = {w for name in own + groups for w in re.findall(r"[a-z0-9']+", name.lower())}
    ranked_by = terms(plan.question, plan.relations, subject_words)
    who = bool(re.match(r"\s*(?:who|whom|whose|which (?:general|commander|officer|leader|person|people))\b",
                        plan.question, re.I))

    # a subject is named in a paragraph if the graph links them or its name is in the text ("Chechen": 7 links)
    named_in = {g: re.compile(r"\b(?:" + "|".join(re.escape(n) for n in gi.groups.get(g, [])[:8] if len(n) >= 4)
                              + r")\b", re.I) for g in groups if not _is_country(gi, g) and gi.groups.get(g)}

    scored, matching = [], {t: 0 for t in articles}
    for tid in list(dict.fromkeys(list(first) + list(in_article) + list(mentioned)))[:MAX_POOL]:
        node = gi.text(tid)
        hits = sum(1 for t in ranked_by if t.search(node["text"]))
        if hits and tid in in_article:
            matching[in_article[tid]] += 1
        if not hits and tid not in in_article and tid not in first:
            continue   # elsewhere in the corpus: only with the question's words
        # "Chechen" and "Mariupol" in one paragraph: it may be the one that answers
        together = sum(1 for g, name in named_in.items() if g in mentioned.get(tid, []) or name.search(node["text"]))
        score = 3 * hits + 2 * (tid in first) + 2 * (tid in in_article) + (tid in mentioned) + 3 * max(0, together - 1)
        if who and hits and _has_person(gi, tid):   # "who ..." is answered by a paragraph that names a person
            score += 1
        scored.append((-score, articles.index(in_article[tid]) if tid in in_article else len(articles),
                       node.get("index", 0), tid))
    scored.sort()
    ranked = [tid for *_, tid in scored]

    # the main event article: the event the question names ("2023 Ukrainian counteroffensive"), else the event
    # named after a subject with most paragraphs that match the question ("Snake Island campaign"; "Battle of
    # Avdiivka (2023-2024)", not "(2017)"; "Siege of Mariupol", not "9 March 2022 Mariupol Hospital 3 attack")
    events = [t for t in own if _EVENT_TITLE.search(normalize(t))] or \
        [t for t in articles if _EVENT_TITLE.search(normalize(t))]
    lead = min(events, default=None, key=lambda t: (-matching[t], articles.index(t)))
    chosen, used = [], 0

    def take(tids, cap):
        nonlocal used
        spent = 0
        for tid in tids:
            words = len(gi.text(tid)["text"].split())
            if tid in taken or spent + words > cap or used + words > budget_words:
                continue
            chosen.append(tid)
            taken.add(tid)
            used += words
            spent += words

    taken: set[int] = set()
    take([t for t in ranked if t in first], budget_words / 2)   # never less than the first answer read
    take([t for t in ranked if lead and in_article.get(t) == lead], budget_words * LEAD_SHARE)   # its best part
    take(ranked, budget_words)                                   # then the best paragraphs from anywhere
    # article order: the subjects' articles first, then the others as their best paragraph ranked
    order = {t: i for i, t in enumerate(articles)}
    for tid in chosen:
        order.setdefault(gi.text(tid)["source"], len(order))
    chosen.sort(key=lambda tid: (order[gi.text(tid)["source"]], gi.text(tid).get("index", 0)))

    passages = [p for p in pack.passages if p.kind == "summary"]
    for i, tid in enumerate(chosen, 1):
        node = gi.text(tid)
        text = node["text"]
        when, scope = D.passage_dates(node, 0, len(text))
        about = ([in_article[tid]] if tid in in_article else []) + mentioned.get(tid, [])
        passages.append(Passage(id=f"S{i}", kind="paragraph", text=text, text_id=tid, offset=0,
                                spans=sorted(spans.get(tid, [])), article=node["source"], section=node.get("title"),
                                about=list(dict.fromkeys(about)) or [node["source"]], date=D.describe(when),
                                date_scope=scope, words=len(text.split())))
    notes = [n for n in pack.notes if "budget" not in n] + [
        f"dig deeper: {len(chosen)} whole paragraphs ({used} words of {budget_words}) from "
        f"{len({gi.text(t)['source'] for t in chosen})} articles, the best of {len(scored)} that match"]
    return pack.model_copy(update={
        "shape": "deeper", "shape_reason": "dig deeper: more of the corpus about the question's subjects",
        "passages": passages, "notes": notes,
        "amounts": pack.amounts.model_copy(update={"words_included": used, "budget_words": budget_words})})


# --- When to dig deeper -----------------------------------------------------------------------

_NOT_ANSWERED = re.compile(
    r"\b(?:do(?:es)?|did|can|could)(?:n[o']?t| not)\s+(?:\w+\s+){0,3}?(?:say|state|mention|name|specify|identify|"
    r"include|contain|give|cover|provide|answer|determine|tell|show|describe|indicate)"
    r"|\bno (?:information|mention|details?|passage|data)\b"
    r"|\bnot (?:stated|mentioned|named|specified|given|identified|described|covered|clear)\b"
    r"|\bunclear\b|\bI don'?t know\b", re.I)


def says_not_answered(text: str) -> bool:
    """The answer says its material doesn't (fully) answer the question: "The passages do not name the commander"."""
    return bool(_NOT_ANSWERED.search(text or ""))


# "What happened in Kharkiv?", "Tell me about Bakhmut", "What's going on in Kherson?": an overview never covers
# everything, so its first answer nearly always notes a gap, and digging there took 18-20 s and a Sonnet call for an
# answer that was already full (owner, 2026-12-08). A question for one fact still digs ("Who commanded ...?",
# "Which units ...?", "What sank the Moskva?", "Tell me who ..."). Typing "dig deeper" works on any question.
_OVERVIEW = re.compile(
    r"^\s*(?:(?:please|ok(?:ay)?|so|and|now)[\s,]+)?(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?)?(?:"
    r"what(?:'s|\s+is|\s+was|\s+has|\s+had)?\s+(?:been\s+)?(?:happen(?:ed|ing)|going\s+on|went\s+on)\b"
    r"|tell\s+(?:me|us)\s+(?:more\s+|everything\s+|all\s+|a\s+(?:bit|little)\s+)?about\b"
    r"|what\s+(?:do|can)\s+you\s+(?:know|tell\s+(?:me|us))\s+about\b"
    r"|(?:describe|summari[sz]e)\b"
    r"|(?:give\s+(?:me|us)\s+)?(?:an?\s+)?(?:overview|summary|history|background)\s+of\b"
    r")", re.I)


def is_overview(question: str) -> bool:
    """A question for an overview of a place, person or event, not for one fact (no automatic digging)."""
    return bool(_OVERVIEW.match(question or ""))


def should_dig(plan: QueryPlan, res: Resolution, pack: EvidencePack, answer: Answer,
               gi: GraphIndex) -> Optional[list[str]]:
    """The subjects to dig into, or None. A deeper search runs only when it may help: the question is about the war,
    asks for a fact (not an overview, not "where"), the answer is incomplete (the writer says so, AND the answer says
    the passages don't say) or empty, and the corpus has at least MIN_MORE_PARAGRAPHS more paragraphs about the
    question's subjects. Claude Haiku 5.5 marks half its answers "partly", so that alone would dig under one answer
    in four; both together, under one in twelve (P2-82)."""
    if plan.type == "out_of_scope" or not plan.in_scope or answer.status not in ("answered", "no_data"):
        return None
    if pack.shape == "list" or pack.needs_area or plan.type in PLACE_SEEKING:
        return None   # a list or a "where" question: the map is the answer
    if is_overview(plan.question):
        return None   # an overview: the first answer stands (typing "dig deeper" still digs)
    if answer.status == "answered" and not (answer.answered != "yes" and says_not_answered(answer.text)):
        return None
    articles, groups = subjects(res)
    more = {tid for t in articles for tid in gi.articles.get(t, [])}
    for gid in groups:
        for name in gi.groups.get(gid, []):
            more.update(gi.text_ids.get(name, []))
    more -= {p.text_id for p in pack.passages}
    if len(more) < MIN_MORE_PARAGRAPHS:
        return None
    return about_line(gi, res)


def mark(result: Result, about: list[str]) -> Result:
    """A deeper answer starts with a notice that says so."""
    line = notice(about)
    result.answer = f"{line}\n\n{result.answer}"
    result.answer_plain = f"{line}\n\n{result.answer_plain}"
    result.meta.search = "deeper"
    result.dig_deeper = None
    return result


def pending(result: Result, question: str, about: list[str]) -> Result:
    """deep_dive="later": the first answer ends saying a deeper one is coming, and dig_deeper tells the UI to ask."""
    result.dig_deeper = DigDeeper(question=question, about=about,
                                  note=digging(about).replace("I'm digging", "Digging"))
    line = digging(about)
    result.answer = f"{result.answer}\n\n{line}"
    result.answer_plain = f"{result.answer_plain}\n\n{line}"
    return result


def deeper(plan: QueryPlan, res: Resolution, ret: Retrieval, pack: EvidencePack, first: Answer, about: list[str],
           gi: GraphIndex, deep_llm, start: float, budget_words: int = DEEP_BUDGET_WORDS) -> Optional[dict]:
    """deep_dive="auto": right after a first answer that fell short, steps ④ and ⑤ again with more of the corpus and
    deep_llm, on the same plan. Returns the new "evidence", "write" and "result", or None when there is no more to
    read or the deeper call fails (then the first answer stands). The cost includes both answers' calls."""
    evidence = gather(plan, res, pack, gi, budget_words)
    if not any(p.kind == "paragraph" for p in evidence.passages):
        return None
    answer = write(plan, evidence, deep_llm, prompt=DEEP_PROMPT, step="dig deeper",
                   method="json_schema")   # Claude Sonnet 5.5 refuses a forced tool call
    if answer.status != "answered":
        return None
    answer.llm_calls = list(first.llm_calls) + list(answer.llm_calls)
    answer.notes.insert(0, f"dug deeper automatically; the first answer was: {first.text[:300]}")
    result = build_result(plan, res, ret, evidence, answer, gi, seconds=time.time() - start)
    return {"evidence": evidence, "write": answer, "result": mark(result, about)}


# --- Run it ------------------------------------------------------------------------------------

def run(ask: Ask, gi: GraphIndex, llm, deep_llm, area: Optional[Area] = None, map_radius_m: Optional[float] = None,
        last: int = 5, start: Optional[float] = None, budget_words: int = DEEP_BUDGET_WORDS) -> dict:
    """Typed "dig deeper" (or deep_dive="later"): answer ask.question again, from more of the corpus. Steps ① ② ③ run
    as for any question (with the app's model); ④ is gather(), ⑤ is written by deep_llm. Returns each step's output
    by name, like pipeline.run()."""
    start = start or time.time()
    if ask.stop:
        plan = QueryPlan(question=ask.question or "dig deeper", type="follow_up", source="fast_path",
                         notes=["dig deeper: nothing to dig into"])
        return _stopped(plan, ask.stop, ask.status, gi, last, start)
    if area is None and ask.area:   # the UI clears the marked area after each question
        area, map_radius_m = Area(kind=ask.area["kind"], coordinates=ask.area["coordinates"]), ask.area.get("radius_m")
    plan = understand(ask.question, area=area, history=ask.history, llm=llm, map_radius_m=map_radius_m)
    plan.notes.insert(0, f"dig deeper into: {ask.question}")
    if plan.type == "out_of_scope" or not plan.in_scope:
        return _stopped(plan, OUTSIDE, "out_of_scope", gi, last, start)
    out: dict = {"plan": plan}
    if last >= 1:
        out["resolve"] = resolve(plan, gi, llm=llm)
    if last >= 2:
        out["retrieve"] = retrieve(plan, out["resolve"], gi)
    if last >= 3:
        out["evidence"] = gather(plan, out["resolve"], build_evidence(plan, out["retrieve"], gi), gi, budget_words)
    if last >= 4:
        if not any(p.kind == "paragraph" for p in out["evidence"].passages):
            out["write"] = Answer(text=NOTHING_MORE, status="no_data", grounded=False, shape="deeper")
        else:
            out["write"] = write(plan, out["evidence"], deep_llm, prompt=DEEP_PROMPT, step="dig deeper",
                                 method="json_schema")   # Claude Sonnet 5.5 refuses a forced tool call
    if last >= 5:
        out["result"] = build_result(plan, out["resolve"], out["retrieve"], out["evidence"], out["write"], gi,
                                     seconds=time.time() - start)
        if out["write"].status == "answered":
            mark(out["result"], about_line(gi, out["resolve"]))
        else:
            out["result"].meta.search = "deeper"
    return out


def _stopped(plan: QueryPlan, text: str, status: str, gi: GraphIndex, last: int, start: float) -> dict:
    """No deeper search: a short answer from code, no LLM call."""
    out: dict = {"plan": plan, "resolve": Resolution(), "retrieve": Retrieval(route="dig deeper: none"),
                 "evidence": EvidencePack(level="none", shape="fact"),
                 "write": Answer(text=text, status=status, grounded=False, shape="fact")}
    if last >= 5:
        out["result"] = build_result(plan, out["resolve"], out["retrieve"], out["evidence"], out["write"], gi,
                                     seconds=time.time() - start)
    return out
