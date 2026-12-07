"""Date From / Last N Days filtering, director overrides, validation, gitignore, vectors."""
from __future__ import annotations

import shutil
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from src import catalog
from src.common import NOT_DETECTED, REPO_ROOT, REQUIRED_FIELDS
from src.validate_catalog import validate_records
from src.vector_store import HashingEmbedder, VectorStore

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


def rec(rid, first_seen, last_scraped=None, **kw):
    base = {f: NOT_DETECTED for f in REQUIRED_FIELDS}
    base.update(id=rid, title=f"Dash {rid}", access_scope="Public", source_url=f"https://x.gov/{rid}",
                crawl_depth=1, http_status=200, first_seen_utc=first_seen,
                last_scraped_utc=last_scraped or first_seen, is_new_in_latest_scrape=False)
    base.update(kw)
    return base


RECORDS = [
    rec("a", "2026-12-05T08:00:00Z", program="Medicaid", lowest_geography="County", is_new_in_latest_scrape=True),
    rec("b", "2026-11-20T08:00:00Z", "2026-12-05T08:00:00Z", program="SNAP"),
    rec("c", "2026-09-01T08:00:00Z", "2026-12-05T08:00:00Z", program="Medicaid", access_scope="Internal-Only"),
    rec("d", NOT_DETECTED, NOT_DETECTED, program="Fiscal"),
]


def ids(rs):
    return sorted(r["id"] for r in rs)


# --------------------------------------------------------------------------- date filters
def test_no_date_filter_returns_everything():
    assert ids(catalog.filter_records(RECORDS, now=NOW)) == ["a", "b", "c", "d"]


def test_date_from_filter():
    out = catalog.filter_records(RECORDS, date_from=date(2026, 11, 15), now=NOW)
    assert ids(out) == ["a", "b"]                         # undated "d" excluded when filtering by date


def test_last_n_days_filter():
    assert ids(catalog.filter_records(RECORDS, last_n_days=7, now=NOW)) == ["a"]
    assert ids(catalog.filter_records(RECORDS, last_n_days=30, now=NOW)) == ["a", "b"]
    assert ids(catalog.filter_records(RECORDS, last_n_days=120, now=NOW)) == ["a", "b", "c"]


def test_date_from_and_last_n_days_combine_with_and():
    out = catalog.filter_records(RECORDS, date_from="2026-12-01", last_n_days=120, now=NOW)
    assert ids(out) == ["a"]


def test_date_filter_on_last_scraped_field():
    out = catalog.filter_records(RECORDS, date_field="last_scraped_utc", last_n_days=7, now=NOW)
    assert ids(out) == ["a", "b", "c"]


def test_other_filters_compose_with_dates():
    out = catalog.filter_records(RECORDS, last_n_days=120, programs=["Medicaid"], now=NOW)
    assert ids(out) == ["a", "c"]
    assert ids(catalog.filter_records(RECORDS, access_scopes=["Internal-Only"], now=NOW)) == ["c"]
    assert ids(catalog.filter_records(RECORDS, geographies=["County"], now=NOW)) == ["a"]
    assert ids(catalog.filter_records(RECORDS, new_only=True, now=NOW)) == ["a"]
    assert ids(catalog.filter_records(RECORDS, keyword="dash b", now=NOW)) == ["b"]


# --------------------------------------------------------------------------- overrides
OVERRIDES_YAML = """
overrides:
  - match: {source_url: "https://x.gov/a"}
    set:
      lowest_geography: ZIP Code
      division: Division of Medicaid
    confirmed_by: Program Director
internal_dashboards:
  - title: Internal Waitlist Tracker
    program: Medicaid
    filters_detected: "county; month"
"""


def test_overrides_and_internal_entries(dirs):
    ddir, _ = dirs
    ddir.mkdir(parents=True)
    (ddir / catalog.OVERRIDES_FILE).write_text(OVERRIDES_YAML, encoding="utf-8")
    state = {"records": [RECORDS[0]], "latest_scrape_run_id": "run-1", "override_first_seen": {}}
    combined = {r["title"]: r for r in catalog.apply_overrides(state, ddir)}

    a = combined["Dash a"]
    assert a["lowest_geography"] == "ZIP Code"
    assert a["auto_values"]["lowest_geography"] == "County"   # automated value preserved
    assert a["field_sources"]["division"] == "override"
    assert RECORDS[0]["lowest_geography"] == "County"          # scraped layer untouched

    internal = combined["Internal Waitlist Tracker"]
    assert internal["access_scope"] == "Internal-Only"
    assert internal["filters_detected"] == ["county", "month"]
    assert internal["lowest_geography"] == NOT_DETECTED       # not supplied -> not invented
    assert internal["first_seen_utc"] == NOT_DETECTED
    assert validate_records(list(combined.values()))["ok"]


# --------------------------------------------------------------------------- validation
def test_validator_flags_schema_problems():
    bad_public = rec("x", "2026-12-01T00:00:00Z", source_url="")
    broken = rec("y", "2026-12-01T00:00:00Z", http_status=404)
    tls = rec("z", "2026-12-01T00:00:00Z", http_status="Error: SSLError (TLS certificate verification failed)")
    missing = {"id": "m", "title": "Missing fields", "access_scope": "Public", "source_url": "https://x.gov"}
    report = validate_records([bad_public, broken, tls, missing, dict(RECORDS[0]), dict(RECORDS[0])])
    issues = " | ".join(e["issue"] for e in report["errors"])
    assert "Public item has empty or invalid source_url" in issues
    assert "Missing required fields" in issues
    assert "Duplicate id" in issues
    assert report["broken_link_count"] == 1                    # TLS failure is not a broken link
    assert any(w["kind"] == "tls_unverified" for w in report["warnings"])
    assert not report["ok"]


# --------------------------------------------------------------------------- gitignore
def test_data_dir_is_gitignored():
    lines = [ln.strip() for ln in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()]
    assert "data/" in lines
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    for path in ("data/history_snapshots.jsonl", "data/vector_index.npz", "data/catalog_combined.json",
                 "exports/division_review.csv"):
        res = subprocess.run(["git", "check-ignore", "-q", path], cwd=REPO_ROOT)
        assert res.returncode == 0, f"{path} is not ignored"


# --------------------------------------------------------------------------- vectors
def test_vector_store_search_groups_and_persistence(tmp_path: Path):
    recs = [
        rec("cc1", "2026-12-01T00:00:00Z", title="Child Care Capacity by County", program="Child Care"),
        rec("cc2", "2026-12-01T00:00:00Z", title="Child Care Capacity Trends by County", program="Child Care"),
        rec("md", "2026-12-01T00:00:00Z", title="Medicaid Enrollment Unwind", program="Medicaid"),
    ]
    store = VectorStore(tmp_path, embedder=HashingEmbedder())
    assert store.update(recs)["embedded"] == 3
    store.save()
    assert store.search("medicaid enrollment")[0][0] == "md"
    groups = store.similarity_groups(threshold=0.5)
    assert any(set(g["ids"]) == {"cc1", "cc2"} for g in groups)

    reloaded = VectorStore(tmp_path, embedder=HashingEmbedder())
    assert reloaded.load()
    stats = reloaded.update(recs)
    assert stats["reused"] == 3 and stats["embedded"] == 0
