"""Crawler grounding, 'Not detected' fallbacks, and history accumulation across runs."""
from __future__ import annotations

import json

import pytest

from src import catalog, discover_dashboards
from src.common import NOT_DETECTED, REQUIRED_FIELDS, stable_id
from src.discover_dashboards import (
    DiscoveryError,
    detect_date,
    detect_division,
    detect_filters,
    detect_geography,
    normalize_url,
    run_discovery,
)
from tests.conftest import (
    HUB,
    PBI_CHILD_CARE,
    PBI_FISCAL,
    SUB,
    TABLEAU_ASTHMA,
    TABLEAU_NEW,
    FakeFetcher,
    site,
)


def _by_url(records):
    return {r["source_url"]: r for r in records}


def _run(cfg, fetcher, dirs, monkeypatch, now):
    monkeypatch.setattr(discover_dashboards, "utc_now_iso", lambda: now)
    ddir, edir = dirs
    return run_discovery(cfg, ddir=ddir, edir=edir, fetcher=fetcher, sleep=lambda s: None)


# --------------------------------------------------------------------------- grounding
def test_records_have_required_fields_and_grounded_values(test_config, dirs, monkeypatch):
    _run(test_config, site(1), dirs, monkeypatch, "2026-11-01T00:00:00Z")
    recs = _by_url(catalog.load_combined_catalog(dirs[0]))

    for rec in recs.values():
        assert all(f in rec for f in REQUIRED_FIELDS), rec["id"]

    child = recs[PBI_CHILD_CARE]
    assert child["title"] == "Child Care Dashboard"            # iframe title attribute
    assert child["program"] == "Child Care"                    # section heading on hub page
    assert child["filters_detected"] == ["county", "year"]
    assert child["lowest_geography"] == "County"
    assert child["date_info"] == "Last updated: March 3, 2026"
    assert child["evidence"]["lowest_geography"].startswith("Text:")
    assert child["embeddable"].startswith("Yes")
    assert child["parent_url"] == HUB and child["crawl_depth"] == 1
    assert child["access_scope"] == "Public" and child["http_status"] == 200

    asthma = recs[TABLEAU_ASTHMA]
    assert asthma["title"] == "Asthma Data Visualization"      # generic anchor -> heading
    assert asthma["platform"] == "Tableau"
    assert asthma["lowest_geography"] == "State"               # "only available at the state level"
    assert asthma["parent_url"] == SUB and asthma["crawl_depth"] == 2

    # Excluded / out-of-scope links are never cataloged; nav links outside <main> are not followed.
    assert not any("youtube" in u for u in recs)
    assert not any("somewhere-else" in u for u in recs)


def test_unverified_fields_fall_back_to_not_detected(test_config, dirs, monkeypatch):
    _run(test_config, site(1), dirs, monkeypatch, "2026-11-01T00:00:00Z")
    fiscal = _by_url(catalog.load_combined_catalog(dirs[0]))[PBI_FISCAL]
    for field in ("filters_detected", "lowest_geography", "date_info", "division", "data_summary"):
        assert fiscal[field] == NOT_DETECTED, field
        assert field not in fiscal["evidence"]


@pytest.mark.parametrize("detector", [detect_filters, detect_geography, detect_date, detect_division])
def test_detectors_return_not_detected_without_evidence(detector):
    value, evidence = detector("Learn more about the HHS agency dashboard initiative.")
    assert value == NOT_DETECTED and evidence is None


def test_geography_ignores_negated_sentences():
    assert detect_geography("Data are not available by county. Rates are shown statewide.")[0] == "State"


def test_safelinks_are_unwrapped_not_guessed():
    wrapped = ("https://gcc02.safelinks.protection.outlook.com/?url=https%3A%2F%2Fapp.powerbigov.us"
               "%2Fview%3Fr%3Dabc&data=x")
    assert normalize_url(wrapped, HUB) == "https://app.powerbigov.us/view?r=abc"
    assert normalize_url("#section", HUB) is None
    assert normalize_url("mailto:a@b.c", HUB) is None


def test_no_seed_reachable_leaves_catalog_untouched(test_config, dirs, monkeypatch):
    _run(test_config, site(1), dirs, monkeypatch, "2026-11-01T00:00:00Z")
    before = (dirs[0] / catalog.STATE_FILE).read_text(encoding="utf-8")
    with pytest.raises(DiscoveryError):
        _run(test_config, FakeFetcher({}), dirs, monkeypatch, "2026-11-02T00:00:00Z")
    assert (dirs[0] / catalog.STATE_FILE).read_text(encoding="utf-8") == before


# --------------------------------------------------------------------------- history
def test_history_accumulates_across_runs(test_config, dirs, monkeypatch):
    ddir, edir = dirs
    s1 = _run(test_config, site(1), dirs, monkeypatch, "2026-11-01T00:00:00Z")
    assert s1["new_count"] == s1["seen_count"] > 0

    s2 = _run(test_config, site(2), dirs, monkeypatch, "2026-11-08T00:00:00Z")
    recs = _by_url(catalog.load_combined_catalog(ddir))

    child = recs[PBI_CHILD_CARE]                      # seen in both runs
    assert child["first_seen_utc"] == "2026-11-01T00:00:00Z"
    assert child["last_scraped_utc"] == "2026-11-08T00:00:00Z"
    assert child["scrape_run_id"] == s2["scrape_run_id"]
    assert child["is_new_in_latest_scrape"] is False

    new = recs[TABLEAU_NEW]                           # only in run 2
    assert new["is_new_in_latest_scrape"] is True
    assert new["first_seen_utc"] == "2026-11-08T00:00:00Z"
    assert new["lowest_geography"] == "County"
    assert s2["new_ids"] == [stable_id(TABLEAU_NEW, prefix="pub-")]

    fiscal = recs[PBI_FISCAL]                         # only in run 1: kept as history
    assert fiscal["status"] == catalog.STATUS_MISSING
    assert fiscal["last_scraped_utc"] == "2026-11-01T00:00:00Z"
    assert s2["missing_count"] == 1

    history = catalog.read_jsonl(ddir / catalog.HISTORY_FILE)
    assert [h["scrape_run_id"] for h in history] == [s1["scrape_run_id"], s2["scrape_run_id"]]
    assert len(catalog.load_runs(ddir)) == 2

    combined = json.loads((ddir / catalog.COMBINED_FILE).read_text(encoding="utf-8"))
    assert combined["latest_scrape_run_id"] == s2["scrape_run_id"]
    assert (edir / catalog.REVIEW_CSV_FILE).exists()
