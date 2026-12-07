"""Catalog persistence: merge scrapes with history, apply director overrides, filter, export.

Storage layout (all under the gitignored data dir):
  scraped_state.json       automated layer: every record ever scraped (no overrides applied)
  catalog_combined.json    scraped_state + overrides + internal entries (what the UI shows)
  history_snapshots.jsonl  one line per scrape run with that run's raw records
  scrape_runs.jsonl        one summary line per scrape run
  overrides.yaml           director overrides + internal-only entries (hand-edited)
  internal_dashboards.csv  optional tabular internal-only entries (hand-edited)
Exports: exports/division_review.csv
"""
from __future__ import annotations

import copy
import csv
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import yaml

from .common import (
    ACCESS_INTERNAL,
    ACCESS_SCOPES,
    NOT_DETECTED,
    OVERRIDABLE_FIELDS,
    REQUIRED_FIELDS,
    TRACKED_FIELDS,
    data_dir,
    display_value,
    exports_dir,
    parse_utc,
    stable_id,
)

STATE_FILE = "scraped_state.json"
COMBINED_FILE = "catalog_combined.json"
HISTORY_FILE = "history_snapshots.jsonl"
RUNS_FILE = "scrape_runs.jsonl"
OVERRIDES_FILE = "overrides.yaml"
INTERNAL_CSV_FILE = "internal_dashboards.csv"
REVIEW_CSV_FILE = "division_review.csv"

STATUS_ACTIVE = "Active"
STATUS_MISSING = "Not found in latest scrape"
STATUS_OVERRIDE = "Director/internal entry"


# --------------------------------------------------------------------------- I/O helpers
def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
    tmp.replace(path)


def _append_jsonl(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + "\n")


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return rows


def load_state(ddir: Path | None = None) -> dict:
    ddir = ddir or data_dir()
    state = _read_json(ddir / STATE_FILE, {})
    state.setdefault("records", [])
    state.setdefault("latest_scrape_run_id", None)
    state.setdefault("latest_scrape_utc", None)
    state.setdefault("override_first_seen", {})
    return state


def save_state(state: dict, ddir: Path | None = None) -> None:
    _write_json((ddir or data_dir()) / STATE_FILE, state)


def load_runs(ddir: Path | None = None) -> list[dict]:
    return read_jsonl((ddir or data_dir()) / RUNS_FILE)


# --------------------------------------------------------------------------- merge
def merge_scrape(
    previous: list[dict], scraped: list[dict], run_id: str, now_utc: str
) -> tuple[list[dict], dict]:
    """Merge a new scrape into prior records.

    - Known ids keep ``first_seen_utc``; ``last_scraped_utc``/``scrape_run_id`` are refreshed.
    - New ids get ``first_seen_utc = now`` and ``is_new_in_latest_scrape = True``.
    - Prior records not seen this run are kept (history) and marked ``Not found in latest scrape``.
    """
    prev_by_id = {r["id"]: r for r in previous}
    merged: list[dict] = []
    new_ids, updated_ids = [], []
    seen: set[str] = set()

    for rec in scraped:
        rec = copy.deepcopy(rec)
        rid = rec["id"]
        if rid in seen:
            continue
        seen.add(rid)
        old = prev_by_id.get(rid)
        rec["last_scraped_utc"] = now_utc
        rec["scrape_run_id"] = run_id
        rec["status"] = STATUS_ACTIVE
        rec["seen_in_latest_scrape"] = True
        if old is None:
            rec["first_seen_utc"] = now_utc
            rec["is_new_in_latest_scrape"] = True
            rec["updated_in_latest_scrape"] = False
            rec["changed_fields"] = []
            new_ids.append(rid)
        else:
            rec["first_seen_utc"] = old.get("first_seen_utc", now_utc)
            rec["is_new_in_latest_scrape"] = False
            changed = [f for f in TRACKED_FIELDS if old.get(f) != rec.get(f)]
            rec["changed_fields"] = changed
            rec["updated_in_latest_scrape"] = bool(changed)
            if changed:
                updated_ids.append(rid)
        merged.append(rec)

    missing_ids = []
    for rid, old in prev_by_id.items():
        if rid in seen:
            continue
        rec = copy.deepcopy(old)
        rec["is_new_in_latest_scrape"] = False
        rec["updated_in_latest_scrape"] = False
        rec["seen_in_latest_scrape"] = False
        rec["changed_fields"] = []
        rec["status"] = STATUS_MISSING
        merged.append(rec)
        missing_ids.append(rid)

    summary = {
        "new_count": len(new_ids),
        "updated_count": len(updated_ids),
        "missing_count": len(missing_ids),
        "seen_count": len(seen),
        "total_scraped_records": len(merged),
        "new_ids": new_ids,
        "updated_ids": updated_ids,
        "missing_ids": missing_ids,
    }
    return merged, summary


def record_scrape(
    scraped: list[dict], run_id: str, now_utc: str, run_meta: dict, ddir: Path | None = None
) -> dict:
    """Merge a scrape into persisted state and append history. Returns the run summary."""
    ddir = ddir or data_dir()
    state = load_state(ddir)
    merged, summary = merge_scrape(state["records"], scraped, run_id, now_utc)
    state["records"] = merged
    state["latest_scrape_run_id"] = run_id
    state["latest_scrape_utc"] = now_utc
    summary = {"scrape_run_id": run_id, "scraped_utc": now_utc, **run_meta, **summary}

    # Register first-seen timestamps for override/internal entries (local data only).
    for entry in load_internal_entries(ddir):
        state["override_first_seen"].setdefault(entry["id"], {"utc": now_utc, "run_id": run_id})

    save_state(state, ddir)
    _append_jsonl(
        ddir / HISTORY_FILE,
        {"scrape_run_id": run_id, "scraped_utc": now_utc, "records": scraped},
    )
    _append_jsonl(ddir / RUNS_FILE, summary)
    return summary


# --------------------------------------------------------------------------- overrides
def load_overrides(ddir: Path | None = None) -> dict:
    path = (ddir or data_dir()) / OVERRIDES_FILE
    if not path.exists():
        return {"overrides": [], "internal_dashboards": []}
    with open(path, "r", encoding="utf-8") as fh:
        payload = yaml.safe_load(fh) or {}
    payload.setdefault("overrides", [])
    payload.setdefault("internal_dashboards", [])
    payload["overrides"] = payload["overrides"] or []
    payload["internal_dashboards"] = payload["internal_dashboards"] or []
    return payload


def _split_list(value: Any) -> Any:
    if isinstance(value, str) and ";" in value:
        return [v.strip() for v in value.split(";") if v.strip()]
    return value


def _clean(value: Any) -> Any:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return value.strip() if isinstance(value, str) else value


def _internal_from_row(row: dict, origin: str) -> dict | None:
    title = _clean(row.get("title"))
    url = _clean(row.get("source_url")) or ""
    if not title and not url:
        return None
    rid = _clean(row.get("id")) or stable_id(title or "", url, prefix="int-")
    scope = _clean(row.get("access_scope")) or ACCESS_INTERNAL
    rec: dict[str, Any] = {f: NOT_DETECTED for f in REQUIRED_FIELDS}
    rec.update(
        {
            "id": rid,
            "title": title or NOT_DETECTED,
            "access_scope": scope,
            "source_url": url,
            "discovery_method": f"director_override ({origin})",
            "resource_type": _clean(row.get("resource_type")) or "Internal dashboard",
            "platform": _clean(row.get("platform")) or NOT_DETECTED,
            "embeddable": NOT_DETECTED,
            "status": STATUS_OVERRIDE,
            "seen_in_latest_scrape": False,
            "updated_in_latest_scrape": False,
            "changed_fields": [],
            "also_found_on": [],
            "parent_title": NOT_DETECTED,
            "evidence": {},
            "auto_values": {},
            "added_utc": _clean(row.get("added_utc")),
        }
    )
    for field in ("program", "division", "data_summary", "filters_detected",
                  "lowest_geography", "date_info", "parent_url", "notes"):
        val = _clean(row.get(field))
        if val is not None:
            rec[field] = _split_list(val) if field == "filters_detected" else val
    rec["field_sources"] = {f: "override" for f in OVERRIDABLE_FIELDS if _clean(row.get(f)) is not None}
    if _clean(row.get("confirmed_by")):
        rec["confirmed_by"] = row["confirmed_by"]
    return rec


def load_internal_entries(ddir: Path | None = None) -> list[dict]:
    ddir = ddir or data_dir()
    entries = []
    for row in load_overrides(ddir)["internal_dashboards"]:
        rec = _internal_from_row(row or {}, OVERRIDES_FILE)
        if rec:
            entries.append(rec)
    csv_path = ddir / INTERNAL_CSV_FILE
    if csv_path.exists():
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                rec = _internal_from_row(row, INTERNAL_CSV_FILE)
                if rec:
                    entries.append(rec)
    return entries


def _match_override(rec: dict, match: dict) -> bool:
    if not match:
        return False
    if "id" in match and match["id"] != rec.get("id"):
        return False
    if "source_url" in match and match["source_url"] != rec.get("source_url"):
        return False
    return "id" in match or "source_url" in match


def apply_overrides(state: dict, ddir: Path | None = None) -> list[dict]:
    """Combine automated records with director overrides and internal entries (in memory)."""
    ddir = ddir or data_dir()
    overrides = load_overrides(ddir)["overrides"]
    combined = []
    for rec in state.get("records", []):
        rec = copy.deepcopy(rec)
        rec.setdefault("field_sources", {})
        rec.setdefault("auto_values", {})
        for ov in overrides:
            if not ov or not _match_override(rec, ov.get("match") or {}):
                continue
            for field, value in (ov.get("set") or {}).items():
                if field not in OVERRIDABLE_FIELDS:
                    continue
                rec["auto_values"][field] = rec.get(field, NOT_DETECTED)
                rec[field] = _split_list(value) if field == "filters_detected" else value
                rec["field_sources"][field] = "override"
            if ov.get("confirmed_by"):
                rec["confirmed_by"] = ov["confirmed_by"]
        combined.append(rec)

    latest_run = state.get("latest_scrape_run_id")
    first_seen_map = state.get("override_first_seen", {})
    known_ids = {r["id"] for r in combined}
    for rec in load_internal_entries(ddir):
        if rec["id"] in known_ids:
            continue
        seen = first_seen_map.get(rec["id"])
        if seen:
            rec["first_seen_utc"] = seen["utc"]
            rec["scrape_run_id"] = seen["run_id"]
            rec["is_new_in_latest_scrape"] = seen["run_id"] == latest_run
        else:
            rec["first_seen_utc"] = rec.get("added_utc") or NOT_DETECTED
            rec["scrape_run_id"] = NOT_DETECTED
            rec["is_new_in_latest_scrape"] = False
        rec["last_scraped_utc"] = NOT_DETECTED
        rec.pop("added_utc", None)
        combined.append(rec)
        known_ids.add(rec["id"])
    return combined


def load_combined_catalog(ddir: Path | None = None) -> list[dict]:
    """Read-only load used by the UI: local state + overrides. Never touches the network."""
    ddir = ddir or data_dir()
    return apply_overrides(load_state(ddir), ddir)


def write_combined(records: list[dict], state: dict, ddir: Path | None = None) -> Path:
    ddir = ddir or data_dir()
    path = ddir / COMBINED_FILE
    _write_json(
        path,
        {
            "latest_scrape_run_id": state.get("latest_scrape_run_id"),
            "latest_scrape_utc": state.get("latest_scrape_utc"),
            "record_count": len(records),
            "records": records,
        },
    )
    return path


def export_review_csv(records: list[dict], edir: Path | None = None) -> Path:
    edir = edir or exports_dir()
    edir.mkdir(parents=True, exist_ok=True)
    path = edir / REVIEW_CSV_FILE
    cols = list(REQUIRED_FIELDS) + ["resource_type", "platform", "embeddable", "status",
                                    "scrape_run_id", "override_fields", "review_status", "reviewer_notes"]
    sorted_recs = sorted(records, key=lambda r: (display_value(r.get("division")),
                                                 display_value(r.get("program")),
                                                 display_value(r.get("title"))))
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=cols)
        writer.writeheader()
        for rec in sorted_recs:
            row = {c: display_value(rec.get(c)) for c in cols if c in rec}
            row["is_new_in_latest_scrape"] = str(bool(rec.get("is_new_in_latest_scrape")))
            row["override_fields"] = "; ".join(sorted((rec.get("field_sources") or {}).keys()))
            row["review_status"] = ""
            row["reviewer_notes"] = ""
            writer.writerow(row)
    return path


# --------------------------------------------------------------------------- filtering
def _as_utc_date(value: date | datetime | str | None) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    return parse_utc(value)


def filter_records(
    records: Iterable[dict],
    *,
    date_field: str = "first_seen_utc",
    date_from: date | datetime | str | None = None,
    last_n_days: int | None = None,
    now: datetime | None = None,
    programs: Iterable[str] | None = None,
    access_scopes: Iterable[str] | None = None,
    geographies: Iterable[str] | None = None,
    new_only: bool = False,
    include_missing: bool = True,
    keyword: str | None = None,
) -> list[dict]:
    """Filter records. Date From and Last N Days are combined with AND.

    Records whose ``date_field`` is ``Not detected`` are excluded whenever a date filter is active.
    """
    now = now or datetime.now(timezone.utc)
    start = _as_utc_date(date_from)
    if last_n_days is not None and last_n_days > 0:
        window_start = now - timedelta(days=int(last_n_days))
        start = max(start, window_start) if start else window_start
    programs = set(programs or [])
    scopes = set(access_scopes or [])
    geos = set(geographies or [])
    kw = (keyword or "").strip().lower()

    out = []
    for rec in records:
        if start is not None:
            when = parse_utc(rec.get(date_field))
            if when is None or when < start:
                continue
        if programs and display_value(rec.get("program")) not in programs:
            continue
        if scopes and rec.get("access_scope") not in scopes:
            continue
        if geos and display_value(rec.get("lowest_geography")) not in geos:
            continue
        if new_only and not rec.get("is_new_in_latest_scrape"):
            continue
        if not include_missing and rec.get("status") == STATUS_MISSING:
            continue
        if kw:
            haystack = " ".join(
                display_value(rec.get(f))
                for f in ("title", "program", "division", "data_summary", "filters_detected",
                          "lowest_geography", "source_url", "parent_title", "platform")
            ).lower()
            if kw not in haystack:
                continue
        out.append(rec)
    return out


def distinct_values(records: Iterable[dict], field: str) -> list[str]:
    return sorted({display_value(r.get(field)) for r in records})


__all__ = [
    "ACCESS_SCOPES",
    "apply_overrides",
    "distinct_values",
    "export_review_csv",
    "filter_records",
    "load_combined_catalog",
    "load_runs",
    "load_state",
    "merge_scrape",
    "record_scrape",
    "write_combined",
]
