"""UI behaviour: no scraping on load/refresh, scraping only on the Scrap UI click, safe CLI flags."""
from __future__ import annotations

import pytest
from streamlit.testing.v1 import AppTest

from src import app, discover_dashboards, update_pipeline
from src.common import REPO_ROOT
from tests.conftest import site

APP_PATH = str(REPO_ROOT / "src" / "app.py")


@pytest.fixture
def seeded_data(test_config, dirs, monkeypatch):
    """Populate the isolated data dir with one offline scrape."""
    ddir, edir = dirs
    update_pipeline.run_pipeline(ddir=ddir, edir=edir, config=test_config, fetcher=site(1),
                                 sleep=lambda s: None)
    return ddir


@pytest.fixture
def scrape_spy(monkeypatch):
    """Record every attempt to scrape; any network-capable entry point counts."""
    calls = []

    def fake_pipeline(**kwargs):
        calls.append(kwargs)
        return {"discovery": None, "embeddings": {}, "validation": {"error_count": 0, "warning_count": 0}}

    def forbidden(*a, **k):
        calls.append("direct-crawl")
        raise AssertionError("crawler invoked outside Scrap UI")

    monkeypatch.setattr(update_pipeline, "run_pipeline", fake_pipeline)
    monkeypatch.setattr(discover_dashboards, "run_discovery", forbidden)
    monkeypatch.setattr(discover_dashboards.DashboardCrawler, "crawl", forbidden)
    monkeypatch.setattr(discover_dashboards.HttpFetcher, "fetch", forbidden)
    return calls


def test_no_auto_scrape_on_load_or_refresh(seeded_data, scrape_spy):
    at = AppTest.from_file(APP_PATH, default_timeout=60)
    at.run()
    assert not at.exception
    assert scrape_spy == []
    assert any("Iowa HHS Master Dashboard Hub" in t.value for t in at.title)
    assert len(at.dataframe) >= 1                     # stored records rendered from local data

    at.run()                                          # simulate a browser refresh / rerun
    assert scrape_spy == []


def test_empty_data_dir_loads_without_scraping(dirs, scrape_spy):
    at = AppTest.from_file(APP_PATH, default_timeout=60)
    at.run()
    assert not at.exception
    assert scrape_spy == []
    assert any("No local catalog yet" in i.value for i in at.info)


def test_scrap_ui_button_triggers_exactly_one_scrape(seeded_data, scrape_spy):
    at = AppTest.from_file(APP_PATH, default_timeout=60)
    at.run()
    buttons = [b for b in at.sidebar.button if "Scrap UI" in b.label]
    assert len(buttons) == 1
    buttons[0].click().run()
    assert not at.exception
    assert len(scrape_spy) == 1 and isinstance(scrape_spy[0], dict)

    at.run()                                          # rerun after the click must not scrape again
    assert len(scrape_spy) == 1


def test_cli_defaults_and_safe_streamlit_flags():
    args = app.parse_args([])
    assert (args.host, args.port) == ("0.0.0.0", 8501)
    args = app.parse_args(["--host", "127.0.0.1", "--port", "8600"])
    assert (args.host, args.port) == ("127.0.0.1", 8600)

    cmd = app.build_streamlit_command("0.0.0.0", 8600)
    joined = " ".join(cmd)
    assert "--server.address 0.0.0.0" in joined and "--server.port 8600" in joined
    assert "--client.showErrorDetails none" in joined
    with pytest.raises(SystemExit):
        app.parse_args(["--port", "70000"])
