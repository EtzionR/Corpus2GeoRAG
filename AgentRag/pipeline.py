"""The whole flow for one question, in order: ① understand → ② resolve → ③ retrieve → ④ evidence →
⑤ write → ⑥ result. Used by georag_agent.query() (the app) and eval/run.py (the test harness), so
both run exactly the same steps.

Digging deeper (deep.py, P2-82): when the answer says its material doesn't answer the question and the
corpus has more about the question's subjects, steps ④ and ⑤ run again with more of the corpus and a
stronger model. deep_dive says when: "auto" (default, and what the app uses) in the same call, the answer
starting with a notice; "later" returns the first answer with Result.dig_deeper, for a future UI that
then asks for the deeper one (ideas list); "off" never. Typing "dig deeper" runs it on the previous question.
"""
import time
from typing import Optional

import deep
import followup
import topic_check
from evidence import DEFAULT_BUDGET_WORDS, build_evidence
from graph_index import GraphIndex
from planner import Area, understand
from resolver import resolve
from result import build_result
from retrieve import retrieve
from writer import write

STEPS = ["understand", "resolve", "retrieve", "evidence", "write", "result"]


def run(question: str, gi: GraphIndex, llm, area: Optional[Area] = None, history: Optional[list] = None,
        map_radius_m: Optional[float] = None, until: str = "result",
        budget_words: int = DEFAULT_BUDGET_WORDS, deep_llm=None, deep_dive: str = "auto") -> dict:
    """Run the steps up to `until` and return each step's output by name. deep_llm writes a deeper answer
    (the app passes agent.get_llm(deep=True)); without it, llm does. When the deeper answer replaces the
    first one, out["first"] holds the first one's "evidence", "write" and "result"."""
    if deep_dive not in deep.DEEP_DIVE_MODES:
        raise ValueError(f"deep_dive must be one of {deep.DEEP_DIVE_MODES}, not {deep_dive!r}")
    start = time.time()
    last = STEPS.index(until)
    ask = deep.requested(question, history or [])
    if ask is not None:
        return deep.run(ask, gi, llm, deep_llm or llm, area=area, map_radius_m=map_radius_m, last=last, start=start)
    full = followup.complete(question, area, history, llm, map_radius_m)   # "point 3" -> "Drone attacks in Mariupol"
    out: dict = {"plan": understand(full.question, area=full.area, history=full.history, llm=llm,
                                    map_radius_m=full.map_radius_m)}
    if full.call:
        out["plan"].llm_calls.insert(0, full.call)
    if full.note:
        out["plan"].notes.insert(0, full.note)
    if last >= 1:
        out["resolve"] = resolve(out["plan"], gi, llm=llm)
    if last >= 2:
        out["retrieve"] = topic_check.check(out["plan"], retrieve(out["plan"], out["resolve"], gi), gi, llm)
    if last >= 3:
        out["evidence"] = build_evidence(out["plan"], out["retrieve"], gi, budget_words=budget_words)
    if last >= 4:
        out["write"] = write(out["plan"], out["evidence"], llm)
    if last >= 5:
        out["result"] = build_result(out["plan"], out["resolve"], out["retrieve"], out["evidence"], out["write"],
                                     gi, seconds=time.time() - start)
        out["result"].meta.understood_as = full.question if full.note else None
        about = None if deep_dive == "off" else \
            deep.should_dig(out["plan"], out["resolve"], out["evidence"], out["write"], gi)
        if about is not None and deep_dive == "later":
            deep.pending(out["result"], out["plan"].question, about)
        elif about is not None:
            deeper = deep.deeper(out["plan"], out["resolve"], out["retrieve"], out["evidence"], out["write"], about,
                                 gi, deep_llm or llm, start)
            if deeper:
                out["first"] = {k: out[k] for k in ("evidence", "write", "result")}
                out.update(deeper)
    return out
