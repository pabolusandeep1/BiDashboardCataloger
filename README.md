# BI Dashboard Cataloger

An automated pipeline for building and maintaining a unified inventory of external (web-embedded) and internal business intelligence (BI) dashboards, sub-dashboards/tabs, filters, geographic levels, and update timestamps.

## Overview

Manually cataloging BI portals and multi-tab reports takes significant staff time and quickly goes stale. This project automates discovery, extracts structured metadata using AI with explicit verification guardrails, and runs scheduled diffs so program leads only review new or changed items.

### Key Capabilities

- **External Embed Discovery:** Crawls target web domains to locate embedded BI iframes (such as Power BI, Tableau, or map portals) and navigates sub-dashboards/tabs to capture visible slicers, filters, geographic breakdowns, and timestamps.
- **Internal BI Metadata Sync:** Pulls read-only metadata exports from internal BI workspaces/servers to surface non-public reports and mark access visibility (`Public` vs. `Internal Only`).
- **AI Structuring & Grounding Checks:** Normalizes extracted text and metadata into a consistent catalog schema while requiring source-text grounding and flagging low-confidence or unverified fields (`NEEDS_REVIEW`).
- **Automated Diff & Change Alerts:** Compares scheduled runs against prior snapshots to detect newly added dashboards, tabs, or filter changes without manual re-auditing.

## Target Catalog Schema

| Field | Description |
| :--- | :--- |
| `dashboard_title` | Parent dashboard or report title |
| `sub_dashboard_title` | Individual page, view, or tab name within a multi-view report |
| `access_level` | `Public` or `Internal Only` |
| `program_or_division` | Owning program, division, or workspace |
| `data_summary` | Concise summary of metrics, subjects, and scope |
| `filters` | Available slicers, dimensions, and filter controls |
| `lowest_geo_level` | Finest geographic granularity displayed (e.g., Statewide, Region/District, County, ZIP, Facility) |
| `last_updated` | Published, uploaded, or dataset refresh date |
| `verification_status` | Review state (`Unverified`, `NEEDS_REVIEW`, `Confirmed`) |

## Workflow

1. **Discover:** Crawl public pages for embedded dashboards/tabs and export internal BI metadata.
2. **Extract & Structure:** Parse text, filter labels, geographic references, and refresh dates into the standard schema.
3. **Verify:** Flag uncertain extractions for spot-checking against screenshots or source metadata, then route division slices for sign-off.
4. **Schedule Updates:** Run recurring jobs (e.g., weekly) to append new items and flag changes since the last run.

## Project Structure

```text
├── src/
│   ├── crawler/          # Public page & embedded dashboard/tab discovery
│   ├── bi_metadata/      # Internal BI metadata ingestion & normalization
│   ├── enrichment/       # LLM metadata structuring & grounding checks
│   └── diff/             # Snapshot comparison & change reporting
├── config/               # Target domains, schema definitions, and schedule settings
├── output/               # Generated catalog snapshots, screenshots, and review queues
└── README.md
