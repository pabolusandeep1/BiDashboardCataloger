# Iowa HHS Master Dashboard Hub

## Project Goal
Build a Python web application that discovers and catalogs public Iowa HHS dashboards and sub-dashboards (starting from open pages such as `https://hhs.iowa.gov/dashboard_welcome`, `https://hhs.iowa.gov/about/data-reports`, and `https://hhs.iowa.gov/about/data-reports/medicaid-reports`, plus linked sub-dashboards and portals like the Iowa Public Health Tracking Portal) so a manager can browse capabilities, group/combine dashboards, and share a live review link via VS Code Port Forwarding.

## Non-Negotiable Rules
1. **Gitignored `data/`:** Never commit scraped snapshots, historical logs, or vector embeddings to Git. Keep `data/` in `.gitignore`.
2. **No Auto-Scraping on Load:** Loading or refreshing the UI must read existing local data/overrides only. Live scraping runs ONLY when the user clicks the **Scrap UI** button or runs the CLI update pipeline.
3. **Combined History + Date Filtering:** Display newly scraped and previously stored records together, with filters for **Date From** and **Last N Days** alongside program, access scope (`Public` vs. `Internal-Only`), lowest geography, and search/grouping.
4. **Anti-Hallucination:** Never guess or invent URLs, dashboard titles, programs, divisions, filters, lowest geography, or dates. If a field is not verified in fetched content, rendered DOM/metadata, or an override file, set it to `"Not detected"`.
5. **Port Forwarding Ready:** `src/app.py` must accept `--host` (default `0.0.0.0`) and `--port` without exposing debug stack traces.