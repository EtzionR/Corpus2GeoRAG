"""Refresh a few pages of the final corpus without rebuilding it: download the given titles again, add new ones
that the selector accepts, and write DATA.json + a small update file with only those pages for the next steps.

    python -m selector.refresh_pages --title "2026 Crimean Bridge attacks" --title "2026 Ukrainian counteroffensives"
    python -m selector.refresh_pages --file selector/refreshed_pages.csv      # repeat every refresh logged so far

* A page already in the corpus is replaced by its current version (only if its revid changed).
* A new page enters only if the selector accepts it (--force adds it anyway, recorded as such).
* Writes data/ukraine_war_final/pages.jsonl, DATA.json, DATA.json.gz, and UPDATE_<date>.json: {title: text} of the
  pages that changed, so NER and the graph can run on them alone.
* Every refresh is logged in selector/refreshed_pages.csv (committed). selector.build_final_corpus rebuilds from
  the October sources, so after it run this script with --file to bring the refreshed pages back.
"""
import argparse
import json
import shutil
import sys
from datetime import date
from pathlib import Path

import pandas as pd

from build_corpus import corpus_dir, fetch_page, load_pages
from export_corpus import export_data_json
from selector.build_final_corpus import OUT
from wiki_client import client, page_meta

sys.stdout.reconfigure(encoding="utf-8")

LOG = Path("selector/refreshed_pages.csv")   # date, title, action, revid, old_revid, score, related, decision


def refresh(titles, force=False):
    path = corpus_dir(OUT) / "pages.jsonl"
    pages = load_pages(path)
    metas = page_meta(titles)
    wiki = client()
    changed, log = {}, []
    selector = None
    for title in titles:
        meta = metas.get(title)
        if meta is None:
            print(f"  ! {title}: not on Wikipedia")
            continue
        title = meta["title"]                                   # the current name, after redirects
        old = pages.get(title)
        if old and old.get("revid") == meta["revid"]:
            print(f"  = {title}: unchanged (revid {meta['revid']})")
            continue
        rec = fetch_page(wiki, meta, old["source"] if old else "refresh", with_links=True)
        row = {"date": date.today().isoformat(), "title": title, "revid": meta["revid"],
               "old_revid": old.get("revid") if old else None}
        if old:
            row["action"] = "updated"
        else:
            if selector is None:
                from selector.selector import Selector
                print("loading the selector (EmbeddingGemma 2)...")
                selector = Selector.load("selector/model")
            s = selector.score_page(rec["content"])
            row.update(score=s["score"], related=s["related_paragraphs"], decision=s["decision"])
            print(f"  selector: {title}: {s}")
            if s["decision"] != "accept" and not force:
                print(f"  - {title}: not added ({s['decision']}); --force adds it anyway")
                continue
            row["action"] = "added" if s["decision"] == "accept" else "added (forced)"
        pages[title] = rec
        changed[title] = rec["content"]
        log.append(row)
        print(f"  + {title}: {row['action']}, {len(old['content']) if old else 0:,} -> {len(rec['content']):,} chars")

    if not changed:
        print("nothing changed")
        return
    shutil.copy(path, path.with_name("pages.before_refresh.jsonl"))   # one step back, just in case
    with path.open("w", encoding="utf-8") as f:
        for p in pages.values():
            f.write(json.dumps(p, ensure_ascii=False) + "\n")
    export_data_json(OUT)
    update = corpus_dir(OUT) / f"UPDATE_{date.today().isoformat()}.json"
    update.write_text(json.dumps(changed), encoding="utf-8")
    log = pd.DataFrame(log).reindex(columns=["date", "title", "action", "revid", "old_revid", "score", "related", "decision"])
    log[["old_revid", "related"]] = log[["old_revid", "related"]].astype("Int64")
    log.to_csv(LOG, mode="a", header=not LOG.exists(), index=False, encoding="utf-8-sig")
    print(f"wrote {update} ({len(changed)} pages); logged in {LOG}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--title", action="append", default=[], help="page title (repeat for several)")
    ap.add_argument("--file", help="a CSV with a 'title' column (e.g. selector/refreshed_pages.csv)")
    ap.add_argument("--force", action="store_true", help="add new pages even if the selector does not accept them")
    args = ap.parse_args()
    titles = args.title + (pd.read_csv(args.file, encoding="utf-8-sig").title.drop_duplicates().tolist() if args.file else [])
    if not titles:
        ap.error("give --title or --file")
    refresh(titles, args.force)


if __name__ == "__main__":
    main()
