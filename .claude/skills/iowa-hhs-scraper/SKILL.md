---
name: iowa-hhs-scraper
description: Crawl open Iowa HHS dashboard hubs and sub-dashboards, merge internal/director overrides, accumulate gitignored snapshots and local vector embeddings, validate schema/links, and enforce strict anti-hallucination rules. Use when building or modifying the crawler, override merge, vector store, or validator.
---

## Workflow
1. **Seed & Sub-Dashboard Discovery:** Crawl open Iowa HHS pages (including `https://hhs.iowa.gov/dashboard_welcome`, `https://hhs.iowa.gov/about/data-reports`, and `https://hhs.iowa.gov/about/data-reports/medicaid-reports`) and follow relevant child/sub-dashboard links and embedded BI/report references without guessing URLs.
2. **Strict Grounding:** Record `http_status`, `source_url`, `discovery_method`, `first_seen_utc`, `last_scraped_utc`, and `is_new_in_latest_scrape`. Set unverified fields (`program`, `division`, `data_summary`, `filters_detected`, `lowest_geography`, `date_info`) to `"Not detected"`.
3. **Overrides & Internal Scope:** Merge `data/overrides.yaml` or `data/internal_dashboards.csv` so staff/directors can supply `Internal-Only` entries or confirm/override public fields while preserving automated updates.
4. **Accumulate History & Embeddings:** Append snapshots and update combined catalog files plus local vector embeddings inside `data/` (gitignored).
5. **Validate:** Run schema and link/field checks in `src/validate_catalog.py` before serving catalog updates.