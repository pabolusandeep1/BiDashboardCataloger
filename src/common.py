"""Shared constants, paths, schema, and helpers for the Iowa HHS Dashboard Hub."""
from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

NOT_DETECTED = "Not detected"
ACCESS_PUBLIC = "Public"
ACCESS_INTERNAL = "Internal-Only"
ACCESS_SCOPES = (ACCESS_PUBLIC, ACCESS_INTERNAL)

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = REPO_ROOT / "config" / "crawl_config.yaml"

# Required catalog schema (order is also the CSV column order).
REQUIRED_FIELDS = (
    "id",
    "title",
    "program",
    "division",
    "access_scope",
    "data_summary",
    "filters_detected",
    "lowest_geography",
    "date_info",
    "source_url",
    "parent_url",
    "crawl_depth",
    "discovery_method",
    "http_status",
    "first_seen_utc",
    "last_scraped_utc",
    "is_new_in_latest_scrape",
)

# Additional fields the crawler records (provenance / navigation helpers).
EXTRA_FIELDS = (
    "scrape_run_id",
    "resource_type",
    "platform",
    "embeddable",
    "status",
    "seen_in_latest_scrape",
    "updated_in_latest_scrape",
    "changed_fields",
    "also_found_on",
    "parent_title",
    "evidence",
    "field_sources",
    "auto_values",
    "notes",
)

# Fields that must be grounded in fetched content or overrides; default to NOT_DETECTED.
GROUNDED_FIELDS = (
    "title",
    "program",
    "division",
    "data_summary",
    "filters_detected",
    "lowest_geography",
    "date_info",
)

# Fields a director override may set.
OVERRIDABLE_FIELDS = (
    "title",
    "program",
    "division",
    "access_scope",
    "data_summary",
    "filters_detected",
    "lowest_geography",
    "date_info",
    "notes",
)

# Fields compared between runs to flag "updated" records.
TRACKED_FIELDS = (
    "title",
    "program",
    "division",
    "data_summary",
    "filters_detected",
    "lowest_geography",
    "date_info",
    "http_status",
    "embeddable",
)


def data_dir() -> Path:
    """Local, gitignored data directory (overridable with DASHBOARD_HUB_DATA_DIR)."""
    return Path(os.environ.get("DASHBOARD_HUB_DATA_DIR", REPO_ROOT / "data"))


def exports_dir() -> Path:
    return Path(os.environ.get("DASHBOARD_HUB_EXPORTS_DIR", REPO_ROOT / "exports"))


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_utc(value: Any) -> datetime | None:
    """Parse an ISO date/datetime string into an aware UTC datetime; None if not parseable."""
    if not isinstance(value, str) or not value or value == NOT_DETECTED:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def stable_id(*parts: str, prefix: str = "") -> str:
    digest = hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:12]
    return f"{prefix}{digest}"


def load_config(path: Path | None = None) -> dict:
    with open(path or CONFIG_PATH, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def is_not_detected(value: Any) -> bool:
    return value is None or value == "" or value == NOT_DETECTED or value == []


def display_value(value: Any) -> str:
    """Render list/scalar field values for tables and CSV."""
    if isinstance(value, list):
        return "; ".join(str(v) for v in value) if value else NOT_DETECTED
    if value is None or value == "":
        return NOT_DETECTED
    return str(value)
