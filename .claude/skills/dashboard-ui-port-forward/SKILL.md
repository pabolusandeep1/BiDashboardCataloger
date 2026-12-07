---
name: dashboard-ui-port-forward
description: Build and run the Master Dashboard Hub web UI with a button-gated "Scrap UI" action, combined new and prior dashboard records, Date From and Last N Days filters, combination/grouping views, and VS Code Port Forwarding CLI flags. Use when creating or modifying `src/app.py` or `README.md`.
---

## Workflow
1. **Button-Gated Scraping Only:** Load existing records from `data/` and overrides on startup and page reload. Trigger live scraping and embedding refresh only when the user clicks **Scrap UI**.
2. **Combined View & Time Filters:** Show new and previously seen dashboards together (marking items new to the latest scrape) with **Date From** and **Last N Days** filters plus filters for `program`, `access_scope` (`Public` vs. `Internal-Only`), `lowest_geography`, and keyword/semantic search.
3. **Manager Navigation & Consolidation:** Provide clear drill-downs into dashboard metadata/filters, direct links to verified sources, and similarity/overlap grouping to help managers spot dashboards that can be combined.
4. **VS Code Port Forwarding:** Support `--host` (default `0.0.0.0`) and `--port` CLI arguments, keep debug mode disabled by default, and document port visibility hygiene in `README.md`.