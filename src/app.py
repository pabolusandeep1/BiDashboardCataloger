"""Iowa HHS Master Dashboard Navigator & Capability Hub (Streamlit UI).

Launch (port-forwarding ready):
    python src/app.py --host 0.0.0.0 --port 8501
    python -m src.app --port 8601

Loading or refreshing the page only reads local files in ``data/``. A live crawl runs only
when the user clicks **Scrap UI**.
"""
from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:  # `streamlit run src/app.py` puts only src/ on the path
    sys.path.insert(0, str(ROOT))

from src import catalog, update_pipeline, validate_catalog  # noqa: E402
from src.common import (  # noqa: E402
    ACCESS_SCOPES,
    NOT_DETECTED,
    data_dir,
    display_value,
    load_config,
)
from src.discover_dashboards import DiscoveryError  # noqa: E402

log = logging.getLogger("dashboard_hub.app")

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8501
GROUPS_FILE = "saved_groups.json"
PAGE_TYPES = ("Hub page", "Sub page")
LAST_N_PRESETS = ["All time", "1", "7", "14", "30", "90", "180", "365", "Custom"]


# =========================================================================== launcher
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Iowa HHS Master Dashboard Hub (Streamlit).")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Bind address (default {DEFAULT_HOST}).")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port (default {DEFAULT_PORT}).")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    return args


def build_streamlit_command(host: str, port: int) -> list[str]:
    return [
        sys.executable, "-m", "streamlit", "run", str(Path(__file__).resolve()),
        "--server.address", host,
        "--server.port", str(port),
        "--server.headless", "true",
        "--client.showErrorDetails", "none",   # never send stack traces to the browser
        "--client.toolbarMode", "viewer",
        "--browser.gatherUsageStats", "false",
        "--global.developmentMode", "false",
    ]


def launch(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    print(f"Starting Iowa HHS Dashboard Hub on http://{args.host}:{args.port} "
          f"(forward port {args.port} in VS Code to share).", flush=True)
    try:
        return subprocess.call(build_streamlit_command(args.host, args.port), cwd=str(ROOT))
    except KeyboardInterrupt:
        return 0


def _in_streamlit() -> bool:
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx
    except ImportError:
        return False
    return get_script_run_ctx(suppress_warning=True) is not None


# =========================================================================== data access (local only)
def _mtime(path: Path) -> float:
    return path.stat().st_mtime if path.exists() else 0.0


def _data_signature(ddir: Path) -> tuple:
    return tuple(_mtime(ddir / f) for f in (catalog.STATE_FILE, catalog.OVERRIDES_FILE, catalog.INTERNAL_CSV_FILE))


def load_view_data(ddir: Path) -> dict:
    """Everything the page needs, read from local files. Never scrapes."""
    state = catalog.load_state(ddir)
    return {
        "records": catalog.apply_overrides(state, ddir),
        "latest_run_id": state.get("latest_scrape_run_id"),
        "latest_scrape_utc": state.get("latest_scrape_utc"),
        "runs": catalog.load_runs(ddir),
    }


def load_groups(ddir: Path) -> list[dict]:
    path = ddir / GROUPS_FILE
    if not path.exists():
        return []
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_groups(ddir: Path, groups: list[dict]) -> None:
    ddir.mkdir(parents=True, exist_ok=True)
    with open(ddir / GROUPS_FILE, "w", encoding="utf-8") as fh:
        json.dump(groups, fh, indent=2, ensure_ascii=False)


# =========================================================================== UI helpers
def badge(rec: dict) -> str:
    if rec.get("is_new_in_latest_scrape"):
        return "🆕 New"
    if rec.get("updated_in_latest_scrape"):
        return "✏️ Updated"
    if rec.get("status") == catalog.STATUS_MISSING:
        return "⚠️ Not in latest scrape"
    if rec.get("status") == catalog.STATUS_OVERRIDE:
        return "🔒 Director entry"
    return "Seen before"


def is_embeddable(rec: dict) -> bool:
    return str(rec.get("embeddable", "")).startswith(("Yes", "Likely"))


def short_date(value: str) -> str:
    return value[:10] if isinstance(value, str) and value != NOT_DETECTED else NOT_DETECTED


def label_for(rec: dict) -> str:
    return f"{display_value(rec.get('title'))} — {display_value(rec.get('program'))} [{rec.get('resource_type', '')}]"


# =========================================================================== UI
def main_ui() -> None:  # noqa: C901 - a Streamlit page is naturally long
    import pandas as pd
    import streamlit as st
    import streamlit.components.v1 as components

    from src import vector_store

    st.set_page_config(page_title="Iowa HHS Master Dashboard Hub", page_icon="📊", layout="wide")
    ddir = data_dir()
    cfg = load_config()

    @st.cache_data(show_spinner=False)
    def cached_view_data(ddir_str: str, _sig: tuple) -> dict:
        return load_view_data(Path(ddir_str))

    @st.cache_resource(show_spinner=False)
    def cached_vectors(ddir_str: str, _sig: tuple, _records: list[dict]):
        return vector_store.VectorStore(Path(ddir_str)).ensure(_records)

    # ------------------------------------------------------------------ sidebar: Scrap UI
    with st.sidebar:
        st.markdown("## 🔄 Scrap UI")
        st.caption("Live crawling runs **only** when you click the button. Loading or refreshing "
                   "this page reads local data only.")
        with st.expander("Scrape options"):
            max_depth = st.number_input("Max crawl depth", 0, 4, int(cfg.get("max_depth", 2)))
            max_pages = st.number_input("Max pages", 5, 500, int(cfg.get("max_pages", 150)), step=5)
            render = st.checkbox("Render with Playwright (slower; inspects BI slicers/tabs)", value=False)
        scrape_clicked = st.button("🔄 Scrap UI", type="primary", width="stretch")

    if scrape_clicked:
        with st.status("Scraping Iowa HHS hubs and sub-dashboards…", expanded=True) as status:
            line = st.empty()
            try:
                result = update_pipeline.run_pipeline(
                    render=render, max_depth=int(max_depth), max_pages=int(max_pages),
                    progress=lambda msg: line.write(msg), ddir=ddir,
                )
                st.session_state["last_scrape"] = result
                status.update(label="Scrape complete", state="complete", expanded=False)
            except DiscoveryError as exc:
                log.warning("Scrape aborted: %s", exc)
                status.update(label="Scrape aborted — no seed page reachable; catalog unchanged.", state="error")
            except Exception:  # noqa: BLE001 - never leak stack traces to the browser
                log.exception("Scrape failed")
                status.update(label="Scrape failed. Details were logged on the server.", state="error")
        cached_view_data.clear()
        cached_vectors.clear()

    view = cached_view_data(str(ddir), _data_signature(ddir))
    records: list[dict] = view["records"]

    # ------------------------------------------------------------------ header
    st.title("📊 Iowa HHS Master Dashboard Hub")
    st.caption(
        f"Latest scrape: **{view['latest_scrape_utc'] or 'never'}** · run `{view['latest_run_id'] or '—'}` · "
        f"{len(records)} records (scraped history + director overrides) · data folder is local and gitignored"
    )
    last = st.session_state.get("last_scrape")
    if last and last.get("discovery"):
        d = last["discovery"]
        by_id = {r["id"]: r for r in records}
        new_titles = [display_value(by_id[i]["title"]) for i in d.get("new_ids", []) if i in by_id]
        st.success(f"Scrape `{d['scrape_run_id']}`: **{d['new_count']} new**, {d['updated_count']} updated, "
                   f"{d['missing_count']} not found this run · {d['pages_fetched']} pages fetched · "
                   f"validation: {last['validation']['error_count']} errors, "
                   f"{last['validation']['warning_count']} warnings")
        if new_titles:
            with st.expander(f"Newly discovered ({len(new_titles)})"):
                st.write(", ".join(sorted(new_titles)))

    if not records:
        st.info("No local catalog yet. Click **🔄 Scrap UI** in the sidebar to run the first crawl, or run "
                "`python -m src.update_pipeline`. You can also add internal-only entries in `data/overrides.yaml`.")
        return

    # ------------------------------------------------------------------ sidebar: filters
    with st.sidebar:
        st.markdown("## Filters")
        date_field = st.radio("Date applies to", ["first_seen_utc", "last_scraped_utc"], horizontal=True,
                              format_func=lambda f: "First seen" if f == "first_seen_utc" else "Last scraped")
        use_from = st.checkbox("Enable Date From", value=False)
        date_from = st.date_input("Date From", value=date.today() - timedelta(days=30), disabled=not use_from)
        preset = st.selectbox("Last N Days", LAST_N_PRESETS, index=0)
        last_n = None
        if preset == "Custom":
            last_n = int(st.number_input("Custom N days", min_value=1, max_value=3650, value=45))
        elif preset != "All time":
            last_n = int(preset)
        programs = st.multiselect("Program", catalog.distinct_values(records, "program"))
        scopes = st.multiselect("Access scope", list(ACCESS_SCOPES))
        geos = st.multiselect("Lowest geography", catalog.distinct_values(records, "lowest_geography"))
        rtypes = st.multiselect("Resource type", catalog.distinct_values(records, "resource_type"))
        new_only = st.toggle("New only (latest scrape)", value=False)
        include_missing = st.checkbox("Include items not found in latest scrape", value=True)
        keyword = st.text_input("Keyword search")
        semantic = st.text_input("Semantic search", placeholder="e.g. county-level child abuse trends")

    filtered = catalog.filter_records(
        records, date_field=date_field, date_from=date_from if use_from else None, last_n_days=last_n,
        programs=programs, access_scopes=scopes, geographies=geos, new_only=new_only,
        include_missing=include_missing, keyword=keyword,
    )
    if rtypes:
        filtered = [r for r in filtered if display_value(r.get("resource_type")) in rtypes]

    vstore = cached_vectors(str(ddir), _data_signature(ddir), records)
    scores: dict[str, float] = {}
    if semantic.strip():
        scores = dict(vstore.search(semantic, top_k=100))
        filtered = sorted((r for r in filtered if r["id"] in scores), key=lambda r: -scores[r["id"]])

    by_id = {r["id"]: r for r in records}
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Shown", len(filtered), f"of {len(records)}", delta_color="off")
    c2.metric("New in latest scrape", sum(1 for r in filtered if r.get("is_new_in_latest_scrape")))
    c3.metric("Dashboards", sum(1 for r in filtered if r.get("resource_type") not in PAGE_TYPES))
    c4.metric("Public", sum(1 for r in filtered if r.get("access_scope") == "Public"))
    c5.metric("Internal-Only", sum(1 for r in filtered if r.get("access_scope") == "Internal-Only"))

    tab_cat, tab_nav, tab_inspect, tab_group, tab_hist, tab_val = st.tabs(
        ["📋 Catalog", "🧭 Navigate", "🔍 Inspect", "🧩 Combine & Group", "🕓 History", "✅ Validation"])

    # ------------------------------------------------------------------ catalog
    with tab_cat:
        rows = []
        for r in filtered:
            row = {
                "Status": badge(r),
                "Title": display_value(r.get("title")),
                "Program": display_value(r.get("program")),
                "Scope": r.get("access_scope"),
                "Lowest geography": display_value(r.get("lowest_geography")),
                "Filters": display_value(r.get("filters_detected")),
                "Date info": display_value(r.get("date_info")),
                "Type": r.get("resource_type"),
                "Platform": display_value(r.get("platform")),
                "First seen": short_date(r.get("first_seen_utc")),
                "Last scraped": short_date(r.get("last_scraped_utc")),
                "Open": r.get("source_url") or None,
                "Found on": display_value(r.get("parent_title")),
                "Parent URL": r.get("parent_url") if r.get("parent_url") != NOT_DETECTED else None,
                "Depth": r.get("crawl_depth"),
                "HTTP": str(r.get("http_status")),
            }
            if scores:
                row = {"Match": round(scores.get(r["id"], 0.0), 3), **row}
            rows.append(row)
        df = pd.DataFrame(rows)
        st.dataframe(
            df, width="stretch", hide_index=True, height=520,
            column_config={
                "Open": st.column_config.LinkColumn("Open", display_text="Open ↗"),
                "Parent URL": st.column_config.LinkColumn("Parent", display_text="Parent ↗"),
            },
        )
        st.download_button("⬇️ Download filtered view (CSV)", df.to_csv(index=False).encode("utf-8-sig"),
                           "dashboard_hub_filtered.csv", "text/csv")
        st.caption(f"Fields shown as **{NOT_DETECTED}** could not be verified in fetched content or overrides.")

    # ------------------------------------------------------------------ navigate
    with tab_nav:
        st.caption("Hub pages → sub-pages → dashboards, as discovered (parent/child lineage from the crawl).")
        shown_ids = {r["id"] for r in filtered}
        url_to_rec = {r.get("source_url"): r for r in records if r.get("source_url")}
        children: dict[str, list[dict]] = defaultdict(list)
        for r in records:
            if r.get("parent_url") and r.get("parent_url") != NOT_DETECTED:
                children[r["parent_url"]].append(r)

        def subtree_has_match(rec: dict, seen: set) -> bool:
            if rec["id"] in shown_ids:
                return True
            if rec["id"] in seen:
                return False
            seen.add(rec["id"])
            return any(subtree_has_match(c, seen) for c in children.get(rec.get("source_url"), []))

        def node_line(rec: dict) -> str:
            icon = "📄" if rec.get("resource_type") in PAGE_TYPES else "📊"
            title = display_value(rec.get("title")).replace("[", "(").replace("]", ")")
            extra = [display_value(rec.get("program"))] if rec.get("program") != NOT_DETECTED else []
            if rec.get("lowest_geography") != NOT_DETECTED:
                extra.append(f"geo: {rec['lowest_geography']}")
            b = badge(rec)
            tag = "" if b == "Seen before" else f" · **{b}**"
            muted = "" if rec["id"] in shown_ids else " _(context only)_"
            meta = f" · {' · '.join(extra)}" if extra else ""
            return f"{icon} [{title}]({rec.get('source_url')}){meta}{tag}{muted}"

        def render_tree(rec: dict, depth: int, seen: set) -> list[str]:
            lines = ["  " * depth + "- " + node_line(rec)]
            seen.add(rec["id"])
            kids = sorted(children.get(rec.get("source_url"), []),
                          key=lambda c: (c.get("resource_type") in PAGE_TYPES, display_value(c.get("title"))))
            for kid in kids:
                if kid["id"] not in seen and subtree_has_match(kid, set()) and depth < 6:
                    lines.extend(render_tree(kid, depth + 1, seen))
            return lines

        hubs = [r for r in records if r.get("resource_type") == "Hub page"]
        placed: set = set()
        for hub in hubs:
            if not subtree_has_match(hub, set()):
                continue
            with st.expander(f"🏛️ {display_value(hub.get('title'))}", expanded=len(hubs) <= 3):
                st.markdown("\n".join(render_tree(hub, 0, placed)))
        orphans = [r for r in filtered if r["id"] not in placed]
        if orphans:
            with st.expander(f"Other items ({len(orphans)}) — internal entries or parents outside the hierarchy"):
                st.markdown("\n".join("- " + node_line(r) for r in orphans))
        del url_to_rec

    # ------------------------------------------------------------------ inspect
    with tab_inspect:
        if not filtered:
            st.info("No records match the current filters.")
        else:
            options = [r["id"] for r in filtered]
            rid = st.selectbox("Dashboard / page", options, format_func=lambda i: label_for(by_id[i]))
            rec = by_id[rid]
            left, right = st.columns([3, 2])
            with left:
                st.subheader(display_value(rec.get("title")))
                st.markdown(f"**Status:** {badge(rec)} · **Scope:** {rec.get('access_scope')} · "
                            f"**Type:** {rec.get('resource_type')} · **Platform:** {display_value(rec.get('platform'))}")
                if rec.get("source_url"):
                    st.link_button("Open dashboard directly ↗", rec["source_url"])
                evidence = rec.get("evidence") or {}
                sources = rec.get("field_sources") or {}
                detail = []
                for f in ("program", "division", "data_summary", "filters_detected", "lowest_geography",
                          "date_info", "sub_dashboards_detected", "embeddable", "http_status", "source_url",
                          "parent_url", "parent_title", "crawl_depth", "discovery_method", "first_seen_utc",
                          "last_scraped_utc", "scrape_run_id", "changed_fields", "also_found_on", "id"):
                    if f not in rec:
                        continue
                    src = sources.get(f)
                    detail.append({"Field": f, "Value": display_value(rec.get(f)),
                                   "Verified by": "Director override" if src == "override"
                                   else evidence.get(f, "—")})
                st.dataframe(pd.DataFrame(detail), hide_index=True, width="stretch")
                if rec.get("auto_values"):
                    st.caption("Automated values replaced by overrides: " +
                               "; ".join(f"{k} = {display_value(v)}" for k, v in rec["auto_values"].items()))
            with right:
                st.markdown("**Similar dashboards** (local embeddings)")
                sims = [(by_id[i], s) for i, s in vstore.similar_to(rid, top_k=6) if i in by_id]
                for other, s in sims:
                    st.markdown(f"- [{display_value(other.get('title'))}]({other.get('source_url')}) "
                                f"· {display_value(other.get('program'))} · sim {s:.2f}")
                if not sims:
                    st.caption("No similar records.")
            st.markdown("---")
            if rec.get("source_url") and is_embeddable(rec):
                if st.checkbox("Show embedded view", value=False, key=f"embed-{rid}"):
                    components.iframe(rec["source_url"], height=640, scrolling=True)
                    st.caption("If the frame stays blank, the target site blocks embedding — use the direct link.")
            elif rec.get("source_url"):
                st.warning(f"Embedding not available ({display_value(rec.get('embeddable'))}). "
                           "Use **Open dashboard directly ↗**.")

    # ------------------------------------------------------------------ combine & group
    with tab_group:
        st.markdown("#### Similarity / overlap suggestions")
        g1, g2 = st.columns([2, 1])
        threshold = g1.slider("Similarity threshold", 0.30, 0.95, 0.55, 0.05,
                              help="Pairs at or above this cosine similarity are grouped (connected components).")
        dash_only = g2.checkbox("Dashboards only", value=True)
        pool = [r["id"] for r in filtered if not dash_only or r.get("resource_type") not in PAGE_TYPES]
        groups = vstore.similarity_groups(threshold, ids=pool)
        if not groups:
            st.caption("No groups at this threshold. Lower it to see looser overlaps.")
        for i, grp in enumerate(groups[:40], 1):
            members = [by_id[m] for m in grp["ids"] if m in by_id]
            shared = []
            for f in ("program", "lowest_geography", "platform"):
                vals = {display_value(m.get(f)) for m in members}
                if len(vals) == 1 and NOT_DETECTED not in vals:
                    shared.append(f"{f}: {vals.pop()}")
            with st.expander(f"Group {i}: {len(members)} items · mean similarity {grp['mean_similarity']:.2f}"
                             + (f" · shared {', '.join(shared)}" if shared else "")):
                for m in members:
                    st.markdown(f"- [{display_value(m.get('title'))}]({m.get('source_url')}) · "
                                f"{display_value(m.get('program'))} · geo {display_value(m.get('lowest_geography'))}"
                                f" · found on {display_value(m.get('parent_title'))}")

        st.markdown("#### Group by attribute")
        attr = st.selectbox("Attribute", ["program", "lowest_geography", "platform", "parent_title",
                                          "division", "access_scope", "resource_type"])
        counts = Counter(display_value(r.get(attr)) for r in filtered)
        st.dataframe(pd.DataFrame(sorted(counts.items(), key=lambda kv: -kv[1]), columns=[attr, "count"]),
                     hide_index=True, width="stretch")

        st.markdown("#### Combined views (saved locally)")
        saved = load_groups(ddir)
        dash_ids = [r["id"] for r in filtered if r.get("resource_type") not in PAGE_TYPES]
        with st.form("new_group", clear_on_submit=True):
            name = st.text_input("Combined view name")
            picks = st.multiselect("Dashboards to combine", dash_ids, format_func=lambda i: label_for(by_id[i]))
            note = st.text_input("Rationale / note (optional)")
            if st.form_submit_button("Save combined view") and name.strip() and picks:
                saved.append({"name": name.strip(), "ids": picks, "note": note.strip()})
                save_groups(ddir, saved)
                st.success(f"Saved '{name.strip()}'.")
        if saved:
            names = [g["name"] for g in saved]
            chosen = st.selectbox("Open combined view", names)
            grp = next(g for g in saved if g["name"] == chosen)
            if grp.get("note"):
                st.caption(grp["note"])
            members = [by_id[i] for i in grp["ids"] if i in by_id]
            if members:
                tabs = st.tabs([display_value(m.get("title"))[:40] for m in members])
                for t, m in zip(tabs, members):
                    with t:
                        st.link_button("Open directly ↗", m.get("source_url") or "about:blank",
                                       disabled=not m.get("source_url"))
                        if m.get("source_url") and is_embeddable(m):
                            components.iframe(m["source_url"], height=560, scrolling=True)
                        else:
                            st.info(f"Embedding not available ({display_value(m.get('embeddable'))}).")
            if st.button("Delete this combined view"):
                save_groups(ddir, [g for g in saved if g["name"] != chosen])
                st.info("Deleted. Refresh to update the list.")

    # ------------------------------------------------------------------ history
    with tab_hist:
        runs = view["runs"]
        if runs:
            st.dataframe(pd.DataFrame([{
                "Run": r.get("scrape_run_id"), "Scraped (UTC)": r.get("scraped_utc"),
                "Pages": r.get("pages_fetched"), "New": r.get("new_count"), "Updated": r.get("updated_count"),
                "Not found": r.get("missing_count"), "Fetch errors": r.get("error_count"),
                "Rendered": r.get("rendered"),
            } for r in reversed(runs)]), hide_index=True, width="stretch")
        else:
            st.caption("No scrape runs recorded yet.")
        st.markdown("**Records first seen per day** (all records)")
        per_day = Counter(short_date(r.get("first_seen_utc")) for r in records)
        st.dataframe(pd.DataFrame(sorted(per_day.items(), reverse=True), columns=["First seen", "Records"]),
                     hide_index=True)

    # ------------------------------------------------------------------ validation
    with tab_val:
        if st.button("Re-run validation (local data only)"):
            validate_catalog.run_validation(ddir, records=records)
        report = validate_catalog.load_report(ddir)
        if not report:
            st.caption("No validation report yet (created by Scrap UI or the CLI pipeline).")
        else:
            v1, v2, v3, v4 = st.columns(4)
            v1.metric("Errors", report["error_count"])
            v2.metric("Warnings", report["warning_count"])
            v3.metric("Broken links", report["broken_link_count"])
            v4.metric("Validated", report["validated_utc"][:16].replace("T", " "))
            st.markdown("**Unverified (`Not detected`) field counts**")
            st.json(report.get("unverified_field_counts", {}))
            if report["errors"]:
                st.dataframe(pd.DataFrame(report["errors"]), hide_index=True, width="stretch")
            if report["warnings"]:
                st.dataframe(pd.DataFrame(report["warnings"]), hide_index=True, width="stretch")


def run_ui_safely() -> None:
    """Render the page; unexpected errors are logged server-side, never shown as tracebacks."""
    import streamlit as st
    from streamlit.runtime.scriptrunner_utils.exceptions import RerunException, StopException

    try:
        main_ui()
    except (RerunException, StopException):
        raise
    except Exception:  # noqa: BLE001
        log.exception("UI render failed")
        st.error("Something went wrong rendering the hub. Details were logged on the server.")


if __name__ == "__main__":
    if _in_streamlit():
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
        run_ui_safely()
    else:
        raise SystemExit(launch(sys.argv[1:]))
