"""Validate the combined catalog: schema, required fields, URLs, dates, broken links, unverified fields.

    python -m src.validate_catalog [--check-links] [--strict]

``--check-links`` re-requests public source URLs (network); without it, the stored
``http_status`` from the last scrape is used. Writes ``data/validation_report.json``.
"""
from __future__ import annotations

import argparse
import json
import logging
from collections import Counter
from pathlib import Path
from urllib.parse import urlparse

from . import catalog
from .common import (
    ACCESS_PUBLIC,
    ACCESS_SCOPES,
    GROUNDED_FIELDS,
    NOT_DETECTED,
    REQUIRED_FIELDS,
    data_dir,
    is_not_detected,
    load_config,
    parse_utc,
    utc_now_iso,
)

log = logging.getLogger("dashboard_hub.validate")
REPORT_FILE = "validation_report.json"


def _is_http_url(url: object) -> bool:
    if not isinstance(url, str) or not url.strip():
        return False
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _is_tls_error(status: object) -> bool:
    return isinstance(status, str) and status.startswith("Error: SSLError")


def _status_broken(status: object) -> bool:
    if isinstance(status, int):
        return status >= 400
    return isinstance(status, str) and status.startswith("Error") and not _is_tls_error(status)


def validate_records(records: list[dict]) -> dict:
    errors: list[dict] = []
    warnings: list[dict] = []
    unverified: Counter = Counter()
    ids = Counter(r.get("id") for r in records)

    def err(rec: dict, msg: str) -> None:
        errors.append({"id": rec.get("id"), "title": rec.get("title"), "issue": msg})

    def warn(rec: dict, msg: str, kind: str) -> None:
        warnings.append({"id": rec.get("id"), "title": rec.get("title"), "issue": msg, "kind": kind})

    for rec in records:
        missing = [f for f in REQUIRED_FIELDS if f not in rec]
        if missing:
            err(rec, f"Missing required fields: {', '.join(missing)}")
        if not rec.get("id"):
            err(rec, "Empty id")
        elif ids[rec["id"]] > 1:
            err(rec, "Duplicate id")
        if rec.get("access_scope") not in ACCESS_SCOPES:
            err(rec, f"access_scope must be one of {ACCESS_SCOPES}, got {rec.get('access_scope')!r}")
        if rec.get("access_scope") == ACCESS_PUBLIC and not _is_http_url(rec.get("source_url")):
            err(rec, "Public item has empty or invalid source_url")
        elif rec.get("source_url") and not _is_http_url(rec.get("source_url")):
            err(rec, f"Invalid source_url: {rec.get('source_url')!r}")
        for f in ("first_seen_utc", "last_scraped_utc"):
            val = rec.get(f)
            if val not in (None, NOT_DETECTED) and parse_utc(val) is None:
                err(rec, f"{f} is not an ISO-8601 timestamp: {val!r}")
        if not isinstance(rec.get("is_new_in_latest_scrape"), bool):
            err(rec, "is_new_in_latest_scrape must be boolean")
        depth = rec.get("crawl_depth")
        if not (depth == NOT_DETECTED or (isinstance(depth, int) and depth >= 0)):
            err(rec, f"crawl_depth must be a non-negative int or '{NOT_DETECTED}'")
        for f in GROUNDED_FIELDS:
            val = rec.get(f)
            if val in (None, "", []):
                err(rec, f"{f} is empty; use '{NOT_DETECTED}' when unverified")
            elif is_not_detected(val):
                unverified[f] += 1
            elif (rec.get("field_sources") or {}).get(f) not in ("scraped", "override") and f != "title":
                warn(rec, f"{f} has a value but no recorded provenance", "unverified")
        if _status_broken(rec.get("http_status")):
            warn(rec, f"Broken link: HTTP status {rec.get('http_status')}", "broken_link")
        elif _is_tls_error(rec.get("http_status")):
            warn(rec, "TLS certificate could not be verified by the crawler; open manually to confirm",
                 "tls_unverified")
        if rec.get("status") == catalog.STATUS_MISSING:
            warn(rec, "Not found in latest scrape (kept from history)", "missing")
        if is_not_detected(rec.get("title")):
            warn(rec, "Title not detected", "unverified")

    return {
        "validated_utc": utc_now_iso(),
        "record_count": len(records),
        "error_count": len(errors),
        "warning_count": len(warnings),
        "broken_link_count": sum(1 for w in warnings if w["kind"] == "broken_link"),
        "unverified_field_counts": dict(unverified),
        "errors": errors,
        "warnings": warnings,
        "ok": not errors,
    }


def recheck_links(records: list[dict], config: dict | None = None) -> None:
    """Refresh http_status of public records in place (network; CLI only)."""
    from .discover_dashboards import HttpFetcher

    cfg = config or load_config()
    fetcher = HttpFetcher(cfg.get("user_agent", "IowaHHSDashboardHub/1.0"), float(cfg.get("timeout_seconds", 20)))
    try:
        for rec in records:
            if rec.get("access_scope") == ACCESS_PUBLIC and _is_http_url(rec.get("source_url")):
                rec["http_status"] = fetcher.fetch(rec["source_url"], want_body=False).status
    finally:
        fetcher.close()


def run_validation(ddir: Path | None = None, check_links: bool = False, records: list[dict] | None = None) -> dict:
    ddir = ddir or data_dir()
    records = records if records is not None else catalog.load_combined_catalog(ddir)
    if check_links:
        recheck_links(records)
    report = validate_records(records)
    ddir.mkdir(parents=True, exist_ok=True)
    with open(ddir / REPORT_FILE, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, ensure_ascii=False)
    return report


def load_report(ddir: Path | None = None) -> dict | None:
    path = (ddir or data_dir()) / REPORT_FILE
    if not path.exists():
        return None
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate the combined dashboard catalog.")
    parser.add_argument("--check-links", action="store_true", help="Re-request public URLs (network).")
    parser.add_argument("--strict", action="store_true", help="Exit non-zero on warnings too.")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    report = run_validation(check_links=args.check_links)
    log.info("%d records: %d errors, %d warnings (%d broken links). Unverified fields: %s",
             report["record_count"], report["error_count"], report["warning_count"],
             report["broken_link_count"], report["unverified_field_counts"])
    for e in report["errors"][:25]:
        log.info("ERROR %s (%s): %s", e["id"], e["title"], e["issue"])
    if report["errors"] or (args.strict and report["warnings"]):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
