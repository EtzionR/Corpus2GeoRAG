"""Before step ①: a message that leans on the chat is written out as a complete question.

"Give me more data about point 3", after "Drone attacks in this bounding box", becomes "Drone attacks in Mariupol".
Steps ① to ⑥ then answer that question like any other, so the topic, the period and the marked area of the earlier
question reach the search. Before, only the place behind "point 3" did, and the answer was about Mariupol in general.

One short LLM call, only when there is a chat history. It reads the last questions and the last answer's numbered
places, never graph data (DECISIONS_LOG P2-84). If it fails, the question goes on as it is, to the follow-up route of step ①.
"""
import logging
import re
from dataclasses import dataclass, field
from typing import Optional

import openai
from langchain_core.exceptions import OutputParserException
from pydantic import BaseModel, Field, ValidationError

from llm_calls import LLMCall, structured_call
from planner import _NUMBER_WORDS, HISTORY_TURNS, MAP_WORDS, Area, _response_of, fast_path

logger = logging.getLogger(__name__)

MAX_LISTED = 30   # places of the last answer the LLM sees; a number beyond them is looked up and added
_MORE = re.compile(r"\s*(?:show\s+|give\s+)?(?:me\s+)?(?:some\s+)?(?:more|next)(?:\s+(?:page|results))?(?:\s+please)?[.!?]*\s*", re.I)
_ITEM = re.compile(rf"\b(?:number|no\.?|point|place|location|pin|item)\s*(?:number\s*|no\.?\s*|#\s*)?(\d+|{_NUMBER_WORDS})\b|#\s*(\d+)", re.I)
_WORDS = {w: i for i, w in enumerate(_NUMBER_WORDS.split("|"), 1)}


class FullQuestion(BaseModel):
    depends_on_chat: bool = Field(description="True if the new message can't be understood fully without the earlier turns.")
    question: str = Field(description="The new message as one complete question; unchanged if it doesn't depend on the chat.")
    about_marked_area: bool = Field(default=False, description="True if the complete question is about an area, box or point "
                                                               "marked on the map, rather than a place it names.")


PROMPT = """You read the newest message of a chat about the Russia-Ukraine war and write it as ONE complete question that can
be understood without the chat. You do not answer it, and you add no facts.
- A message that points back ("point 3", "number 8", "the second one", "there", "them", "what about Bakhmut?", "and in 2024?",
  "give me more") keeps everything of the earlier question that it does not change: the topic (for example drone attacks), the
  person or organization, the place or the marked area, and the period. It replaces only what the new message says.
- "Point N", "number N", "location N" mean the place with that number in the LAST answer's list: write the place's name.
- Asking for more about a place from the list asks about the earlier topic at that place.
- An area, box or point marked on the map stays in the words "in this bounding box" or "around this point".
- A message that is already a complete question of its own ("Where is Lviv?", "Tell me about Sergei Shoigu",
  "What happened in Odesa?") is returned unchanged, even after an earlier question.
Examples:
- earlier "Missile strikes in this area", list "1. Kherson, 2. Beryslav"; "more about number 2" -> "Missile strikes in Beryslav"
- earlier "Show me the places connected to Sergei Shoigu", list "1. Moscow, 2. Tuva"; "tell me about point 2"
  -> "Tell me about Sergei Shoigu in Tuva"
- earlier "What happened in Kherson in March 2022?"; "and in Odesa?" -> "What happened in Odesa in March 2022?"
"""


@dataclass
class Complete:
    question: str
    area: Optional[Area]
    history: list = field(default_factory=list)   # what step ① still needs to see: empty once the question is complete
    map_radius_m: Optional[float] = None
    note: Optional[str] = None
    call: Optional[LLMCall] = None


def asked(turn) -> str:
    """The question a previous turn answered: the complete one, if the user's words were completed."""
    query = turn.get("query") if isinstance(turn, dict) else getattr(turn, "query", "")
    return (_response_of(turn).get("meta") or {}).get("understood_as") or query or ""


def last_area(history: list) -> tuple[Optional[Area], Optional[float]]:
    """The area the chat's questions were about, the latest first. The UI clears the box after each question."""
    for turn in reversed(history):
        a = (_response_of(turn).get("meta") or {}).get("area")
        if a:
            return Area(kind=a["kind"], coordinates=a["coordinates"]), a.get("radius_m")
    return None, None


def item_number(question: str) -> Optional[int]:
    m = _ITEM.search(question)
    value = (m[1] or m[2]).lower() if m else None
    return None if value is None else int(value) if value.isdigit() else _WORDS[value]


def complete(question: str, area: Optional[Area], history: Optional[list], llm,
             map_radius_m: Optional[float] = None) -> Complete:
    question, history = question.strip(), list(history or [])
    as_is = Complete(question, area, history, map_radius_m)
    if not history or llm is None or _MORE.fullmatch(question) or fast_path(question, area) is not None:
        return as_is
    places = {g.get("number", i): g.get("label") for i, g in
              enumerate(_response_of(history[-1]).get("geo_locations", []), 1)}
    number = item_number(question)
    if number is not None and number not in places:
        return as_is   # step ① says the previous answer has no such number
    listed = [n for n in list(places)[:MAX_LISTED]] + ([number] if number and number not in list(places)[:MAX_LISTED] else [])
    lines = [f"Q{i}: {asked(t)}" for i, t in enumerate(history[-HISTORY_TURNS:], 1)]
    marked = "none" if area is None else "a point" if area.kind == "point" else "a bounding box"
    message = ("Earlier questions, oldest first:\n" + "\n".join(lines)
               + f"\nPlaces listed by the last answer: {', '.join(f'{n}. {places[n]}' for n in listed) or 'none'}"
               + f"\nMarked on the map now: {marked}\n\nNewest message: {question}")
    try:
        draft, call = structured_call(llm, FullQuestion, [("system", PROMPT), ("human", message)], step="complete")
    except (openai.APIError, ValidationError, OutputParserException, ValueError) as e:
        logger.warning("complete: %s, the question goes on as it is", type(e).__name__)
        return as_is
    if not isinstance(draft, FullQuestion) or not draft.question.strip():
        return as_is
    if not draft.depends_on_chat:
        return Complete(question, area, [], map_radius_m, call=call)
    full = draft.question.strip()
    if area is None and (draft.about_marked_area or MAP_WORDS.search(full)):
        area, map_radius_m = last_area(history)
    return Complete(full, area, [], map_radius_m, call=call,
                    note=None if full.lower().rstrip("?. ") == question.lower().rstrip("?. ") else f"understood as: {full}")
