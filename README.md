# Iowa HHS Master Dashboard Hub

A local web app that discovers, catalogs, and organizes public Iowa HHS dashboards, hub pages, sub-pages and linked BI reports (Power BI, Tableau, and others) in one place. Managers can filter the catalog, inspect each dashboard, find overlapping dashboards that could be combined, and open or embed them.

Crawling starts from these seed pages (`config/crawl_config.yaml`):

- https://hhs.iowa.gov/dashboard_welcome
- https://hhs.iowa.gov/about/data-reports (includes the Iowa Public Health Tracking Portal pages)
- https://hhs.iowa.gov/about/data-reports/medicaid-reports

## Ground rules

| Rule | How it is enforced |
| --- | --- |
| **`data/` never goes to Git** | `data/` and `exports/` are in `.gitignore`. A test checks this. |
| **No scraping on load** | Opening or refreshing the UI only reads files in `data/`. Live crawling runs only when you click **🔄 Scrap UI** or run the CLI pipeline. Tests check this too. |
| **No invented values** | Every field is copied from fetched or rendered content, page metadata, or your override file. Each value records an `evidence` note showing where it came from. Anything that can't be verified is set to `"Not detected"`. |
| **History is kept** | Every run is merged with earlier runs. `first_seen_utc` is preserved and `last_scraped_utc` / `scrape_run_id` are updated. Items that disappear are kept and marked *Not found in latest scrape*. |

## Setup

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt

# Optional: render JavaScript pages and read text inside BI dashboards
pip install playwright; python -m playwright install chromium
```

## Run locally

```powershell
python src/app.py                    # host 0.0.0.0, port 8501
python src/app.py --host 127.0.0.1 --port 8601
```

`src/app.py` starts Streamlit with debug detail turned off (`client.showErrorDetails = none`, viewer-only toolbar). Errors are logged in the terminal and never shown as stack traces in the browser. `.streamlit/config.toml` applies the same settings if you run `streamlit run src/app.py` directly.

On first start the catalog is empty. Click **🔄 Scrap UI** to run the first crawl. With the default settings (150 pages) it takes about 3–4 minutes.

## Share a live review link (VS Code Port Forwarding)

1. Start the app: `python src/app.py --port 8501`.
2. In VS Code, open the **Ports** panel (*View → Open View… → Ports*), click **Forward a Port**, and enter `8501`.
3. Right-click the forwarded port → **Port Visibility**:
   - **Private** (default): only people signed in with *your* GitHub/Microsoft account can open it. Use this for your own testing.
   - **Public**: *anyone with the URL* can open it with no sign-in. Use this only for a scheduled review, share the link only with the reviewer, and switch back to Private (or stop forwarding) as soon as the review ends.
4. Copy the forwarded address and send it to your manager.

Security reminders:
- The forwarded app can trigger crawls (**Scrap UI**) and shows everything in `data/`, including **Internal-Only** entries from your override file. Don't make the port public if `data/overrides.yaml` contains entries that shouldn't leave your team.
- Binding to `0.0.0.0` (the default) also exposes the app on your local network. If you only need port forwarding, run with `--host 127.0.0.1`. VS Code forwards localhost ports without problems.
- Stop the app (Ctrl+C) when you are done.

## Using the hub

**Sidebar → 🔄 Scrap UI.** Crawls the seed pages and the dashboard sub-pages and links it finds, staying within the configured domains and depth/page limits and following `robots.txt`. It then updates the history, the vector index and the validation report. Afterwards a banner shows how many items are new, updated, or not found, and lists the newly discovered titles. Under *Scrape options* you can change the depth and page limits or turn on Playwright rendering.

**Filters:**
- **Date applies to**: choose *First seen* or *Last scraped*.
- **Date From**: tick *Enable Date From* and pick a date.
- **Last N Days**: pick a preset (1/7/14/30/90/180/365) or *Custom*. If you set both Date From and Last N Days, a record must match both. Records without a known date are hidden while a date filter is on.
- Program, Access scope (`Public` / `Internal-Only`), Lowest geography, Resource type, **New only**, include/exclude items not found in the latest scrape, Keyword search, and **Semantic search** (local embeddings).

**Tabs:**
- **📋 Catalog**: new and previously seen records together. The *Status* column shows 🆕 New, ✏️ Updated, ⚠️ Not in latest scrape, or 🔒 Director entry. Includes direct links, the parent page, and a CSV download.
- **🧭 Navigate**: hub page → sub-page → dashboard tree, built from the crawl's parent/child links.
- **🔍 Inspect**: every field with its evidence or override source, an **Open directly ↗** button, an embedded preview (only when the target allows framing; many pages, including hhs.iowa.gov itself, send `X-Frame-Options: SAMEORIGIN`), and similar dashboards.
- **🧩 Combine & Group**: similarity groups (cosine threshold slider) with shared attributes, group-by-attribute counts, and saved **combined views** that show several dashboards side by side in tabs (stored in `data/saved_groups.json`).
- **🕓 History**: the run log and how many records were first seen on each day.
- **✅ Validation**: the latest validation report. You can re-run validation here; it uses local data only.

## CLI pipeline

```powershell
python -m src.update_pipeline                # crawl -> merge history -> overrides -> embeddings -> validate
python -m src.update_pipeline --render       # also render with Playwright (slower)
python -m src.update_pipeline --skip-scrape  # no network: re-apply overrides, re-embed, validate
python -m src.validate_catalog [--check-links] [--strict]
python -m src.discover_dashboards            # crawl + merge only
```

If none of the seed pages can be reached, the run stops and existing data is left unchanged.

## Director override workflow

1. Copy `config/overrides.example.yaml` to `data/overrides.yaml` (gitignored). You can also use `config/internal_dashboards.example.csv` → `data/internal_dashboards.csv`.
2. **Confirm or correct public records** under `overrides:`. Match a record by its exact `source_url` or `id` (both are shown in the Inspect tab) and set any of `title, program, division, access_scope, data_summary, filters_detected, lowest_geography, date_info, notes`.
3. **Add internal-only dashboards** under `internal_dashboards:` (or as CSV rows). Leave out any field you can't confirm and it will show as `Not detected`. A `source_url` is optional for Internal-Only items.
4. Refresh the browser. Overrides are applied when the page loads and no scrape is needed. Run `python -m src.update_pipeline --skip-scrape` to also refresh `data/catalog_combined.json`, the review CSV, and the embeddings.

Overrides never overwrite automated data. The scraped value is kept underneath, shown in Inspect, and later scrapes keep updating it. To review by division, send `exports/division_review.csv` (sorted by division and program, with blank `review_status` and `reviewer_notes` columns).

## Files

```text
config/crawl_config.yaml       seeds, allowed domains, limits, BI host patterns, program vocabulary
config/*.example.*             override templates (real files live in data/)
src/app.py                     Streamlit hub + --host/--port launcher
src/discover_dashboards.py     crawler and evidence-based field extraction
src/catalog.py                 history merge, overrides, Date From / Last N Days filtering, CSV export
src/vector_store.py            local embeddings, semantic search, similarity groups
src/validate_catalog.py        schema/link/field validation
src/update_pipeline.py         CLI entry point (also used by the Scrap UI button)
tests/                         offline tests (fake website; no network)

data/ (gitignored)
  scraped_state.json           automated layer: every record ever scraped
  catalog_combined.json        scraped + overrides + internal entries
  history_snapshots.jsonl      one line per run with that run's raw records
  scrape_runs.jsonl            run summaries
  vector_index.npz             embeddings
  validation_report.json       latest validation
  overrides.yaml / internal_dashboards.csv / saved_groups.json
exports/division_review.csv    (gitignored)
```

### Embeddings

By default (`DASHBOARD_HUB_EMBEDDER=auto`) the app uses `sentence-transformers/all-MiniLM-L6-v2` only if the package is installed *and* the model is already in the local cache. It never downloads a model on its own. Otherwise it uses a built-in feature-hashing embedder that needs no extra packages and works offline. Set `DASHBOARD_HUB_EMBEDDER=hash` to force the built-in embedder. Changing embedders rebuilds the index automatically.

### What the crawler can and cannot detect

- **Program** is taken from the program section heading on the Agency Dashboards page, or from a program-vocabulary phrase that appears word for word in the item's title or surrounding text.
- **Filters** and **lowest geography** come from phrases such as "filter by …", "options include …", "by county", "only available at the state level" (sentences that say data is *not* available are skipped), or from rendered slicer titles.
- **Date info** comes from "Last updated / Data as of …" text, or else the parent page's `<meta og:updated_time>`. Dates from page metadata are labelled as page-level dates.
- Power BI and Tableau content is drawn with JavaScript, so plain HTML crawls usually can't see filters inside dashboards. Use `--render` or the override file for those fields.
- TLS: the crawler checks certificates against the OS certificate store (`truststore`). This is needed because some state servers, such as the IDPH Tableau server, omit intermediate certificates. Certificate checking is never turned off.

## Tests

```powershell
python -m pytest
```

The tests cover: no scraping on load or refresh and exactly one scrape per **Scrap UI** click, history building up across runs, the `data/` gitignore rule, `"Not detected"` fallbacks, Date From / Last N Days filtering, overrides, validation, embeddings, and the CLI flags.
