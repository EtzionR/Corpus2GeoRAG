"""② Resolve: match the names in a plan to graph nodes (and events to articles).

Matching order for each name (P2-12): exact → normalized spelling → all distinctive words present →
fuzzy. A fuzzy match must have a similar word for every distinctive word of the query, so generic
words alone ("Armed", "Forces") never make a match. Events are matched against article titles,
because in this graph a battle or attack is an article, not a node.

When several different groups match, the strongest wins if it clearly dominates; otherwise a tiny
LLM call picks the one the question means (P2-11, P2-34), and if it can't tell, the strongest wins.
The other candidates always come back as `alternatives` ("did you mean").

Before that, the question's own words are compared with the article titles (named_articles(), P2-83):
the LLM doesn't know the titles, so "the Crimean Bridge attacks" came back as the place "Crimean Bridge"
and the article "2026 Crimean Bridge attacks" was never read.
"""
import logging
import re
import time
from difflib import get_close_matches
from typing import Literal, Optional

import openai
from pydantic import BaseModel, Field

from graph_index import GraphIndex, Group, distinctive, normalize, similar, words
from llm_calls import LLMCall, structured_call
from planner import EntityMention, QueryPlan

logger = logging.getLogger(__name__)

DOMINANCE = 3.0          # the strongest group wins outright if it has 3x the texts of the next one
FUZZY_CUTOFF = 0.8
WORD_SIMILARITY = 0.8
MAX_ALTERNATIVES = 3
MAX_WORD_MATCHES = 25    # more different groups than this sharing the query's words = too vague

How = Literal["exact", "normalized", "words", "fuzzy", "article", "article_fuzzy"]
PickedBy = Literal["only match", "dominant", "llm", "strongest"]


class ArticleRef(BaseModel):
    title: str
    paragraphs: int
    lead_sentence: Optional[str] = None


class ResolvedName(BaseModel):
    text: str                                  # as the user wrote it
    name: str                                  # as the plan spelled it
    kind: str                                  # PER / ORG / LOC / EVENT / UNKNOWN (from the plan)
    status: Literal["resolved", "not_found"]
    how: Optional[How] = None
    picked_by: Optional[PickedBy] = None
    group: Optional[Group] = None
    article: Optional[ArticleRef] = None
    alternatives: list[Group] = Field(default_factory=list)


class ResolvedConcept(BaseModel):
    text: str
    candidates: list[ResolvedName] = Field(default_factory=list)


class Resolution(BaseModel):
    entities: list[ResolvedName] = Field(default_factory=list)
    concepts: list[ResolvedConcept] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    llm_calls: list[LLMCall] = Field(default_factory=list)
    seconds: float = 0.0


class CandidatePick(BaseModel):
    choice: str = Field(description="The id of the candidate the question means, or 'unsure'.")


PICK_PROMPT = """A question names something that matches several different entries in a knowledge
graph built from Wikipedia articles about the Russia-Ukraine war. Pick the entry the question means,
using only the question's own wording. Answer with the entry's id, or 'unsure' if the question
doesn't make it clear."""


# --- Resolving a plan ------------------------------------------------------------------------

def resolve(plan: QueryPlan, gi: GraphIndex, llm=None) -> Resolution:
    start = time.time()
    res = Resolution()
    use_named_articles(plan, gi, res)
    for e in plan.entities:
        res.entities.append(resolve_name(e.text, e.name, e.kind, gi, plan.question, llm, res))
    for c in plan.concepts:
        rc = ResolvedConcept(text=c.text)
        for cand in c.candidates:
            # Concept candidates are guesses, so only firm matches count (no fuzzy, no LLM pick).
            r = resolve_name(cand.name, cand.name, cand.kind, gi, plan.question, None, res, allow_fuzzy=False)
            rc.candidates.append(r)
        res.concepts.append(rc)
    if plan.follow_up and plan.follow_up.target_id:
        gid = gi.group_of.get(plan.follow_up.target_id)
        if gid and gid not in {e.group.id for e in res.entities if e.group}:   # not already named
            res.entities.append(ResolvedName(text=plan.follow_up.target_label or gid, name=gid, kind="UNKNOWN",
                                             status="resolved", how="exact", picked_by="only match",
                                             group=gi.group(gid)))
    res.seconds = round(time.time() - start, 2)
    return res


# --- An article the question names (P2-83) ----------------------------------------------------
# In this graph an event is an article, not a node (NER marks people, organizations, places and dates). The
# LLM doesn't know the titles, so the question's words are compared with them, as names are with the nodes.

TITLE_STOP = {"the", "of", "in", "a", "an", "and", "on", "to", "at", "for", "by", "from", "with", "during", "s"}
# adjectives in half the titles; "Russia" / "Ukraine" stay ("Attacks in Russia ..." is not about Kharkiv)
TITLE_GENERIC = {"war", "russo", "ukrainian", "russian", "present"}
NAMED_ARTICLE_TYPES = {"about", "relation", "event_places", "event_list", "entity_places", "place_lookup"}
MAX_NAMED_ARTICLES = 3
_YEAR = re.compile(r"^(?:19|20)\d\d$")
_SPAN = re.compile(r"\b((?:19|20)\d\d)\s*[–-]\s*((?:19|20)\d\d|present)\b", re.I)


def title_words(text: str) -> set[str]:
    """Lowercase words, singular ("attacks" -> "attack"), so "the Crimean Bridge attacks" meets "2026 Crimean Bridge attacks"."""
    return {w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w
            for w in re.findall(r"[a-z0-9]+", text.lower())}


def _title_index(gi: GraphIndex) -> list[tuple]:
    """Per event article: (title, its main words, its years as a span, paragraphs). Built once per graph.
    Articles that are a node's own ("Crimean Bridge", "Snake Island (Ukraine)") are left out: the node is found by name."""
    index = gi.__dict__.get("_title_index")
    if index is None:
        index = []
        for title, paragraphs in gi.articles.items():
            if title in gi.group_of or re.sub(r"\s*\(.*\)$", "", title) in gi.group_of:
                continue
            ws = title_words(title) - TITLE_STOP - TITLE_GENERIC
            main = {w for w in ws if not _YEAR.match(w)}
            years = sorted(int(w) for w in ws if _YEAR.match(w))
            span = None
            if m := _SPAN.search(title):    # "(2022–present)" covers 2026
                span = (int(m[1]), 9999 if m[2].lower() == "present" else int(m[2]))
            elif years:
                span = (years[0], years[-1])
            if main:
                index.append((title, main, span, len(paragraphs)))
        gi.__dict__["_title_index"] = index
    return index


def named_articles(question: str, gi: GraphIndex, names: tuple[str, ...] = ()) -> list[str]:
    """The event articles whose title the question names: every main word of the title is in the question,
    and its year too if the question gives one ("the 2026 counteroffensives" -> "2026 Ukrainian
    counteroffensives"). At least two words must meet, so one word ("counteroffensive") picks nothing, and a
    year with a place or a person ("2026 Iran war" for "What did Iran do in 2026?") is not enough either: that
    question is about the place.
    The best match wins; same-score titles all come back ("Peace negotiations ..." has two articles).
    `names` are the plan's names, as the LLM spelled them: "crimian bridge" and "Kerch bridge" are both
    "Crimean Bridge" there, so a typo or another name still finds the title (2026-12-09)."""
    qw = title_words(question).union(*(title_words(n) for n in names))
    qyears = {int(w) for w in qw if _YEAR.match(w)}
    scored = []
    for title, main, span, paragraphs in _title_index(gi):
        if not main <= qw:
            continue
        in_span = bool(span and qyears and any(span[0] <= y <= span[1] for y in qyears))
        if span and qyears and not in_span:
            continue                        # the question asks about another year
        if len(main) == 1 and _place_or_person(gi, next(iter(main))):
            continue
        score = len(main) + in_span
        if score >= 2:
            scored.append((score, paragraphs, title))
    if not scored:
        return []
    best = max(s for s, _, _ in scored)
    return [t for s, _, t in sorted(scored, reverse=True) if s == best][:MAX_NAMED_ARTICLES]


def _place_or_person(gi: GraphIndex, word: str) -> bool:
    """Is the word the name of a place on the map or of a person? Not of an organization: the graph has junk
    one-paragraph ORG nodes named "counteroffensive" and "mobilization"."""
    for name in gi.by_norm.get(word, []):
        g = gi.group(gi.group_of[name])
        if g.type == "PER" or (g.type == "LOC" and g.place):
            return True
    return False


def use_named_articles(plan: QueryPlan, gi: GraphIndex, res: Resolution) -> None:
    """Put the articles the question names into the plan, as if the LLM had named them exactly. The plan's
    names that are only part of the title ("Crimean Bridge" in "2026 Crimean Bridge attacks") are replaced, so
    the answer reads the article rather than everything about the bridge; a "who" question keeps them, for their
    relation records ("units in Bucha"), and reads the article too. A list of events naming one becomes its places."""
    if plan.type not in NAMED_ARTICLE_TYPES:
        return
    named = {normalize(x) for e in plan.entities for x in (e.name, e.text)}
    names = tuple(e.name for e in plan.entities)
    titles = [t for t in named_articles(plan.question, gi, names) if normalize(t) not in named]
    if not titles:
        return
    covered = set().union(*(title_words(t) for t in titles))

    def part_of_title(text: str) -> bool:
        ws = title_words(text) - TITLE_STOP
        return bool(ws) and ws <= covered

    if plan.type != "relation":
        replaced = [e.text for e in plan.entities if part_of_title(e.text) or part_of_title(e.name)]
        plan.entities = [e for e in plan.entities if not (part_of_title(e.text) or part_of_title(e.name))]
        replaced += [c.text for c in plan.concepts if part_of_title(c.text)]
        plan.concepts = [c for c in plan.concepts if not part_of_title(c.text)]
    else:
        replaced = []
    plan.entities = [EntityMention(text=t, name=t, kind="EVENT") for t in titles] + plan.entities
    if plan.type == "event_list":           # "Which settlements did Ukraine recapture in the 2026 counteroffensives?"
        plan.type = "event_places"
    res.notes.append(f"the question names the article{'s' if len(titles) > 1 else ''} "
                     f"{', '.join(repr(t) for t in titles)}" + (f" (instead of {', '.join(map(repr, replaced))})"
                                                                if replaced else ""))


def resolve_name(text: str, name: str, kind: str, gi: GraphIndex, question: str, llm, res: Resolution,
                 allow_fuzzy: bool = True) -> ResolvedName:
    out = ResolvedName(text=text, name=name, kind=kind, status="not_found")
    queries = list(dict.fromkeys([name, text]))   # the plan's spelling first, then the user's own

    if kind == "EVENT":
        if _match_article(out, queries, gi, allow_fuzzy):
            return out
    for q in queries:
        how, groups = _match_nodes(q, gi, kind, allow_fuzzy)
        if groups:
            _pick(out, how, groups, gi, question, llm, res)
            return out
    if kind != "EVENT" and _match_article(out, queries, gi, allow_fuzzy):
        return out
    res.notes.append(f"{text!r}: no graph node or article matches")
    return out


def _match_nodes(q: str, gi: GraphIndex, kind: str, allow_fuzzy: bool):
    """Returns (how, [group ids]) for the first matching method, filtered by the expected kind."""
    norm = normalize(q)
    tries = [("exact", lambda: [q] if q in gi.group_of else []),
             ("normalized", lambda: gi.by_norm.get(norm, [])),
             ("words", lambda: _by_words(norm, gi))]
    if allow_fuzzy:
        tries.append(("fuzzy", lambda: _by_fuzzy(norm, gi)))
    for how, find in tries:
        names = find()
        if not names:
            continue
        gids = list(dict.fromkeys(gi.group_of[n] for n in names))
        if how == "words" and len(gids) > MAX_WORD_MATCHES:
            continue   # "russian" alone is in thousands of names: too vague to be a match
        if kind in ("PER", "ORG", "LOC"):
            typed = [g for g in gids if gi.G.nodes[g]["type"] == kind]
            gids = typed or gids
        return how, gids
    return None, []


CONNECTORS = {"of", "the", "and", "a", "an", "de", "la", "al", "in", "on", "for"}


def _by_words(norm: str, gi: GraphIndex) -> list[str]:
    """Names containing every word of the query except connectors ("Zelensky" in "Volodymyr Zelensky").
    All words, not just distinctive ones: "Russian Air Force" must not match "Russian Armed Forces"."""
    ws = [w for w in words(norm) if w not in CONNECTORS]
    if not ws or not distinctive(ws):
        return []
    found = set(gi.by_word.get(ws[0], set()))
    for w in ws[1:]:
        found &= gi.by_word.get(w, set())
    return sorted(found)


def _by_fuzzy(norm: str, gi: GraphIndex) -> list[str]:
    """Close spellings ("Kharkov" -> "Kharkiv"), but every word of the query (except connectors) must
    have a similar word in the candidate - so "Russian Air Force" never becomes "Russian Armed Forces"
    and "Russian Armed Forces" never becomes "Ukrainian Air Force"."""
    qws = [w for w in words(norm) if w not in CONNECTORS]
    if not distinctive(qws):
        return []
    out = []
    for cand in get_close_matches(norm, list(gi.by_norm), n=8, cutoff=FUZZY_CUTOFF):
        cws = words(cand)
        if all(any(similar(q, c) >= WORD_SIMILARITY for c in cws) for q in qws):
            out.extend(gi.by_norm[cand])
    return out


def _match_article(out: ResolvedName, queries: list[str], gi: GraphIndex, allow_fuzzy: bool) -> bool:
    for q in queries:
        title = q if q in gi.articles else gi.article_by_norm.get(normalize(q))
        how = "article"
        if not title and allow_fuzzy:
            close = get_close_matches(normalize(q), list(gi.article_by_norm), n=1, cutoff=0.85)
            title, how = (gi.article_by_norm[close[0]], "article_fuzzy") if close else (None, how)
        if title:
            out.status, out.how, out.picked_by = "resolved", how, "only match"
            out.article = ArticleRef(title=title, paragraphs=len(gi.articles[title]),
                                     lead_sentence=gi.lead_sentence(title))
            return True
    return False


# --- Choosing between several groups (P2-11) -------------------------------------------------

def _pick(out: ResolvedName, how: str, gids: list[str], gi: GraphIndex, question: str, llm, res: Resolution) -> None:
    groups = sorted((gi.group(g) for g in gids), key=lambda g: -g.texts)
    out.status, out.how = "resolved", how
    if len(groups) == 1:
        out.group, out.picked_by = groups[0], "only match"
        return
    chosen, picked_by = groups[0], "strongest"
    if groups[0].texts >= DOMINANCE * max(groups[1].texts, 1):
        picked_by = "dominant"
    elif llm is not None:
        choice = _ask_llm(question, groups[:MAX_ALTERNATIVES + 1], gi, llm, res)
        if choice is not None:
            chosen, picked_by = choice, "llm"
    out.group, out.picked_by = chosen, picked_by
    out.alternatives = [g for g in groups if g.id != chosen.id][:MAX_ALTERNATIVES]


def describe(group: Group, gi: GraphIndex) -> str:
    """One line about a candidate, for the LLM to choose from (P2-34, provisional)."""
    if group.place:
        return f"{group.type}, {group.place.place_type or 'place'}: {group.place.address or ''}"[:250]
    if group.own_article:
        return f"{group.type}; article '{group.own_article}': {gi.lead_sentence(group.own_article) or ''}"[:300]
    return f"{group.type}; mentioned in {group.texts} paragraphs; also written: {', '.join(group.names[1:4]) or '-'}"


def _ask_llm(question: str, groups: list[Group], gi: GraphIndex, llm, res: Resolution) -> Optional[Group]:
    lines = "\n".join(f"- id: {g.id} | {describe(g, gi)}" for g in groups)
    try:
        pick, call = structured_call(llm, CandidatePick, [
            ("system", PICK_PROMPT), ("human", f"Question: {question}\n\nEntries:\n{lines}")], step="resolve")
    except openai.APIError as e:
        res.notes.append(f"candidate pick skipped ({type(e).__name__}); using the strongest")
        return None
    res.llm_calls.append(call)
    if pick is None or pick.choice == "unsure":
        return None
    return next((g for g in groups if g.id == pick.choice), None)
