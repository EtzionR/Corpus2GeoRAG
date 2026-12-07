"""Dig deeper: a second, slower try at a question the first answer couldn't fully answer (DECISIONS_LOG P2-82).

A normal answer reads a small evidence pack (600-800 words for a fact), chosen by the graph's links. Some answers
are in the corpus but spread over an article: who commanded the defence of Mariupol is in "Siege of Mariupol",
in a few of its many paragraphs. Digging deeper reads whole paragraphs from the articles about the question's
subjects, and paragraphs elsewhere that mention a subject together with the question's words, up to
DEEP_BUDGET_WORDS. It writes the answer with agent.DEEP_MODEL and writer.DEEP_PROMPT. Citations are checked as in
any answer, so the answer still says nothing the corpus doesn't.

It never runs by itself. When an answer about the war says its material doesn't answer the question, and the
corpus has more text about the question's subjects, offer() adds Result.dig_deeper and a line at the end of the
answer. The user types "dig deeper" (or a UI button sends it); requested() finds the previous question in the
chat history, and run() answers it again here. A question outside the corpus is never dug into.
"""
import re
import time
from dataclasses import dataclass, field
from typing import Optional

import dates as D
import graph_tools as T
from evidence import EvidencePack, Passage, build_evidence
from graph_index import GraphIndex
from planner import PLACE_SEEKING, Area, QueryPlan, _response_of, understand
from resolver import Resolution, resolve
from result import build_result
from retrieve import Retrieval, retrieve
from schema import DigDeeper, Result
from writer import DEEP_PROMPT, Answer, write

DEEP_BUDGET_WORDS = 4000      # whole paragraphs the deeper answer reads (a normal fact reads 600 words)
MIN_MORE_PARAGRAPHS = 3       # offer to dig deeper only if the corpus has at least this many more paragraphs
MAX_POOL = 30000              # paragraphs scored at most ("Russia" is mentioned in far more)
TAKES = "about 10 seconds"

WHAT = "Dig deeper into what? Ask a question first, then type “dig deeper” to search more of the corpus for it."
ALREADY = ("That answer already came from a deeper search, so there is nothing more to dig. A narrower question, "
           "about one person, place or event, may find more.")
OUTSIDE = ("That question is outside what the corpus covers (the Russia-Ukraine war), so there is nothing deeper "
           "to search.")
NOTHING_MORE = "A deeper search found no more text about this in the corpus than the answer above already used."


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
        return Ask(question=_query_of(history[i]), history=history[:i])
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

def gather(plan: QueryPlan, res: Resolution, pack: EvidencePack, gi: GraphIndex,
           budget_words: int = DEEP_BUDGET_WORDS) -> EvidencePack:
    """The evidence for a deeper answer: the first pack's places, people and summaries, and in place of its few
    passages, whole paragraphs (up to budget_words), best first: those the first answer read, those from the
    subjects' own articles, and those elsewhere that mention a subject with the question's words. They are given
    to the LLM in article order, so each article reads as it was written."""
    articles, groups = subjects(res)
    in_article: dict[int, str] = {tid: t for t in articles for tid in gi.articles.get(t, [])}
    mentioned: dict[int, list[str]] = {}
    spans: dict[int, list[list[int]]] = {}
    for gid in groups:
        for p in T.mentions(gi, gid)[:MAX_POOL]:
            mentioned.setdefault(p.text_id, []).append(gid)
            spans.setdefault(p.text_id, []).extend(p.spans)
    first = {p.text_id for p in pack.passages if p.kind != "summary"}
    subject_words = {w for name in articles + groups for w in re.findall(r"[a-z0-9']+", name.lower())}
    ranked_by = terms(plan.question, plan.relations, subject_words)
    who = bool(re.match(r"\s*(?:who|whom|whose|which (?:general|commander|officer|leader|person|people))\b",
                        plan.question, re.I))

    scored = []
    for tid in list(dict.fromkeys(list(first) + list(in_article) + list(mentioned)))[:MAX_POOL]:
        node = gi.text(tid)
        hits = sum(1 for t in ranked_by if t.search(node["text"]))
        if not hits and tid not in in_article and tid not in first:
            continue   # elsewhere in the corpus: only with the question's words
        score = 3 * hits + 2 * (tid in first) + 2 * (tid in in_article) + (tid in mentioned)
        if who and hits and _has_person(gi, tid):   # "who ..." is answered by a paragraph that names a person
            score += 1
        scored.append((-score, articles.index(in_article[tid]) if tid in in_article else len(articles),
                       node.get("index", 0), tid))
    scored.sort()

    chosen, used = [], 0
    for *_, tid in scored:
        words = len(gi.text(tid)["text"].split())
        if used + words > budget_words:
            continue
        chosen.append(tid)
        used += words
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


# --- Offer it ----------------------------------------------------------------------------------

_NOT_ANSWERED = re.compile(
    r"\b(?:do(?:es)?|did|can|could)(?:n[o']?t| not)\s+(?:\w+\s+){0,3}?(?:say|state|mention|name|specify|identify|"
    r"include|contain|give|cover|provide|answer|determine|tell|show|describe|indicate)"
    r"|\bno (?:information|mention|details?|passage|data)\b"
    r"|\bnot (?:stated|mentioned|named|specified|given|identified|described|covered|clear)\b"
    r"|\bunclear\b|\bI don'?t know\b", re.I)


def says_not_answered(text: str) -> bool:
    """The answer says its material doesn't (fully) answer the question: "The passages do not name the commander"."""
    return bool(_NOT_ANSWERED.search(text or ""))


def offer(plan: QueryPlan, res: Resolution, pack: EvidencePack, answer: Answer, gi: GraphIndex) -> Optional[DigDeeper]:
    """A deeper search, if it may help: the question is about the war and isn't a "where" question, the answer is
    incomplete (the writer says so, AND the answer says the passages don't say) or empty, and the corpus has at
    least MIN_MORE_PARAGRAPHS more paragraphs about the question's subjects. Claude Haiku 5.5 marks half its
    answers "partly", so that alone would offer it under one answer in four (P2-82)."""
    if plan.type == "out_of_scope" or not plan.in_scope or answer.status not in ("answered", "no_data"):
        return None
    if pack.shape == "list" or pack.needs_area or plan.type in PLACE_SEEKING:
        return None   # a list or a "where" question: the map is the answer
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
    about = (articles or groups)[:2]
    return DigDeeper(question=plan.question, about=about,
                     note=f"Reads more of the corpus about {' and '.join(about)} with a stronger model ({TAKES}).")


def attach(result: Result, dig: DigDeeper) -> None:
    """The offer goes in the result, and as a line at the end of the answer, so typing works in any UI."""
    line = (f"I can dig deeper: type “dig deeper” and I'll read more of the corpus about {' and '.join(dig.about)} "
            f"with a stronger model ({TAKES}).")
    result.dig_deeper = dig
    result.answer = f"{result.answer}\n\n{line}"
    result.answer_plain = f"{result.answer_plain}\n\n{line}"


# --- Run it ------------------------------------------------------------------------------------

def run(ask: Ask, gi: GraphIndex, llm, deep_llm, area: Optional[Area] = None, map_radius_m: Optional[float] = None,
        last: int = 5, start: Optional[float] = None, budget_words: int = DEEP_BUDGET_WORDS) -> dict:
    """Answer ask.question again, from more of the corpus. Steps ① ② ③ run as for any question (with the app's
    model); ④ is gather(), ⑤ is written by deep_llm. Returns each step's output by name, like pipeline.run()."""
    start = start or time.time()
    if ask.stop:
        plan = QueryPlan(question=ask.question or "dig deeper", type="follow_up", source="fast_path",
                         notes=["dig deeper: nothing to dig into"])
        return _stopped(plan, ask.stop, ask.status, gi, last, start)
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
