"""Shared fixtures: an offline fake website and an isolated data directory."""
from __future__ import annotations

import pytest

from src.discover_dashboards import FetchResult

HUB = "https://hhs.iowa.gov/hub"
SUB = "https://hhs.iowa.gov/about/data-reports/asthma"
PBI_CHILD_CARE = "https://app.powerbigov.us/view?r=childcare"
PBI_FISCAL = "https://app.powerbigov.us/view?r=fiscal"
TABLEAU_ASTHMA = "https://data.idph.state.ia.us/t/X/views/Asthma/Asthma?:embed=y"
TABLEAU_NEW = "https://data.idph.state.ia.us/t/X/views/Copd/Copd?:embed=y"

HTML = "text/html; charset=utf-8"


def hub_html(include_fiscal: bool = True) -> str:
    fiscal = f"""
      <h2>Fiscal</h2>
      <iframe title="Fiscal" src="{PBI_FISCAL}"></iframe>""" if include_fiscal else ""
    return f"""<html><head><title>Agency Dashboards</title></head><body>
    <nav><a href="/somewhere-else">Menu link outside main</a></nav>
    <main>
      <h1>Agency Dashboards</h1>
      <h2>Child Care</h2>
      <p>Explore child care capacity. Filter by county and year. Last updated: March 3, 2026</p>
      <iframe title="Child Care Dashboard" src="{PBI_CHILD_CARE}"></iframe>
      {fiscal}
      <h2>More data</h2>
      <p><a href="/about/data-reports/asthma">Asthma data</a></p>
      <p><a href="https://www.youtube.com/watch?v=abc">Using the Tracking Portal (video)</a></p>
    </main></body></html>"""


def sub_html(include_new: bool = False) -> str:
    extra = f"""
      <h2>COPD Data Visualization</h2>
      <p>Rates in counties across Iowa.</p>
      <p><a href="{TABLEAU_NEW}">View data visualization</a></p>""" if include_new else ""
    return f"""<html><head>
    <meta property="og:title" content="Asthma Data">
    <meta property="og:updated_time" content="2026-02-02T16:21:04-0600">
    </head><body><main>
      <h2>Asthma Data Visualization</h2>
      <p>Annual measures are only available at the state level. County level data are in the 5-year view.</p>
      <p><a href="{TABLEAU_ASTHMA}">View data visualization</a></p>
      {extra}
    </main></body></html>"""


class FakeFetcher:
    """Serves canned pages; anything unknown returns 404. Counts every request."""

    def __init__(self, pages: dict[str, tuple[int, str]]):
        self.pages = pages
        self.requests: list[str] = []

    def fetch(self, url: str, want_body: bool = True) -> FetchResult:
        self.requests.append(url)
        if url in self.pages:
            status, body = self.pages[url]
            return FetchResult(url, url, status, {"Content-Type": HTML}, body if want_body else "")
        if "powerbigov" in url or "idph" in url:
            return FetchResult(url, url, 200, {"Content-Type": HTML}, "")
        return FetchResult(url, url, 404, {"Content-Type": HTML}, "")

    def close(self) -> None:  # pragma: no cover - parity with HttpFetcher
        pass


def site(version: int = 1) -> FakeFetcher:
    return FakeFetcher({
        HUB: (200, hub_html(include_fiscal=(version == 1))),
        SUB: (200, sub_html(include_new=(version == 2))),
    })


@pytest.fixture
def test_config() -> dict:
    return {
        "seeds": [HUB],
        "allowed_crawl_domains": ["hhs.iowa.gov"],
        "follow_path_prefixes": ["/about/data-reports"],
        "follow_keywords": ["dashboard"],
        "max_depth": 2,
        "max_pages": 20,
        "request_delay_seconds": 0,
        "respect_robots_txt": True,
        "user_agent": "test-agent",
        "check_dashboard_links": True,
        "bi_host_patterns": {"powerbigov.us": "Power BI", "data.idph.state.ia.us": "Tableau"},
        "bi_url_patterns": {"/views/[^/]+/[^/?]+": "Tableau"},
        "generic_anchor_texts": ["view data visualization"],
        "exclude_hosts": ["youtube.com"],
        "external_portal_keywords": ["tracking portal", "dashboard"],
        "program_heading_pages": [HUB],
        "program_vocabulary": ["Medicaid"],
    }


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    ddir, edir = tmp_path / "data", tmp_path / "exports"
    monkeypatch.setenv("DASHBOARD_HUB_DATA_DIR", str(ddir))
    monkeypatch.setenv("DASHBOARD_HUB_EXPORTS_DIR", str(edir))
    monkeypatch.setenv("DASHBOARD_HUB_EMBEDDER", "hash")
    return ddir, edir
