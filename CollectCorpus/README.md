# CollectCorpus

Builds the Wikipedia corpus that the rest of the pipeline (NER → graph & geocoding) runs on,
keeps it up to date without re-downloading everything, filters it to military content, and exports
`DATA.json` in exactly the format of `examples/DATA.json` for the next step.

```
build ──► update ──► filter (categories) ──► selector (content) ──► export
pages.jsonl (rich: sections, coordinates, revisions)  ──►  DATA.json ({title: text}, for ApplyNER)
```

**Notebook:** [`CollectCorpus.ipynb`](CollectCorpus.ipynb) runs on its own in Colab. Parts 1–5 hold the code
of the pipeline (Wikipedia access, build, update, filter, export) with a short explanation per function,
and Part 6 runs it: a quick demo (about 2 minutes) and the full corpus behind a `RUN_FULL` flag.
The scripts' `main()` only parses arguments and calls the same functions
(`build()`, `update()`, `filter_corpus()`, `export_data_json()`; `summarize()` is in the scripts only).
[Open in Colab](https://colab.research.google.com/github/arielax-212/Corpus2GeoRAG/blob/main/CollectCorpus/CollectCorpus.ipynb).

**`DATA.json.gz`** in this folder is the output for the next step: the final corpus, **2,286 pages** (2026-10-30, 3 pages refreshed 2026-12-07; see "Refreshing a few pages" below),
`{title: text}`, in exactly the format of `examples/DATA.json`, compressed with gzip (9 MB; 28 MB uncompressed is
too big for GitHub):
```python
import gzip, json
with gzip.open("DATA.json.gz", "rt", encoding="utf-8") as f:
    data = json.load(f)          # {title: text}, the same dict as DATA.json
```
It holds the pages of the earlier corpus and of the
BFS expansion that the selector (v3, EmbeddingGemma 2) accepts, plus earlier-corpus pages that are partly military
(two signals: the category filter and the text); the "review" zone is kept aside for a manual decision
(see "The final corpus" below). What is in it and how it was chosen: [`DATA_SUMMARY.md`](DATA_SUMMARY.md). The richer `pages.jsonl` files (with sections, coordinates, links and
revisions) stay in `data/` and are not committed.

## Setup
```bash
pip install -r requirements.txt
```
Run all commands from this folder. Output goes to `data/<corpus name>/` (not committed to git).

## Scripts
| Script | What it does |
|---|---|
| `wiki_client.py` | Shared Wikipedia access (`wikipedia-api` + direct MediaWiki API calls, retry on HTTP 429). |
| `explore_page.py` | Inspect one page: `python explore_page.py Ukraine en` |
| `build_corpus.py` | Collect pages from category trees + seed pages. Resumable. |
| `update_corpus.py` | Incremental update: re-downloads only pages that changed on Wikipedia. |
| `filter_corpus.py` | Keeps military content, by the decisions in `filters/category_review.csv`. Writes a new corpus; the original is not touched. |
| `export_corpus.py` | Writes `DATA.json` (`{title: text}`) in exactly the format of `examples/DATA.json`. |
| `selector/` | The selector: decides from a page's text how related it is to the corpus (see below). |
| `summarize_corpus.py` | Writes `summaries/<name>/summary.md` (overview) and `summary.csv` (one row per page). These are committed, so the team can see what's in the corpus without the data. |

## The selector (`selector/`)
Decides, from the text itself, whether a page belongs in the corpus (the Russia–Ukraine war, military focus).
It is meant as the gate for new pages, and was also applied to the existing corpus.
```
page ─► paragraphs ─► EmbeddingGemma 2 vectors ─► logistic regression ─► probability per paragraph
     ─► related paragraphs = probability ≥ 0.7;  page score = their share
     ─► accept  if score ≥ 0.30, or ≥ 7 related paragraphs (long pages with a military section)
        review  if 0.10 ≤ score < 0.30        reject  if score < 0.10
```
- **Training (v3):** 3,009 paragraphs of the 40 pages in `selector/training_pages_v3.csv`: 20 clearly related
  (battles, units, weapons, commanders, strikes) and 20 not (close in topic but not military, or military but another
  war). Each paragraph is an example. 61 paragraphs that contradict their page's label (e.g. a football paragraph on a
  military page) were removed after cross-validation by page (`flag_paragraphs.py`).
- **Embedding model:** [google/embeddinggemma-2](https://huggingface.co/google/embeddinggemma-2) (text part, 768
  numbers per vector), compared on the same data with E5 (multilingual-e5-large): about the same accuracy
  (AUC 0.868 vs 0.864 on 2,842 corpus pages never trained on; 92.3% of "accept" pages correct for both), but more
  related pages accepted (1,456 vs 1,372) and ~1.6x faster.
- **Use it:**
  ```python
  from selector.selector import Selector
  gate = Selector.load("selector/model")     # downloads EmbeddingGemma 2 on first use; a GPU is much faster
  gate.score_page(text)    # {"score", "decision": "accept"/"review"/"reject", "paragraphs", "related_paragraphs"}
  ```
  EmbeddingGemma 2 needs recent `sentence-transformers` and `transformers`, and `torchvision`.
- **Files:** `selector.py` (the selector), `build_training_set.py` (splitting pages into paragraphs, the training set:
  `python -m selector.build_training_set --pages selector/training_pages_v3.csv --out data/selector/v3`),
  `flag_paragraphs.py` (training paragraphs that contradict their page), `prepare_eval.py` (the test set),
  `model/` (the trained classifier, v3 with Gemma).
- **Earlier versions:** v2 (E5, 20 pages, `training_pages.csv`, `SelectorTraining.ipynb`, `ScoreNewPages.ipynb`,
  `apply_to_corpus.py`, `summaries/ukraine_war_selected/`) built the previous `DATA.json` (1,602 pages);
  its model is in the git history.

## Expanding the corpus: BFS over page links (depth 1)
New pages come from the links of the pages already in the corpus, one step away, and each new page
enters only if the selector accepts it.
```bash
python -m selector.expand_bfs --min-links 10     # find candidates, resolve redirects, download (resumable)
```
- Candidates: pages linked from at least `--min-links` corpus pages, not in the corpus, real articles
  ("List of …" pages skipped by default: their content is mostly tables). Redirects and other names of corpus
  pages are resolved and dropped. Pages scored before are not downloaded again.
- Scoring runs on Colab GPU: `selector/ScoreNewPages.ipynb` (upload `candidates_links10.jsonl` to `MyDrive/selector`).
- First run (`--min-links 10`, 2026-10-19): 4,106 new pages (scored then with v2:
  `summaries/expansion_links10/expansion_scores.csv`). With v3 they are part of the final corpus below.

## The final corpus (`selector/build_final_corpus.py`)
```bash
python -m selector.build_final_corpus     # -> data/ukraine_war_final/ (pages.jsonl, DATA.json, review_pages.jsonl)
python -m selector.add_reviewed           # applies the decisions marked in the two Excels and rebuilds
```
- Pages: the earlier corpus (1,910), the BFS pages collected before (354) and downloaded (3,543), and the 40
  training pages (decided by their hand label). Scores were computed on Colab (GPU) with both Gemma and E5.
- **Who enters (two signals):** the selector's "accept" (2,023), plus earlier-corpus pages - which passed the
  military category filter - in the review zone (209) or rejected but with ≥ 3 military paragraphs (33, e.g. Kyiv,
  Donetsk); BFS pages accepted only by the 7-paragraph rule with < 10% military go to review (38, e.g.
  International Space Station). With the 20 related training pages: **2,285**. Details: `DATA_SUMMARY.md`.
- **Manual decisions:** two Excels (local, `summaries/ukraine_war_final/`) show each page's opening and most
  military paragraphs, with a dropdown: `review_pages.xlsx` (418 review pages: להוסיף / לא להוסיף) and
  `cleanup_pages.xlsx` (467 borderline pages in the corpus, weakest first: להוציא / להשאיר). `add_reviewed`
  records the decisions in `selector/manual_decisions.csv` (committed) and rebuilds; run it after every round.
- The same corpus is built with E5 for comparison (2,216 pages; 2,078 in both).

## Refreshing a few pages (`selector/refresh_pages.py`)
Brings chosen pages up to date without rebuilding anything: the next steps rerun only on these pages.
```bash
python -m selector.refresh_pages --title "2026 Crimean Bridge attacks" --title "2026 Ukrainian counteroffensives"
```
- A page in the corpus is downloaded again if its revision changed; a new page enters only if the selector accepts it.
- Writes `DATA.json(.gz)` and `UPDATE_<date>.json` (`{title: text}`, only the changed pages, for NER and the graph),
  and logs every refresh in `selector/refreshed_pages.csv`. After a rebuild with `build_final_corpus`, run
  `python -m selector.refresh_pages --file selector/refreshed_pages.csv` to bring them back.
- **2026-12-07:** added *2026 Crimean Bridge attacks* (selector: accept, 16 of 21 paragraphs military) and updated
  *2026 Ukrainian counteroffensives* (Operation Bear Trap, Operation Whale) and *Peace negotiations in the
  Russo-Ukrainian war (2022–present)*. Corpus: **2,286 pages**. The three pages alone: `updates/UPDATE_2026-12-07.json`.

## Building the Russia–Ukraine war corpus
```bash
python build_corpus.py --name ukraine_war --depth 2 \
  --category "Category:Russo-Ukrainian war (2022–present)" \
  --category "Category:Russo-Ukrainian war" \
  --category "Category:Military operations of the Russian invasion of Ukraine@3" \
  --category "Category:Military units and formations of the Russian invasion of Ukraine@3" \
  --category "Category:Military equipment of the Russian invasion of Ukraine@3" \
  --category "Category:Battles of the war in Donbas@0" \
  --category "Category:Oblasts of Ukraine@0" \
  --seed "Ukraine" --seed "Russia" --seed "Russo-Ukrainian war" \
  --seed "Annexation of Crimea by the Russian Federation" --seed "War in Donbas" \
  --seed-file seeds/team_DATA_json_titles.txt \
  --seed-file seeds/recommended_forces_battles_places.txt
```
- The whole tree is walked 2 levels deep. The three military branches go one level deeper (`@3`),
  because battles sit at level 3 (e.g. *Military operations → Battles → Battles by year → Battles … in 2022*).
  Taking the *whole* tree to depth 3 was tested and rejected: it adds ~1,700 mostly unrelated pages
  (sports leagues, TV episodes, sanctioned politicians).
- `seeds/team_DATA_json_titles.txt` holds the 897 titles of `examples/DATA.json`, so this corpus
  contains every page the team already works with.
- `seeds/recommended_forces_battles_places.txt` adds pages the corpus links to often but didn't contain:
  armed forces and units, War in Donbas battles (2014–2021), key places and historical background.
  Seed files ignore blank lines and lines starting with `#`.
- Category names are case-sensitive (`Russo-Ukrainian war`, lowercase "war").

## Keeping it up to date
```bash
python update_corpus.py --name ukraine_war --dry-run    # only report what changed
python update_corpus.py --name ukraine_war --skip-new   # refresh changed pages only
python update_corpus.py --name ukraine_war              # also add pages new in the categories
```
Every saved page has a revision id (`revid`). The update asks Wikipedia for the current `revid` of all
pages (50 per request, a few seconds in total) and re-downloads only the ones that differ.
Renamed pages are re-fetched under the new title, deleted pages are kept and marked `"status": "missing"`.
Every change is logged to `data/<name>/changes.jsonl`.

## Filtering to military content
```bash
python filter_corpus.py --name ukraine_war --out ukraine_war_military
python summarize_corpus.py --name ukraine_war_military
```
- `filters/category_review.csv` lists every category pages came from, with a Hebrew translation,
  a recommendation, the reason, and the `decision` (`keep` / `remove`) that the filter uses.
- A page from a removed category is still kept ("rescued") if it also belongs to a kept category
  (`source` only records the first category it was found in), or if it is a person with a military role
  (categories like *Russian admirals*, *Ukrainian military personnel …*).
- The report is in `summaries/<out>/`: `filter_report.md` (removed / rescued and why) and `removed.csv`.

## Exporting `DATA.json` for the next step
```bash
python export_corpus.py --name ukraine_war_military     # -> data/ukraine_war_military/DATA.json
```
The text of each page is its `content` field: the raw text exactly as Wikipedia returns it
(`== Heading ==` lines, empty sections kept), which is what `examples/DATA.json` holds. The file is written
with `json.dump` defaults like the original, so `ApplyNER` reads it as is.

## Output format: `data/<name>/pages.jsonl`
One JSON object per line, one line per page:

| Field | Meaning |
|---|---|
| `title`, `pageid`, `url`, `lang` | Page identity |
| `revid`, `last_edited` | Wikipedia revision (used by the update) |
| `fetched_at` | When we downloaded it |
| `source` | Category the page was found in, `seed`, or `seed-file:<file>` |
| `coordinates` | `{"lat", "lon"}` when Wikipedia has them, else `null` |
| `summary` | Intro text before the first heading |
| `sections` | `[{"path": "History > World War II", "level": 2, "text": ...}, ...]` |
| `text` | Full plain text of the page |
| `content` | The raw text in Wikipedia's own format (`== Heading ==`), used for `DATA.json` |
| `categories` | Topical categories (maintenance categories removed) |
| `links` | Titles of Wikipedia pages this page links to |

Tables, images and the infobox are not included.
