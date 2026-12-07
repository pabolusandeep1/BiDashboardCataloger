"""Single entry point: discovery -> override merge -> embeddings -> validation.

    python -m src.update_pipeline                 # full live run
    python -m src.update_pipeline --render        # also render pages/dashboards with Playwright
    python -m src.update_pipeline --skip-scrape   # re-apply overrides, re-embed, validate (no network)

The UI's "Scrap UI" button calls :func:`run_pipeline` - nothing else triggers a live scrape.
"""
from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Any, Callable

from . import catalog, vector_store
from .common import data_dir, exports_dir
from .discover_dashboards import DiscoveryError, run_discovery
from .validate_catalog import run_validation

log = logging.getLogger("dashboard_hub.pipeline")


def run_pipeline(
    *,
    skip_scrape: bool = False,
    render: bool = False,
    max_depth: int | None = None,
    max_pages: int | None = None,
    ddir: Path | None = None,
    edir: Path | None = None,
    progress: Callable[[str], None] | None = None,
    **discovery_kwargs: Any,
) -> dict:
    ddir = ddir or data_dir()
    edir = edir or exports_dir()
    say = progress or (lambda m: log.info(m))
    result: dict[str, Any] = {}

    if skip_scrape:
        say("Skipping live scrape; re-applying overrides to stored records.")
        state = catalog.load_state(ddir)
        combined = catalog.apply_overrides(state, ddir)
        catalog.write_combined(combined, state, ddir)
        catalog.export_review_csv(combined, edir)
    else:
        say("Starting live discovery…")
        result["discovery"] = run_discovery(ddir=ddir, edir=edir, render=render, max_depth=max_depth,
                                            max_pages=max_pages, progress=say, **discovery_kwargs)
        combined = catalog.load_combined_catalog(ddir)

    say("Updating local vector embeddings…")
    result["embeddings"] = vector_store.rebuild_index(combined, ddir)
    say("Validating catalog…")
    report = run_validation(ddir, records=combined)
    result["validation"] = {k: report[k] for k in ("ok", "error_count", "warning_count", "broken_link_count",
                                                   "unverified_field_counts")}
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Iowa HHS dashboard catalog update pipeline.")
    parser.add_argument("--skip-scrape", action="store_true", help="No network: overrides + embeddings + validation.")
    parser.add_argument("--render", action="store_true", help="Use Playwright (if installed) to render pages.")
    parser.add_argument("--max-depth", type=int)
    parser.add_argument("--max-pages", type=int)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        result = run_pipeline(skip_scrape=args.skip_scrape, render=args.render,
                              max_depth=args.max_depth, max_pages=args.max_pages)
    except DiscoveryError as exc:
        log.error(str(exc))
        return 2
    disc = result.get("discovery")
    if disc:
        log.info("Scrape %s: %d new, %d updated, %d not found this run, %d records total.",
                 disc["scrape_run_id"], disc["new_count"], disc["updated_count"], disc["missing_count"],
                 disc["combined_count"])
    log.info("Embeddings: %s", result["embeddings"])
    log.info("Validation: %s", result["validation"])
    return 0 if result["validation"]["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
