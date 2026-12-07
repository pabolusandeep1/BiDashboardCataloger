"""Discover Iowa HHS dashboards, hub pages, sub-pages, and linked BI dashboards.

Grounding rules (enforced here):
  * Only configured seed URLs are used as starting points; every other URL comes from an
    ``href``/``src`` found in fetched (or Playwright-rendered) HTML.
  * Every field value is either copied from fetched content/metadata (with an ``evidence``
    snippet saying where) or set to ``"Not detected"``.

Run directly:  python -m src.discover_dashboards [--render] [--max-depth N] [--max-pages N]
(``python -m src.update_pipeline`` additionally refreshes embeddings and validates.)
"""
from __future__ import annotations

import argparse
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup, Tag

from . import catalog
from .common import (
    ACCESS_PUBLIC,
    NOT_DETECTED,
    REQUIRED_FIELDS,
    data_dir,
    exports_dir,
    load_config,
    stable_id,
    utc_now_iso,
)

log = logging.getLogger("dashboard_hub.discover")

DOC_EXTENSIONS = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".zip", ".ppt", ".pptx",
                  ".jpg", ".jpeg", ".png", ".gif", ".mp4", ".txt")
HEADING_TAGS = ("h1", "h2", "h3", "h4")
MAX_SUMMARY_CHARS = 400

ProgressFn = Callable[[str], None]


class DiscoveryError(RuntimeError):
    """Raised when a scrape cannot produce trustworthy results (e.g. no seed reachable)."""


# =========================================================================== fetching
@dataclass
class FetchResult:
    url: str
    final_url: str
    status: int | str
    headers: dict = field(default_factory=dict)
    text: str = ""
    error: str | None = None

    @property
    def ok(self) -> bool:
        return isinstance(self.status, int) and 200 <= self.status < 400

    @property
    def is_html(self) -> bool:
        ctype = {k.lower(): v for k, v in self.headers.items()}.get("content-type", "")
        return "html" in ctype.lower() or (not ctype and self.text.lstrip().startswith("<"))


class HttpFetcher:
    """Plain HTTP fetcher (requests)."""

    def __init__(self, user_agent: str, timeout: float = 20):
        import requests

        self._requests = requests
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": user_agent, "Accept-Language": "en-US,en"})
        self.timeout = timeout
        self._use_os_trust_store()

    def _use_os_trust_store(self) -> None:
        """Verify TLS with the OS certificate store when ``truststore`` is installed.

        Some state servers omit intermediate certificates; browsers and the OS store recover
        the chain, certifi does not. Verification stays ON either way.
        """
        try:
            import ssl

            import truststore
            from requests.adapters import HTTPAdapter
        except ImportError:
            return

        class _OSTrustAdapter(HTTPAdapter):
            def init_poolmanager(self, *args, **kwargs):
                kwargs["ssl_context"] = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                return super().init_poolmanager(*args, **kwargs)

        self.session.mount("https://", _OSTrustAdapter())

    def fetch(self, url: str, want_body: bool = True) -> FetchResult:
        try:
            resp = self.session.get(url, timeout=self.timeout, allow_redirects=True, stream=not want_body)
            headers = dict(resp.headers)
            text = resp.text if want_body else ""
            resp.close()
            return FetchResult(url, resp.url, resp.status_code, headers, text)
        except self._requests.exceptions.SSLError as exc:
            return FetchResult(url, url, "Error: SSLError (TLS certificate verification failed)", error=str(exc))
        except self._requests.RequestException as exc:
            return FetchResult(url, url, f"Error: {type(exc).__name__}", error=str(exc))

    def close(self) -> None:
        self.session.close()


class PlaywrightRenderer:
    """Optional headless-browser rendering for JS-built pages and BI dashboard inspection."""

    # Best-effort selectors for visible Power BI slicer titles and report page tabs.
    SLICER_SELECTORS = (".slicer-header-text", ".slicerHeader .headerText", "[class*='slicer'] h3")
    TAB_SELECTORS = ("[role='tab']", ".sectionItem .textLabel")

    def __init__(self, user_agent: str, timeout: float = 30):
        from playwright.sync_api import sync_playwright  # optional dependency

        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True)
        self._context = self._browser.new_context(user_agent=user_agent)
        self.timeout_ms = int(timeout * 1000)

    def fetch(self, url: str, want_body: bool = True) -> FetchResult:
        page = self._context.new_page()
        try:
            resp = page.goto(url, wait_until="networkidle", timeout=self.timeout_ms)
            status = resp.status if resp else "Error: no response"
            headers = resp.headers if resp else {}
            return FetchResult(url, page.url, status, dict(headers), page.content() if want_body else "")
        except Exception as exc:  # noqa: BLE001 - playwright raises many types
            return FetchResult(url, url, f"Error: {type(exc).__name__}", error=str(exc))
        finally:
            page.close()

    def inspect_dashboard(self, url: str, settle_seconds: float = 8) -> dict:
        """Return visible slicer titles, report tab names, and visible text of a BI dashboard."""
        page = self._context.new_page()
        try:
            page.goto(url, wait_until="networkidle", timeout=self.timeout_ms)
            page.wait_for_timeout(int(settle_seconds * 1000))

            def texts(selectors: tuple[str, ...]) -> list[str]:
                found: list[str] = []
                for sel in selectors:
                    for el in page.query_selector_all(sel):
                        txt = (el.inner_text() or el.get_attribute("aria-label") or "").strip()
                        if txt and txt not in found and len(txt) <= 80:
                            found.append(txt)
                return found

            return {
                "slicers": texts(self.SLICER_SELECTORS),
                "tabs": texts(self.TAB_SELECTORS),
                "text": (page.inner_text("body") or "")[:5000],
            }
        except Exception as exc:  # noqa: BLE001
            log.warning("Dashboard render failed for %s: %s", url, exc)
            return {}
        finally:
            page.close()

    def close(self) -> None:
        try:
            self._context.close()
            self._browser.close()
        finally:
            self._pw.stop()


# =========================================================================== URL helpers
def normalize_url(href: str | None, base: str) -> str | None:
    """Resolve an href found in content to an absolute http(s) URL (fragment removed).

    Outlook SafeLinks wrappers are unwrapped to the ``url`` parameter they carry.
    """
    if not href:
        return None
    href = href.strip()
    if href.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
        return None
    absolute = urljoin(base, href)
    parsed = urlparse(absolute)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    if parsed.netloc.lower().endswith("safelinks.protection.outlook.com"):
        inner = parse_qs(parsed.query).get("url")
        if inner:
            return normalize_url(inner[0], base)
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path or "/",
                       parsed.params, parsed.query, ""))


def host_matches(url: str, domains: list[str]) -> bool:
    host = urlparse(url).netloc.lower().split(":")[0]
    return any(host == d or host.endswith("." + d) for d in domains)


def platform_for(url: str, patterns: dict[str, str], url_patterns: dict[str, str] | None = None) -> str | None:
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    for pattern, name in patterns.items():
        if pattern.lower() in host:
            return name
    for regex, name in (url_patterns or {}).items():
        if re.search(regex, parsed.path):
            return name
    return None


def is_document(url: str) -> bool:
    path = urlparse(url).path.lower()
    return path.endswith(DOC_EXTENSIONS) or "/media/" in path and path.endswith("/download")


def frame_policy(headers: dict) -> str:
    """Describe whether response headers allow third-party iframing."""
    lower = {k.lower(): v for k, v in (headers or {}).items()}
    xfo = lower.get("x-frame-options", "").strip()
    csp = lower.get("content-security-policy", "")
    fa = re.search(r"frame-ancestors\s+([^;]+)", csp, re.I)
    if xfo and xfo.upper() in ("DENY", "SAMEORIGIN"):
        return f"No (X-Frame-Options: {xfo})"
    if fa and "*" not in fa.group(1):
        return f"No (CSP frame-ancestors: {fa.group(1).strip()})"
    if fa:
        return "Yes (CSP frame-ancestors allows *)"
    if headers:
        return "Likely (no frame-blocking headers)"
    return NOT_DETECTED


# =========================================================================== text extraction
def clean_text(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def excerpt(text: str, limit: int = MAX_SUMMARY_CHARS) -> str:
    text = clean_text(text)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def heading_level(tag: Tag) -> int:
    return int(tag.name[1]) if tag.name in HEADING_TAGS else 99


def nearest_heading(el: Tag, levels: tuple[str, ...] = ("h2", "h3", "h4")) -> Tag | None:
    return el.find_previous(list(levels))


def section_text(heading: Tag | None, limit: int = 2500) -> str:
    """Text following ``heading`` up to the next heading of the same or higher level."""
    if heading is None:
        return ""
    level = heading_level(heading)
    parts: list[str] = []
    total = 0
    for el in heading.next_elements:
        if heading in el.parents:  # skip the heading's own text
            continue
        if isinstance(el, Tag):
            if el.name in HEADING_TAGS and heading_level(el) <= level:
                break
            if el.name in ("script", "style", "noscript"):
                continue
            continue
        if el.parent is not None and getattr(el.parent, "name", "") in ("script", "style"):
            continue
        chunk = clean_text(str(el))
        if chunk and chunk.lower() != "back to top":
            parts.append(chunk)
            total += len(chunk)
            if total >= limit:
                break
    return clean_text(" ".join(parts))


def block_text(el: Tag) -> str:
    block = el.find_parent(["li", "p", "td", "dd", "figcaption"]) or el.parent
    return clean_text(block.get_text(" ")) if block else ""


def page_meta(soup: BeautifulSoup) -> dict:
    def meta(*keys: str) -> str | None:
        for key in keys:
            tag = soup.find("meta", attrs={"property": key}) or soup.find("meta", attrs={"name": key})
            if tag and tag.get("content"):
                return clean_text(tag["content"])
        return None

    h1 = soup.find("h1")
    title_tag = soup.title.string if soup.title and soup.title.string else None
    return {
        "title": meta("og:title") or (clean_text(h1.get_text(" ")) if h1 else None) or clean_text(title_tag) or None,
        "description": meta("og:description", "description"),
        "modified": meta("og:updated_time", "article:modified_time", "dcterms.modified", "last-modified"),
        "modified_key": next((k for k in ("og:updated_time", "article:modified_time", "dcterms.modified")
                              if meta(k)), None),
    }


# --- field detectors: each returns (value, evidence) or (NOT_DETECTED, None) ------------
GEO_LEVELS: list[tuple[str, str]] = [  # finest first
    ("Address", r"(?:street\s+)?address(?:es)?"),
    ("Facility", r"facilit(?:y|ies)|provider\s+location"),
    ("Census Block", r"census\s+blocks?(?:\s+groups?)?"),
    ("Census Tract", r"census\s+tracts?"),
    ("ZIP Code", r"zip(?:\s*codes?)?|zcta"),
    ("City", r"cit(?:y|ies)"),
    ("School District", r"school\s+districts?"),
    ("County", r"count(?:y|ies)"),
    ("Region", r"regions?|service\s+areas?|hhs\s+districts?"),
    ("State", r"statewide|state"),
]
_GEO_ONLY = r"\bonly\s+(?:be\s+)?(?:available|reported|shown|provided)\s+(?:at|for|by)\s+(?:the\s+)?({g})(?:[- ]level)?\b"
_NEGATION = re.compile(r"\b(?:not|no|unavailable|suppressed|cannot)\b|n't\b", re.I)
_GEO_CONTEXT = r"(?:\b(?:by|per|for\s+each|each|at\s+the|across|within|among|in)\s+(?:the\s+|a\s+|iowa\s+)?(?:{g})\b|\b(?:{g})[- ]level\b|\b(?:{g})\s+(?:map|maps|filter|breakdown|data|rates?)\b)"


def detect_geography(text: str, labels: list[str] | None = None) -> tuple[str, str | None]:
    """Finest geography explicitly referenced in ``text`` (contextual) or exact slicer ``labels``.

    An explicit restriction ("only available at the state level") wins; sentences that negate
    availability ("not available by county") are ignored.
    """
    for level, pattern in GEO_LEVELS:
        for label in labels or []:
            if re.fullmatch(rf"(?:{pattern})", label.strip(), re.I):
                return level, f"Rendered dashboard slicer label: '{label}'"
    text = text or ""
    for level, pattern in GEO_LEVELS:
        m = re.search(_GEO_ONLY.format(g=pattern), text, re.I)
        if m:
            return level, f"Text (explicit restriction): '…{_snippet(text, m)}…'"
    sentences = [s for s in re.split(r"(?<=[.!?])\s+", text) if not _NEGATION.search(s)]
    for level, pattern in GEO_LEVELS:
        regex = _GEO_CONTEXT.format(g=pattern)
        if level == "State":
            regex = r"\bstatewide\b|" + regex
        for sentence in sentences:
            m = re.search(regex, sentence, re.I)
            if m:
                return level, f"Text: '…{_snippet(sentence, m)}…'"
    return NOT_DETECTED, None


_FILTER_RE = re.compile(
    r"\b(?:filter(?:ed)?|sort(?:ed)?|view(?:ed)?|select(?:ed)?|explore[sd]?|broken\s+down|"
    r"disaggregated|stratified)\s+(?:the\s+)?(?:data\s+|results\s+|information\s+|reports?\s+)?by\s+"
    r"([^.;:!?\n]{3,160})",
    re.I,
)
_FILTER_LABEL_RE = re.compile(
    r"\b(?:filters?\s*(?:include|available|options)?\s*:|(?:advanced\s+|filter\s+)?options\s+include)"
    r"\s*([^.\n]{3,160})",
    re.I,
)


def detect_filters(text: str, slicers: list[str] | None = None) -> tuple[list[str] | str, str | None]:
    if slicers:
        return list(slicers), "Rendered dashboard slicer titles"
    for regex in (_FILTER_LABEL_RE, _FILTER_RE):
        m = regex.search(text or "")
        if m:
            items = [clean_text(p).strip(" ,") for p in re.split(r",|\band\b|\bor\b|/", m.group(1))]
            items = [i for i in items if 1 < len(i) <= 40]
            if items:
                return items, f"Text: '…{_snippet(text, m)}…'"
    return NOT_DETECTED, None


_MONTHS = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_DATE_VALUE = (rf"(?:{_MONTHS}\s+\d{{1,2}},?\s+\d{{4}}|{_MONTHS}\s+\d{{4}}|\d{{1,2}}/\d{{1,2}}/\d{{2,4}}|"
               rf"\d{{4}}-\d{{2}}-\d{{2}})")
_DATE_RE = re.compile(
    rf"\b(last\s+updated|updated|data\s+as\s+of|as\s+of|published|refreshed|data\s+through|"
    rf"current\s+through|posted)\s*:?\s*(?:on\s+)?({_DATE_VALUE})",
    re.I,
)


def detect_date(text: str) -> tuple[str, str | None]:
    m = _DATE_RE.search(text or "")
    if m:
        return f"{clean_text(m.group(1)).capitalize()}: {clean_text(m.group(2))}", f"Text: '…{_snippet(text, m)}…'"
    return NOT_DETECTED, None


_DIVISION_RE = re.compile(r"\b(Division\s+of\s+[A-Z][A-Za-z&,'\- ]{2,60}?)(?=[.;:)\n]|\s{2}|$|\s+(?:at|in|is|and|for|to)\b)")


def detect_division(text: str) -> tuple[str, str | None]:
    m = _DIVISION_RE.search(text or "")
    if m:
        return clean_text(m.group(1)), f"Text: '…{_snippet(text, m)}…'"
    return NOT_DETECTED, None


def detect_program(candidates: list[tuple[str, str]], vocabulary: list[str]) -> tuple[str, str | None]:
    """First vocabulary phrase found verbatim (word-bounded) in the candidate texts, in priority order."""
    vocab = sorted({v for v in vocabulary if v}, key=len, reverse=True)
    for source, text in candidates:
        for term in vocab:
            if re.search(rf"(?<![A-Za-z]){re.escape(term)}(?![A-Za-z])", text or "", re.I):
                return term, f"Phrase '{term}' found in {source}"
    return NOT_DETECTED, None


def _snippet(text: str, m: re.Match, pad: int = 60) -> str:
    return clean_text(text[max(0, m.start() - pad): m.end() + pad])


# =========================================================================== crawler
@dataclass
class CrawlResult:
    records: list[dict]
    pages_fetched: int
    seed_status: dict
    errors: list[str]


class DashboardCrawler:
    def __init__(self, config: dict, fetcher: Any, renderer: PlaywrightRenderer | None = None,
                 progress: ProgressFn | None = None, sleep: Callable[[float], None] = time.sleep):
        self.cfg = config
        self.fetcher = fetcher
        self.renderer = renderer
        self.progress = progress or (lambda msg: log.info(msg))
        self.sleep = sleep
        self.allowed = [d.lower() for d in config.get("allowed_crawl_domains", [])]
        self.bi_patterns: dict[str, str] = config.get("bi_host_patterns", {}) or {}
        self.bi_url_patterns: dict[str, str] = config.get("bi_url_patterns", {}) or {}
        self.exclude_hosts = [h.lower() for h in config.get("exclude_hosts", [])]
        self.generic_anchors = {t.lower() for t in config.get("generic_anchor_texts", [])}
        self.heading_pages = {normalize_url(u, u) for u in config.get("program_heading_pages", [])}
        self._robots: dict[str, RobotFileParser | None] = {}
        self._items: dict[str, dict] = {}   # id -> record (with private _ctx)
        self._order: list[str] = []
        self.errors: list[str] = []

    # ----------------------------------------------------------------- robots
    def _allowed_by_robots(self, url: str) -> bool:
        if not self.cfg.get("respect_robots_txt", True):
            return True
        parsed = urlparse(url)
        key = f"{parsed.scheme}://{parsed.netloc}"
        if key not in self._robots:
            res = self.fetcher.fetch(key + "/robots.txt")
            if res.ok and res.text:
                rp = RobotFileParser()
                rp.parse(res.text.splitlines())
                self._robots[key] = rp
            else:
                self._robots[key] = None
        rp = self._robots[key]
        return True if rp is None else rp.can_fetch(self.cfg.get("user_agent", "*"), url)

    # ----------------------------------------------------------------- link policy
    def _should_follow(self, url: str, anchor: str) -> bool:
        if not host_matches(url, self.allowed) or is_document(url):
            return False
        path = urlparse(url).path
        if any(path.startswith(p) for p in self.cfg.get("follow_path_prefixes", [])):
            return True
        haystack = f"{url} {anchor}".lower()
        return any(k.lower() in haystack for k in self.cfg.get("follow_keywords", []))

    # ----------------------------------------------------------------- records
    def _add(self, rec: dict) -> None:
        rid = rec["id"]
        if rid in self._items:
            existing = self._items[rid]
            if rec["parent_url"] != existing["parent_url"] and rec["parent_url"] not in existing["also_found_on"]:
                existing["also_found_on"].append(rec["parent_url"])
            if rec["discovery_method"] == "iframe_embed":
                existing["embeddable"] = rec["embeddable"]
            return
        self._items[rid] = rec
        self._order.append(rid)

    def _base_record(self, *, url: str, parent_url: str, depth: int, method: str,
                     resource_type: str, platform: str | None) -> dict:
        rec: dict[str, Any] = {f: NOT_DETECTED for f in REQUIRED_FIELDS}
        rec.update(
            {
                "id": stable_id(url, prefix="pub-"),
                "access_scope": ACCESS_PUBLIC,
                "source_url": url,
                "parent_url": parent_url,
                "crawl_depth": depth,
                "discovery_method": method,
                "http_status": "Not checked",
                "is_new_in_latest_scrape": False,
                "resource_type": resource_type,
                "platform": platform or NOT_DETECTED,
                "embeddable": NOT_DETECTED,
                "also_found_on": [],
                "parent_title": NOT_DETECTED,
                "evidence": {},
                "field_sources": {},
                "auto_values": {},
                "_ctx": {},
            }
        )
        return rec

    def _set(self, rec: dict, field_name: str, value: Any, evidence: str | None) -> None:
        rec[field_name] = value
        if evidence and value != NOT_DETECTED:
            rec["evidence"][field_name] = evidence
            rec["field_sources"][field_name] = "scraped"

    # ----------------------------------------------------------------- page processing
    def _process_page(self, url: str, res: FetchResult, depth: int, parent: str | None,
                      queue: deque, queued: set) -> None:
        soup = BeautifulSoup(res.text, "html.parser")
        meta = page_meta(soup)
        page_url = normalize_url(res.final_url, res.final_url) or url
        main = soup.find("main") or soup.body or soup

        page_rec = self._base_record(
            url=page_url, parent_url=parent or NOT_DETECTED, depth=depth,
            method="seed_page" if depth == 0 else "crawled_link",
            resource_type="Hub page" if depth == 0 else "Sub page",
            platform="Iowa HHS website" if host_matches(page_url, self.allowed) else None,
        )
        page_rec["http_status"] = res.status
        page_rec["embeddable"] = frame_policy(res.headers)
        if meta["title"]:
            self._set(page_rec, "title", meta["title"], "Page <meta og:title>/<h1>/<title>")
        if meta["description"]:
            self._set(page_rec, "data_summary", excerpt(meta["description"]), "Page meta description")
        if meta["modified"]:
            self._set(page_rec, "date_info", f"Page metadata updated: {meta['modified']}",
                      f"<meta {meta['modified_key'] or 'modified'}>")
        main_text = clean_text(main.get_text(" "))[:6000]
        if depth > 0:  # sub-pages often describe the data they present
            for fname, detector in (("filters_detected", detect_filters), ("lowest_geography", detect_geography),
                                    ("division", detect_division)):
                value, ev = detector(main_text)
                self._set(page_rec, fname, value, ev and f"Page {ev}")
        page_rec["_ctx"] = {"title": meta["title"] or "", "section": "", "block": "", "parent_title": "",
                            "full": main_text}
        self._add(page_rec)
        page_title = meta["title"] or NOT_DETECTED
        page_date = page_rec["date_info"] if meta["modified"] else None

        # ---- embedded dashboards
        for el in main.find_all(["iframe", "embed", "object", "tableau-viz"]):
            src = normalize_url(el.get("src") or el.get("data"), page_url)
            if not src:
                continue
            platform = platform_for(src, self.bi_patterns, self.bi_url_patterns)
            if not platform or host_matches(src, self.exclude_hosts):
                continue
            rec = self._base_record(url=src, parent_url=page_url, depth=depth + 1,
                                    method="iframe_embed", resource_type="Embedded dashboard",
                                    platform=platform)
            rec["embeddable"] = "Yes (embedded on parent page)"
            heading = nearest_heading(el)
            heading_txt = clean_text(heading.get_text(" ")) if heading else ""
            title_attr = clean_text(el.get("title") or el.get("aria-label") or "")
            if title_attr:
                self._set(rec, "title", title_attr, "iframe title/aria-label attribute")
            elif heading_txt:
                self._set(rec, "title", heading_txt, "Nearest section heading on parent page")
            sect = section_text(heading)
            self._fill_context(rec, title_attr or heading_txt, heading_txt, sect, sect, page_title, page_date)
            self._add(rec)

        # ---- links
        for a in main.find_all("a", href=True):
            href = normalize_url(a["href"], page_url)
            if not href or href == page_url:
                continue
            anchor = clean_text(a.get_text(" ")) or clean_text(a.get("title") or a.get("aria-label") or "")
            if host_matches(href, self.exclude_hosts):
                continue
            platform = platform_for(href, self.bi_patterns, self.bi_url_patterns)
            if platform:
                self._add_link_item(a, href, anchor, page_url, depth, "bi_link", "Linked dashboard",
                                    platform, page_title, page_date)
                continue
            if host_matches(href, self.allowed):
                if depth + 1 <= self.max_depth and href not in queued and self._should_follow(href, anchor):
                    queued.add(href)
                    queue.append((href, depth + 1, page_url))
                continue
            kws = [k.lower() for k in self.cfg.get("external_portal_keywords", [])]
            if any(k in anchor.lower() for k in kws):
                self._add_link_item(a, href, anchor, page_url, depth, "external_portal_link",
                                    "External data portal", None, page_title, page_date)

    def _add_link_item(self, a: Tag, href: str, anchor: str, page_url: str, depth: int, method: str,
                       rtype: str, platform: str | None, page_title: str, page_date: str | None) -> None:
        rec = self._base_record(url=href, parent_url=page_url, depth=depth + 1, method=method,
                                resource_type=rtype, platform=platform)
        heading = nearest_heading(a)
        heading_txt = clean_text(heading.get_text(" ")) if heading else ""
        title = anchor.rstrip(" :").strip()
        if title and title.lower() not in self.generic_anchors:
            self._set(rec, "title", title, "Link anchor text on parent page")
        elif heading_txt:
            title = heading_txt
            self._set(rec, "title", title, f"Nearest section heading (anchor text was '{anchor}')")
        blk = block_text(a)
        remainder = clean_text(blk.replace(anchor, " ", 1)) if anchor else blk
        if len(remainder) >= 15:
            summary_text, detect_text = remainder, blk
        else:  # link stands alone: use the text of the section it sits in
            detect_text = section_text(heading)
            summary_text = clean_text(detect_text.replace(anchor, " ", 1)) if anchor else detect_text
        self._fill_context(rec, title, heading_txt, summary_text, detect_text, page_title, page_date)
        self._add(rec)

    def _fill_context(self, rec: dict, title: str, heading: str, summary_text: str, detect_text: str,
                      page_title: str, page_date: str | None) -> None:
        rec["parent_title"] = page_title
        if summary_text:
            self._set(rec, "data_summary", excerpt(summary_text), "Text next to the dashboard on parent page")
        filters, ev = detect_filters(detect_text)
        self._set(rec, "filters_detected", filters, ev)
        geo, ev = detect_geography(detect_text)
        self._set(rec, "lowest_geography", geo, ev)
        date_info, ev = detect_date(detect_text)
        if date_info != NOT_DETECTED:
            self._set(rec, "date_info", date_info, ev)
        elif page_date:
            self._set(rec, "date_info", page_date.replace("Page metadata", "Parent page metadata"),
                      "Parent page <meta> modified time (page-level, not dashboard refresh date)")
        division, ev = detect_division(detect_text)
        self._set(rec, "division", division, ev)
        rec["_ctx"] = {"title": title, "section": heading, "block": detect_text,
                       "parent_title": page_title, "full": ""}

    # ----------------------------------------------------------------- post-processing
    def _assign_programs(self) -> None:
        vocab = list(self.cfg.get("program_vocabulary", []))
        heading_programs: dict[str, str] = {}
        for rec in self._items.values():
            if rec["discovery_method"] == "iframe_embed" and rec["parent_url"] in self.heading_pages:
                heading = rec["_ctx"].get("section")
                if heading:
                    heading_programs[rec["id"]] = heading
                    vocab.append(heading)
        for rec in self._items.values():
            if rec["id"] in heading_programs:
                self._set(rec, "program", heading_programs[rec["id"]],
                          "Program section heading on agency dashboard hub page")
                continue
            ctx = rec["_ctx"]
            program, ev = detect_program(
                [("title", ctx.get("title", "")), ("section heading", ctx.get("section", "")),
                 ("surrounding text", ctx.get("block", "")), ("parent page title", ctx.get("parent_title", ""))],
                vocab,
            )
            self._set(rec, "program", program, ev)

    def _check_links(self) -> None:
        if not self.cfg.get("check_dashboard_links", True):
            return
        limit = int(self.cfg.get("max_dashboard_link_checks", 120))
        checked = 0
        for rec in self._items.values():
            if rec["resource_type"] in ("Hub page", "Sub page") or checked >= limit:
                continue
            res = self.fetcher.fetch(rec["source_url"], want_body=False)
            checked += 1
            rec["http_status"] = res.status
            if rec["discovery_method"] != "iframe_embed":
                rec["embeddable"] = frame_policy(res.headers) if res.ok else NOT_DETECTED
            self.sleep(float(self.cfg.get("request_delay_seconds", 0.5)) / 2)

    def _inspect_rendered_dashboards(self, limit: int = 25) -> None:
        if self.renderer is None:
            return
        done = 0
        for rec in self._items.values():
            if rec["platform"] in (NOT_DETECTED, "Iowa HHS website") or done >= limit:
                continue
            self.progress(f"Rendering dashboard: {rec['title']}")
            info = self.renderer.inspect_dashboard(rec["source_url"])
            done += 1
            if not info:
                continue
            if info.get("slicers"):
                self._set(rec, "filters_detected", info["slicers"], "Rendered dashboard slicer titles")
                if rec["lowest_geography"] == NOT_DETECTED:
                    geo, ev = detect_geography("", info["slicers"])
                    self._set(rec, "lowest_geography", geo, ev)
            if info.get("tabs"):
                rec["sub_dashboards_detected"] = info["tabs"]
                rec["evidence"]["sub_dashboards_detected"] = "Rendered dashboard page tabs"
            if rec["date_info"] == NOT_DETECTED or rec["date_info"].startswith("Parent page"):
                date_info, ev = detect_date(info.get("text", ""))
                if date_info != NOT_DETECTED:
                    self._set(rec, "date_info", date_info, "Rendered dashboard " + (ev or ""))

    # ----------------------------------------------------------------- main loop
    def crawl(self, max_depth: int | None = None, max_pages: int | None = None) -> CrawlResult:
        self.max_depth = int(max_depth if max_depth is not None else self.cfg.get("max_depth", 2))
        max_pages = int(max_pages if max_pages is not None else self.cfg.get("max_pages", 60))
        delay = float(self.cfg.get("request_delay_seconds", 0.5))
        queue: deque = deque()
        queued: set[str] = set()
        seed_status: dict[str, Any] = {}
        for seed in self.cfg.get("seeds", []):
            norm = normalize_url(seed, seed)
            if norm and norm not in queued:
                queued.add(norm)
                queue.append((norm, 0, None))

        pages = 0
        fetch_page = self.renderer.fetch if self.renderer else self.fetcher.fetch
        while queue and pages < max_pages:
            url, depth, parent = queue.popleft()
            if not self._allowed_by_robots(url):
                self.errors.append(f"Skipped by robots.txt: {url}")
                if depth == 0:
                    seed_status[url] = "Blocked by robots.txt"
                continue
            self.progress(f"[{pages + 1}/{max_pages}] depth {depth}: {url}")
            res = fetch_page(url)
            pages += 1
            if depth == 0:
                seed_status[url] = res.status
            if not res.ok:
                self.errors.append(f"{url} -> {res.status} {res.error or ''}".strip())
                if depth > 0:  # keep broken sub-pages visible for review
                    rec = self._base_record(url=url, parent_url=parent or NOT_DETECTED, depth=depth,
                                            method="crawled_link", resource_type="Sub page",
                                            platform="Iowa HHS website")
                    rec["http_status"] = res.status
                    self._add(rec)
                continue
            if not res.is_html:
                continue
            self._process_page(url, res, depth, parent, queue, queued)
            self.sleep(delay)

        self._assign_programs()
        self.progress("Checking dashboard link status…")
        self._check_links()
        self._inspect_rendered_dashboards()
        records = []
        for rid in self._order:
            rec = self._items[rid]
            rec.pop("_ctx", None)
            records.append(rec)
        return CrawlResult(records, pages, seed_status, self.errors)


# =========================================================================== orchestration
def new_run_id(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return "run-" + now.strftime("%Y%m%dT%H%M%S%fZ")


def run_discovery(
    config: dict | None = None,
    *,
    ddir: Path | None = None,
    edir: Path | None = None,
    fetcher: Any = None,
    render: bool = False,
    max_depth: int | None = None,
    max_pages: int | None = None,
    progress: ProgressFn | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Crawl, merge into history, apply overrides, write combined catalog + review CSV."""
    cfg = config or load_config()
    ddir = ddir or data_dir()
    edir = edir or exports_dir()
    own_fetcher = fetcher is None
    fetcher = fetcher or HttpFetcher(cfg.get("user_agent", "IowaHHSDashboardHub/1.0"),
                                     float(cfg.get("timeout_seconds", 20)))
    renderer = None
    if render:
        try:
            renderer = PlaywrightRenderer(cfg.get("user_agent", "IowaHHSDashboardHub/1.0"))
        except Exception as exc:  # noqa: BLE001
            log.warning("Playwright unavailable (%s); continuing with plain HTML.", exc)
            if progress:
                progress("Playwright rendering unavailable; using plain HTML fetch.")
    try:
        result = DashboardCrawler(cfg, fetcher, renderer, progress, sleep).crawl(max_depth, max_pages)
    finally:
        if renderer:
            renderer.close()
        if own_fetcher:
            fetcher.close()

    if not any(isinstance(s, int) and 200 <= s < 400 for s in result.seed_status.values()):
        raise DiscoveryError(f"No seed page could be fetched; catalog left unchanged. Seeds: {result.seed_status}")

    now = utc_now_iso()
    run_id = new_run_id()
    summary = catalog.record_scrape(
        result.records, run_id, now,
        {"pages_fetched": result.pages_fetched, "seed_status": result.seed_status,
         "error_count": len(result.errors), "errors": result.errors[:50],
         "rendered": renderer is not None},
        ddir,
    )
    state = catalog.load_state(ddir)
    combined = catalog.apply_overrides(state, ddir)
    summary["combined_path"] = str(catalog.write_combined(combined, state, ddir))
    summary["review_csv_path"] = str(catalog.export_review_csv(combined, edir))
    summary["combined_count"] = len(combined)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Discover Iowa HHS dashboards (live crawl).")
    parser.add_argument("--render", action="store_true", help="Use Playwright to render pages/dashboards.")
    parser.add_argument("--max-depth", type=int)
    parser.add_argument("--max-pages", type=int)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        summary = run_discovery(render=args.render, max_depth=args.max_depth, max_pages=args.max_pages)
    except DiscoveryError as exc:
        log.error(str(exc))
        return 2
    log.info("Run %s: %d new, %d updated, %d not found, %d total.", summary["scrape_run_id"],
             summary["new_count"], summary["updated_count"], summary["missing_count"], summary["combined_count"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
