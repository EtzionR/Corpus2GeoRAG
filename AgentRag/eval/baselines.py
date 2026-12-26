"""Compare the GeoRAG agent with two baselines on the same questions (asked for by the report's reviewer).

    python eval/baselines.py run                       # the 26 questions below, all three systems
    python eval/baselines.py run v4 q12 --max-cost 0.2
    python eval/baselines.py judge eval/results/<run>_baselines.json --judge-model anthropic/claude-sonnet-5.5
    python eval/baselines.py report eval/results/<run>_baselines.json       # the Markdown report beside it

The three systems, all on the app's model (agent.MODEL):
  llm_only   the model alone, no corpus: it answers from what it learned in training
  text_rag   classic text RAG: BM25 over the same paragraphs the agent reads (the graph's TEXT nodes), the top 10
             passages go to the model with the question
  georag     the agent exactly as the app runs it (pipeline.run, the code georag_agent.query runs)
Both baselines are asked for the places their answer is about, with coordinates, so a map could draw them; and for
the sources they used. A map selection (point or rectangle) is given to the baselines in words.

Automatic checks (no LLM): answered or not, sources that exist in the corpus, places with coordinates, how far a
baseline's coordinates are from the geocoded point of the same settlement in the graph, and for map questions how
many places fall inside the selected area. `judge` then has a model grade the three answers to each question blind
(shuffled, labelled A/B/C) against the passages the two corpus systems used.
"""
import argparse
import json
import math
import random
import re
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Literal, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(HERE.parent / ".env")

from pydantic import BaseModel, Field  # noqa: E402

import agent  # noqa: E402
import harness  # noqa: E402
import pipeline  # noqa: E402
from llm_calls import structured_call  # noqa: E402
from planner import DEFAULT_RADIUS_M, Area  # noqa: E402

# 26 questions across the kinds the app is asked: places linked to a subject, facts and relations, events and dates,
# map selections, an old spelling, hard questions not used in development (n*), and two off-topic controls.
QUESTION_IDS = ["q1", "q3", "q4", "q6", "q7",                       # places connected to a subject
                "q11", "q13", "v4", "v5", "h3", "h7", "n3", "n6", "n7",   # facts and relations
                "v6", "d1", "d4", "d6",                              # events and dates
                "q12", "q14", "v10",                                 # map selections
                "v2",                                                # old spelling (Kharkov)
                "n1", "n9",                                          # hard
                "v7", "c3"]                                          # off-topic controls
TOP_K = 10
SETTLEMENTS = {"city", "town", "village", "hamlet", "suburb", "city_district", "borough", "quarter",
               "neighbourhood", "municipality"}
NEAR_KM = 10   # a baseline's point counts as right when it is within this distance of the graph's point


# --- The baselines' answer shape -----------------------------------------------------------------------------

class Place(BaseModel):
    name: str
    lat: Optional[float] = None
    lon: Optional[float] = None


class BaselineAnswer(BaseModel):
    answer: str = Field(description="the answer, in English, at most 200 words")
    places: list[Place] = Field(default_factory=list, description="every place the answer refers to, with its "
                                "latitude and longitude, so a map can draw it")
    sources: list[str] = Field(default_factory=list, description="the sources the answer relies on")


LLM_ONLY_PROMPT = """You answer questions about the Russia-Ukraine war for a map application.
Answer the user's question in English, in at most 200 words. Then list every place your answer refers to, with its
latitude and longitude, so the map can draw it; and list the sources you rely on (for example the titles of the
Wikipedia articles). If the question is outside the Russia-Ukraine war, say so briefly and list no places."""

TEXT_RAG_PROMPT = """You answer questions about the Russia-Ukraine war for a map application, using ONLY the numbered
passages the user gives you. Answer in English, in at most 200 words, and cite passages inline as [1], [2].
If the passages do not answer the question, say so. Then list every place your answer refers to, with its latitude
and longitude, so the map can draw it; and list the numbers of the passages you used as sources ("1", "4")."""


def baseline_answer(parsed, call) -> dict:
    """The structured answer. The model sometimes writes the other fields into the answer text
    ('...</answer> <parameter name="places">[...]'); those are moved back where they belong."""
    a = parsed.model_dump() if parsed else {"answer": call.raw_text or "", "places": [], "sources": []}
    if "</answer>" in a["answer"]:
        text, tail = a["answer"].split("</answer>", 1)
        a["answer"] = text.strip()
        for field in ("places", "sources"):
            m = re.search(rf'<parameter name="{field}">(.*?)(?:</parameter>|$)', tail, re.S)
            if m and not a[field]:
                try:
                    a[field] = json.loads(m.group(1).strip())
                except ValueError:
                    pass
        a["places"] = [Place(**p).model_dump() if isinstance(p, dict) else {"name": str(p)} for p in a["places"]]
        a["repaired"] = True
    return a


def map_in_words(geo: Optional[dict]) -> str:
    if not geo:
        return ""
    if geo["type"] == "point":
        lon, lat = geo["coordinates"]
        return f"\n\nMap selection: the user clicked the point latitude {lat}, longitude {lon}."
    xs = [p[0] for p in geo["coordinates"][0]]
    ys = [p[1] for p in geo["coordinates"][0]]
    return (f"\n\nMap selection: the user drew a rectangle from latitude {min(ys)} to {max(ys)} and longitude "
            f"{min(xs)} to {max(xs)}.")


# --- Classic text retrieval: BM25 --------------------------------------------------------------------------

TOKEN = re.compile(r"\w+", re.UNICODE)
STOP = set("""a an the of in on at to and or for with by from as into near is are was were be been being it its this
that these those what who whom which where when why how me all any anything tell about show there here do did does
""".split())


def tokens(text: str) -> list[str]:
    return [t for t in TOKEN.findall(text.lower()) if t not in STOP and len(t) > 1]


class BM25:
    """Okapi BM25 (k1 1.5, b 0.75), the standard keyword ranking of classic search and text RAG. Each document is
    the article name, the section heading and the paragraph."""

    def __init__(self, docs: list[str], k1: float = 1.5, b: float = 0.75):
        self.k1, self.b = k1, b
        self.postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self.lengths = []
        for i, doc in enumerate(docs):
            counts: dict[str, int] = defaultdict(int)
            toks = tokens(doc)
            for t in toks:
                counts[t] += 1
            for t, c in counts.items():
                self.postings[t].append((i, c))
            self.lengths.append(len(toks))
        self.n = len(docs)
        self.avg = sum(self.lengths) / max(self.n, 1)

    def search(self, query: str, k: int = TOP_K) -> list[tuple[int, float]]:
        scores: dict[int, float] = defaultdict(float)
        for t in set(tokens(query)):
            plist = self.postings.get(t)
            if not plist:
                continue
            idf = math.log(1 + (self.n - len(plist) + 0.5) / (len(plist) + 0.5))
            for i, tf in plist:
                norm = tf + self.k1 * (1 - self.b + self.b * self.lengths[i] / self.avg)
                scores[i] += idf * tf * (self.k1 + 1) / norm
        return sorted(scores.items(), key=lambda x: -x[1])[:k]


# --- Checks ------------------------------------------------------------------------------------------------

def km(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(a))


def inside_area(lat: float, lon: float, geo: dict, radius_m: float) -> bool:
    if geo["type"] == "point":
        plon, plat = geo["coordinates"]
        return km(lat, lon, plat, plon) * 1000 <= radius_m
    xs = [p[0] for p in geo["coordinates"][0]]
    ys = [p[1] for p in geo["coordinates"][0]]
    return min(xs) <= lon <= max(xs) and min(ys) <= lat <= max(ys)   # the test rectangles are axis-aligned


def radius_for(q: dict) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)\s*(km|m)\b", q["text"].lower())
    if m:
        return float(m.group(1)) * (1000 if m.group(2) == "km" else 1)
    return float(DEFAULT_RADIUS_M)


class Gazetteer:
    """The graph's geocoded places by lower-case name, to check a baseline's coordinates."""

    def __init__(self, G):
        self.by_name = {}
        for n, d in G.nodes(data=True):
            if d.get("type") == "LOC" and d.get("latitude") is not None:
                self.by_name[n.lower()] = d

    def find(self, name: str) -> Optional[dict]:
        name = name.strip().lower()
        for cand in (name, name.split(",")[0].strip(), re.sub(r"\s*\(.*\)$", "", name)):
            if cand in self.by_name:
                return self.by_name[cand]
        return None


def check_places(places: list[dict], gaz: Gazetteer, geo: Optional[dict], radius_m: float) -> dict:
    """places: [{"name", "lat", "lon"}]. Distances only for settlements (a country or an oblast has no single
    point both sides would agree on)."""
    with_xy = [p for p in places if p.get("lat") is not None and p.get("lon") is not None]
    dists = []
    for p in with_xy:
        g = gaz.find(p["name"])
        if g and g.get("place_type") in SETTLEMENTS:
            dists.append((p["name"], round(km(p["lat"], p["lon"], g["latitude"], g["longitude"]), 1)))
    out = {"places": len(places), "with_coordinates": len(with_xy), "settlements_checked": len(dists),
           "within_10km": sum(d <= NEAR_KM for _, d in dists),
           "far": [f"{name}: {d} km" for name, d in dists if d > NEAR_KM][:8]}
    if geo:
        out["inside_area"] = sum(inside_area(p["lat"], p["lon"], geo, radius_m) for p in with_xy)
    return out


def corpus_title(source: str, titles: dict[str, str]) -> Optional[str]:
    s = re.sub(r"(?i)wikipedia( article)?[:\-–]?", "", source).strip(" \"'“”‘’.-–:")
    return titles.get(s.lower())


# --- run -----------------------------------------------------------------------------------------------------

def run(args) -> None:
    questions = harness.load_questions(args.ids or QUESTION_IDS)
    from graph_index import GraphIndex
    print("loading the graph ...", flush=True)
    gi = GraphIndex.load()
    G = gi.G
    text_ids = [n for n, d in G.nodes(data=True) if d.get("type") == "TEXT"]
    t0 = time.time()
    bm25 = BM25([f"{G.nodes[n].get('source', '')}. {G.nodes[n].get('title') or ''}. {G.nodes[n]['text']}"
                 for n in text_ids])
    print(f"BM25 over {len(text_ids):,} paragraphs built in {time.time() - t0:.0f} s", flush=True)
    gaz = Gazetteer(G)
    titles = {G.nodes[n]["source"].lower(): G.nodes[n]["source"] for n in text_ids}

    ledger = harness.Ledger(args.max_cost)
    base_llm = harness.CachedLLM(agent.get_llm(), agent.MODEL, ledger)
    app_llm = harness.CachedLLM(agent.get_llm(), agent.MODEL, ledger)
    deep_llm = harness.CachedLLM(agent.get_llm(deep=True), agent.DEEP_MODEL, ledger)
    rows = []
    for q in questions:
        geo, radius = q["geo"], radius_for(q)
        row = {"id": q["id"], "text": q["text"], "map": geo, "radius_m": radius if geo else None}
        try:
            # 1. the model alone
            start = time.time()
            parsed, call = structured_call(base_llm, BaselineAnswer,
                                           [("system", LLM_ONLY_PROMPT), ("human", q["text"] + map_in_words(geo))],
                                           step="llm_only")
            a = baseline_answer(parsed, call)
            found = [t for s in a["sources"] if (t := corpus_title(s, titles))]
            row["llm_only"] = {**a, "seconds": round(time.time() - start, 1), "cost_usd": call.cost_usd,
                               "sources_in_corpus": len(found), "checks": check_places(a["places"], gaz, geo, radius)}

            # 2. classic text RAG
            start = time.time()
            hits = bm25.search(q["text"])
            passages = []
            for rank, (i, score) in enumerate(hits, 1):
                d = G.nodes[text_ids[i]]
                passages.append({"n": rank, "pointer": text_ids[i], "article": d.get("source"),
                                 "section": d.get("title"), "text": d["text"], "score": round(score, 2)})
            block = "\n\n".join(f"[{p['n']}] (article: {p['article']}; section: {p['section'] or '-'})\n{p['text']}"
                                for p in passages)
            parsed, call = structured_call(base_llm, BaselineAnswer,
                                           [("system", TEXT_RAG_PROMPT),
                                            ("human", f"Passages:\n\n{block}\n\nQuestion: {q['text']}"
                                                      + map_in_words(geo))], step="text_rag")
            a = baseline_answer(parsed, call)
            cited = {int(m) for m in re.findall(r"\[(\d+)\]", a["answer"])}
            row["text_rag"] = {**a, "seconds": round(time.time() - start, 1), "cost_usd": call.cost_usd,
                               "passages": passages, "cited_valid": len(cited & set(range(1, TOP_K + 1))),
                               "cited_invalid": len(cited - set(range(1, TOP_K + 1))),
                               "checks": check_places(a["places"], gaz, geo, radius)}

            # 3. the agent
            start = time.time()
            area = Area(kind=geo["type"], coordinates=geo["coordinates"]) if geo else None
            spent = ledger.spent_usd
            out = pipeline.run(q["text"], gi, app_llm, area=area, history=q["history"],
                               map_radius_m=geo.get("radius_m") if geo else None, deep_llm=deep_llm)
            res = out["result"].model_dump(mode="json", exclude_none=True)
            places = [{"name": p["label"], "lat": p["geometry"]["coordinates"][1],
                       "lon": p["geometry"]["coordinates"][0]} for p in res.get("geo_locations", [])]
            checks = {"places": len(places), "with_coordinates": len(places)}
            if geo:
                checks["inside_area"] = sum(inside_area(p["lat"], p["lon"], geo, radius) for p in places)
            row["georag"] = {"answer": res.get("answer_plain") or res["answer"], "status": res["status"],
                             "grounded": res["grounded"], "search": res.get("meta", {}).get("search"),
                             "places": places[:40], "citations": res.get("citations", []),
                             "seconds": round(time.time() - start, 1), "cost_usd": round(ledger.spent_usd - spent, 6),
                             "models": sorted({c.get("model") or "" for c in _calls(out)}), "checks": checks}
        except harness.CostCapExceeded as e:
            print(f"STOPPED before {q['id']}: {e}")
            break
        rows.append(row)
        print(f"{q['id']:4s} llm_only {row['llm_only']['checks']['with_coordinates']:3d} places "
              f"{row['llm_only']['seconds']:4.1f}s | text_rag {row['text_rag']['cited_valid']} cited "
              f"{row['text_rag']['seconds']:4.1f}s | georag {row['georag']['status']} "
              f"{row['georag']['checks']['places']} places {len(row['georag']['citations'])} cited "
              f"{row['georag']['seconds']:4.1f}s  (spent ${ledger.spent_usd:.3f})", flush=True)

    stamp = f"{datetime.now():%Y-%m-%d_%H%M%S}"
    path = harness.RESULTS_DIR / f"{stamp}_baselines.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {"started": stamp, "model": agent.MODEL, "deep_model": agent.DEEP_MODEL, "top_k": TOP_K,
            "paragraphs": len(text_ids), "spent_usd": round(ledger.spent_usd, 4)}
    path.write_text(json.dumps({"meta": meta, "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nsaved {path}  spent ${ledger.spent_usd:.4f}")


def _calls(out: dict) -> list[dict]:
    calls = []
    for key in ("plan", "resolve", "write"):
        obj = out.get(key)
        if obj is not None:
            calls += [c.model_dump() if hasattr(c, "model_dump") else c for c in getattr(obj, "llm_calls", []) or []]
    if "first" in out:
        calls += _calls(out["first"])
    return calls


# --- judge ---------------------------------------------------------------------------------------------------

class Grade(BaseModel):
    label: Literal["A", "B", "C"]
    answers: Literal["yes", "partly", "no", "declined"]
    supported: int = Field(description="factual claims the reference passages support")
    unsupported: int = Field(description="factual claims the passages do not mention")
    wrong: int = Field(description="claims the passages contradict, or that you know to be false")
    note: str = Field(description="one short sentence")


class Grades(BaseModel):
    grades: list[Grade]


JUDGE_PROMPT = """You grade three answers (A, B, C) to the same question about the Russia-Ukraine war, written by three
different systems. You get the question, the map selection if there is one, reference passages from a corpus of
Wikipedia articles about the war, and the three answers with the places each one lists.
For each answer give:
- answers: "yes" if it answers the question, "partly" if it answers only part of it or stays vague, "no" if it does
  not answer it, "declined" if it says it cannot answer or that the question is outside its scope;
- supported: how many of its factual claims the reference passages support;
- unsupported: how many of its factual claims the passages do not mention (true or not);
- wrong: how many of its claims the passages contradict, or that you know to be false;
- note: one short sentence.
Judge the content only, not the style or the length. Give a grade for each of A, B and C."""


def _short(text: str, words: int) -> str:
    w = (text or "").split()
    return " ".join(w[:words]) + (" ..." if len(w) > words else "")


def judge(args) -> None:
    data = json.loads(Path(args.path).read_text(encoding="utf-8"))
    from graph_index import GraphIndex
    gi = None
    ledger = harness.Ledger(args.max_cost)
    llm = harness.CachedLLM(agent.get_llm(model=args.judge_model), args.judge_model, ledger)
    for row in data["rows"]:
        if "grades" in row and not args.again:
            continue
        pool, seen = [], set()
        for p in row["text_rag"]["passages"]:
            seen.add(p["pointer"])
            pool.append(f"- ({p['article']}) {_short(p['text'], 110)}")
        for c in row["georag"]["citations"]:
            if c["pointer"] in seen:
                continue
            seen.add(c["pointer"])
            if gi is None:
                print("loading the graph for the agent's cited passages ...", flush=True)
                gi = GraphIndex.load()
            d = gi.G.nodes.get(c["pointer"]) or {}
            pool.append(f"- ({c.get('article')}) {_short(d.get('text', ''), 110)}")
        pool = pool[:20]
        systems = ["llm_only", "text_rag", "georag"]
        order = systems[:]
        random.Random(row["id"]).shuffle(order)
        labels = dict(zip("ABC", order))
        answers = "\n\n".join(
            f"Answer {lab}:\n{_short(row[s]['answer'], 320)}\nPlaces listed: "
            + (", ".join(p["name"] for p in row[s]["places"][:25]) or "none")
            for lab, s in labels.items())
        geo = row.get("map")
        msg = (f"Question: {row['text']}{map_in_words(geo)}\n\nReference passages:\n" + "\n".join(pool)
               + f"\n\n{answers}")
        try:
            parsed, call = structured_call(llm, Grades, [("system", JUDGE_PROMPT), ("human", msg)], step="judge",
                                           method=args.method)
        except harness.CostCapExceeded as e:
            print(f"STOPPED before {row['id']}: {e}")
            break
        if not parsed:
            print(f"{row['id']}: the judge's answer had the wrong shape")
            continue
        row["grades"] = {labels[g.label]: g.model_dump(exclude={"label"}) for g in parsed.grades}
        row["judge"] = {"model": call.model, "labels": labels, "cost_usd": call.cost_usd}
        print(f"{row['id']:4s} " + "  ".join(f"{s}: {row['grades'].get(s, {}).get('answers', '?')}" for s in systems)
              + f"  (spent ${ledger.spent_usd:.3f})", flush=True)
    data["meta"]["judge_model"] = args.judge_model
    data["meta"]["judge_spent_usd"] = round(data["meta"].get("judge_spent_usd", 0) + ledger.spent_usd, 4)
    Path(args.path).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"saved {args.path}  judge spent ${ledger.spent_usd:.4f}")


# --- report --------------------------------------------------------------------------------------------------

NAMES = {"llm_only": "Model alone", "text_rag": "Text RAG (BM25)", "georag": "GeoRAG agent"}


def report(args) -> None:
    """A Markdown report next to the JSON: the summary table, one row per question, and the three answers side by
    side (for reading and for rating by hand)."""
    import statistics as st
    path = Path(args.path)
    data = json.loads(path.read_text(encoding="utf-8"))
    rows, meta, S = data["rows"], data["meta"], list(NAMES)
    graded = [r for r in rows if "grades" in r]
    on_topic = [r for r in graded if r["id"] not in ("v7", "c3")]
    maps = [r for r in rows if r.get("map")]

    def col(fn):
        return [fn(s) for s in S]

    def pct(a, b):
        return f"{a}/{b} ({a / b:.0%})" if b else "-"

    lines = [f"# Comparison with two baselines, {meta['started']}", "",
             f"- **Questions:** {len(rows)}; all three systems on `{meta['model']}` (the agent digs deeper on "
             f"`{meta['deep_model']}` when an answer falls short)",
             f"- **Text RAG:** BM25 over the {meta['paragraphs']:,} paragraphs the agent reads, top {meta['top_k']}",
             f"- **Spent:** ${meta['spent_usd']:.3f} on answers"
             + (f", ${meta.get('judge_spent_usd', 0):.3f} on the judge (`{meta.get('judge_model')}`, blind)"
                if graded else ""), "",
             "## Summary", "", "| | " + " | ".join(NAMES.values()) + " |", "|---|---|---|---|"]

    def add(label, values):
        lines.append(f"| {label} | " + " | ".join(values) + " |")

    if graded:
        add(f"Answered the question (judge; {len(on_topic)} on-topic questions)",
            col(lambda s: pct(sum(r["grades"][s]["answers"] == "yes" for r in on_topic), len(on_topic))))
        add("...partly", col(lambda s: str(sum(r["grades"][s]["answers"] == "partly" for r in on_topic))))
        off = [r for r in graded if r["id"] in ("v7", "c3")]
        add(f"Off-topic questions ({len(off)}): what it did",
            col(lambda s: "; ".join(
                f"{r['id']} " + ("flagged as outside the corpus, then a general answer"
                                 if s == "georag" and r["georag"]["status"] == "out_of_scope"
                                 else r["grades"][s]["answers"]) for r in off)))
        for key, label in (("supported", "Claims supported by the corpus passages"),
                           ("unsupported", "Claims the passages don't mention"), ("wrong", "Claims judged wrong")):
            add(label, col(lambda s, k=key: str(sum(r["grades"][s][k] for r in graded))))
    add("Places with coordinates, per question (median / mean)",
        col(lambda s: f"{st.median(r[s]['checks']['with_coordinates'] for r in rows):g} / "
                      f"{st.mean(r[s]['checks']['with_coordinates'] for r in rows):.1f}"))
    add("Settlement coordinates within 10 km of the graph's point",
        col(lambda s: "by construction" if s == "georag" else
            pct(sum(r[s]['checks']['within_10km'] for r in rows), sum(r[s]['checks']['settlements_checked'] for r in rows))))
    add(f"Map questions ({len(maps)}): places inside the selection",
        col(lambda s: ", ".join(f"{r['id']} {r[s]['checks'].get('inside_area', 0)}/{r[s]['checks']['with_coordinates']}"
                                for r in maps)))
    add("Sources", ["{} listed, {} are corpus article titles (article level only)".format(
                        sum(len(r['llm_only']['sources']) for r in rows), sum(r['llm_only']['sources_in_corpus'] for r in rows)),
                    "{} citations of the retrieved passages".format(sum(r['text_rag']['cited_valid'] for r in rows)),
                    "{} passage citations; every place carries its paragraphs".format(
                        sum(len(r['georag']['citations']) for r in rows))])
    add("Seconds per question (median / max)",
        col(lambda s: f"{st.median(r[s]['seconds'] for r in rows):.1f} / {max(r[s]['seconds'] for r in rows):.1f}"))
    add("Cost per question, cents (mean)", col(lambda s: f"{st.mean(r[s]['cost_usd'] for r in rows) * 100:.3f}"))
    deeper = [r for r in rows if r["georag"].get("search") == "deeper"]
    normal = [r for r in rows if r["georag"].get("search") != "deeper"]
    if deeper and normal:
        add(f"GeoRAG: normal answers ({len(normal)}) / dug deeper ({len(deeper)})",
            ["", "", f"{st.mean(r['georag']['cost_usd'] for r in normal) * 100:.3f} / "
                     f"{st.mean(r['georag']['cost_usd'] for r in deeper) * 100:.2f} cents; "
                     f"{st.median(r['georag']['seconds'] for r in normal):.1f} / "
                     f"{st.median(r['georag']['seconds'] for r in deeper):.1f} s median"])

    lines += ["", "## Per question", "",
              "| id | question | " + " | ".join(f"{n}: answered · places · s" for n in NAMES.values()) + " |",
              "|---|---|---|---|---|"]
    for r in rows:
        cells = []
        for s in S:
            g = r.get("grades", {}).get(s, {}).get("answers", "?")
            cells.append(f"{g} · {r[s]['checks']['with_coordinates']} · {r[s]['seconds']:.1f}")
        lines.append(f"| {r['id']} | {r['text']} | " + " | ".join(cells) + " |")

    lines += ["", "## The answers", ""]
    for r in rows:
        lines += [f"### {r['id']}: {r['text']}", ""]
        if r.get("map"):
            lines += [f"*Map selection:* {map_in_words(r['map']).strip()}", ""]
        for s in S:
            x = r[s]
            g = r.get("grades", {}).get(s)
            lines += [f"**{NAMES[s]}**" + (f" — judge: {g['answers']}, {g['supported']} supported, "
                                           f"{g['unsupported']} not in the passages, {g['wrong']} wrong. {g['note']}"
                                           if g else ""), "",
                      x["answer"].strip(), "",
                      "*Places:* " + (", ".join(p["name"] for p in x["places"][:30]) or "none")
                      + (f" (+{x['checks']['with_coordinates'] - 30} more)" if x['checks']['with_coordinates'] > 30 else ""),
                      ""]
    out = path.with_suffix(".md")
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"saved {out}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="answer the questions with the three systems")
    r.add_argument("ids", nargs="*", help="question ids (default: the 26 in QUESTION_IDS)")
    r.add_argument("--max-cost", type=float, default=0.6, help="cost cap in USD (default 0.6)")
    j = sub.add_parser("judge", help="grade a run's answers blind")
    j.add_argument("path")
    j.add_argument("--judge-model", default=agent.DEEP_MODEL)
    j.add_argument("--method", default="json_schema", help="json_schema (Claude Sonnet) or function_calling")
    j.add_argument("--max-cost", type=float, default=0.5, help="cost cap in USD (default 0.5)")
    j.add_argument("--again", action="store_true", help="grade rows that already have grades")
    rep = sub.add_parser("report", help="write the Markdown report of a run")
    rep.add_argument("path")
    args = parser.parse_args()
    {"run": run, "judge": judge, "report": report}[args.command](args)


if __name__ == "__main__":
    main()
