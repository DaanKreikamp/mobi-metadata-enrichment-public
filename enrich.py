"""Mobi Metadata Enrichment Tool — enrichment engine.

Fetches landing pages and extracts official metadata to enrich dataset rows.
Can be run as a CLI script or imported by app.py.

Discovery (LLM-based URL finding) lives in discover.py.

Usage:
    python enrich.py data/input/datatoepassingen_backup_2026-03-04.json
    python enrich.py data/input/datasets_backup_2026-03-04.json --no-cache
    python enrich.py data/input/datasets_backup_2026-03-04.json --dry-run
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parent / ".env")

import pandas as pd
import requests
from bs4 import BeautifulSoup
from tqdm import tqdm

# ── Constants ─────────────────────────────────────────────────────────────────

USER_AGENT = "Goudappel-Mobi-Enrichment/1.0 (metadata research; contact: daan@goudappel.nl)"
REQUEST_TIMEOUT = 15
SCRAPE_DELAY = 0.5
CACHE_DIR = Path(__file__).resolve().parent / "data" / "cache" / "html"

# Fields we compare original vs scraped (description is intentionally excluded — never overwrite)
ENRICHABLE_FIELDS = ["dct:title", "dct:publisher", "dct:issued"]

# Direct file URL detection
_FILE_EXTENSIONS = frozenset({
    '.pdf', '.docx', '.doc', '.xlsx', '.xls', '.zip',
    '.csv', '.xml', '.json', '.geojson', '.gpkg', '.shp',
})
_FILE_PATH_PATTERNS = ('/file', '/download', '/bestand', '/bijlage')


# ── File loading ──────────────────────────────────────────────────────────────

def load_file(path) -> list[dict]:
    """Load a CSV, JSON, or Excel file into a list of dicts. Normalizes None/NaN."""
    path = Path(path)
    ext = path.suffix.lower()

    if ext == ".json":
        with open(path, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)
        records = raw if isinstance(raw, list) else list(raw.values())

    elif ext == ".csv":
        df = pd.read_csv(path, encoding="utf-8-sig")
        records = df.where(df.notna(), None).to_dict("records")

    elif ext in (".xlsx", ".xls"):
        df = pd.read_excel(path, engine="openpyxl")
        records = df.where(df.notna(), None).to_dict("records")

    else:
        raise ValueError(f"Unsupported file type: {ext}")

    # Normalize: replace NaN, empty string → None
    cleaned = []
    for row in records:
        cleaned.append({k: _clean_val(v) for k, v in row.items()})
    return cleaned


def _clean_val(v):
    if v is None:
        return None
    if isinstance(v, float):
        import math
        return None if math.isnan(v) else v
    if isinstance(v, str) and v.strip() == "":
        return None
    return v


# ── Core enrichment ───────────────────────────────────────────────────────────

def enrich_row(row: dict, no_cache: bool = False, attribution: str = "") -> dict:
    """Enrich a single row. Returns a new dict with enrichment columns added.

    Args:
        row: Row dict with at least dcat:landingPage.
        no_cache: If True, bypass HTTP cache.
        attribution: Value to write to prov:wasAttributedTo when data changes
                     (e.g. AI model name or "Mobi Enrichment").
    """
    result = dict(row)
    url = _get_url(row)

    if url is None:
        result["enrichment_status"] = "no_url"
        result["enrichment_date"] = _now()
        return result

    if not url.startswith(("http://", "https://")):
        result["enrichment_status"] = "internal_url"
        result["enrichment_url"] = url
        result["enrichment_date"] = _now()
        return result

    # Try PDF/file URL rerouting first (handles open.overheid.nl/documenten/{id}/pdf etc.)
    resolved = _resolve_pdf_url(url)
    if resolved:
        url = resolved
    elif url.lower().endswith(".pdf") or "?type=pdf" in url.lower() or _is_file_url(url):
        result["enrichment_status"] = "pdf_url"
        result["enrichment_url"] = url
        result["enrichment_date"] = _now()
        return result

    # open.overheid.nl/details/ pages are React SPAs — HTML scraping yields only a generic
    # shell. Use the PLOOI REST API instead to fetch the document metadata.
    if _is_oo_details_url(url):
        plooi_meta = _fetch_plooi_metadata(row.get("dct:title", ""), url=url)
        if plooi_meta:
            result.update(_compare_and_build(row, plooi_meta, url))
            if result.get("enrichment_status") in ("enriched", "updated"):
                _update_process_metadata(result, row, attribution)
        else:
            result["enrichment_status"] = "js_shell"
            result["enrichment_url"] = url
            result["enrichment_date"] = _now()
        return result

    html, final_url = _fetch_page(url, no_cache)

    if html is None:
        result["enrichment_status"] = "fetch_failed"
        result["enrichment_url"] = url
        result["enrichment_date"] = _now()
        return result

    scraped = _extract_metadata(html, final_url)
    result.update(_compare_and_build(row, scraped, final_url))

    # Update process metadata if enrichment changed anything
    if result.get("enrichment_status") in ("enriched", "updated"):
        _update_process_metadata(result, row, attribution)

    return result


def enrich_all(rows: list[dict], no_cache: bool = False, attribution: str = "") -> list[dict]:
    """Enrich all rows with a progress bar."""
    results = []
    for row in tqdm(rows, desc="Enriching", unit="row"):
        results.append(enrich_row(row, no_cache=no_cache, attribution=attribution))
    return results


# ── URL determination ─────────────────────────────────────────────────────────

def _get_url(row: dict):
    """Return the landing page URL for a row, or None."""
    url = row.get("dcat:landingPage")
    if url and isinstance(url, str) and url.strip():
        return url.strip()
    return None


# ── HTTP fetch with caching ───────────────────────────────────────────────────

def _fetch_page(url: str, no_cache: bool = False):
    """Fetch a URL. Returns (html, final_url) or (None, None) on failure.

    Caches responses as JSON in data/cache/html/{md5}.json.
    """
    cache_path = CACHE_DIR / f"{hashlib.md5(url.encode()).hexdigest()}.json"

    if not no_cache and cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            return cached.get("html"), cached.get("final_url", url)
        except Exception:
            pass  # Cache corrupt, re-fetch

    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT

    try:
        resp = session.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        resp.raise_for_status()
    except requests.RequestException as e:
        print(f"  [WARN] {url}: {e}", file=sys.stderr)
        # Cache the failure so we don't retry repeatedly
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps({"html": None, "final_url": url, "error": str(e), "fetched_at": _now()}),
            encoding="utf-8",
        )
        return None, None

    html = resp.text
    final_url = resp.url

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps({"html": html, "final_url": final_url, "fetched_at": _now()}),
        encoding="utf-8",
    )

    time.sleep(SCRAPE_DELAY)
    return html, final_url


# ── Metadata extraction ───────────────────────────────────────────────────────

def _extract_metadata(html: str, final_url: str) -> dict:
    """Extract title, description, publisher, issued from an HTML page.

    Priority order per field:
      title:     dc.title/dcterms.title > JSON-LD name > og:title > <h1> > <title>
      desc:      dc.description/dcterms.description > JSON-LD description > og:description > meta description
      publisher: dc.creator/dc.publisher/dcterms.creator > JSON-LD author/publisher > og:site_name
      issued:    dcterms.issued/dc.date > JSON-LD datePublished
    """
    soup = BeautifulSoup(html, "lxml")

    # Collect all meta tags into a lookup dict
    meta = {}
    for tag in soup.find_all("meta"):
        name = (tag.get("name") or tag.get("property") or "").lower().strip()
        content = (tag.get("content") or "").strip()
        if name and content:
            meta[name] = content

    # Try JSON-LD
    jsonld = _parse_jsonld(soup)

    result = {}

    # dct:title
    result["dct:title"] = (
        meta.get("dcterms.title")
        or meta.get("dc.title")
        or _jget(jsonld, "name")
        or meta.get("og:title")
        or _text(soup.find("h1"))
        or _text(soup.find("title"))
    )

    # dct:description
    result["dct:description"] = (
        meta.get("dcterms.description")
        or meta.get("dc.description")
        or _jget(jsonld, "description")
        or meta.get("og:description")
        or meta.get("description")
    )

    # dct:publisher
    result["dct:publisher"] = (
        meta.get("dcterms.creator")
        or meta.get("dc.creator")
        or meta.get("dc.publisher")
        or meta.get("dcterms.publisher")
        or _jnested(jsonld, "author", "name")
        or _jnested(jsonld, "publisher", "name")
        or _jget(jsonld, "author")
        or meta.get("og:site_name")
    )

    # dct:issued
    result["dct:issued"] = (
        meta.get("dcterms.issued")
        or meta.get("dc.date")
        or _jget(jsonld, "datePublished")
    )

    # Clean up empties
    return {k: v if v and str(v).strip() else None for k, v in result.items()}


def _parse_jsonld(soup) -> dict:
    """Parse the first application/ld+json script block."""
    tag = soup.find("script", type="application/ld+json")
    if not tag or not tag.string:
        return {}
    try:
        data = json.loads(tag.string, strict=False)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _jget(d: dict, key: str):
    if not isinstance(d, dict):
        return None
    v = d.get(key)
    return str(v).strip() if v and str(v).strip() else None


def _jnested(d: dict, key: str, subkey: str):
    if not isinstance(d, dict):
        return None
    parent = d.get(key)
    if isinstance(parent, dict):
        v = parent.get(subkey)
        return str(v).strip() if v and str(v).strip() else None
    return None


def _text(tag) -> str | None:
    if tag is None:
        return None
    t = tag.get_text(strip=True)
    return t if t else None


# ── Comparison + output columns ───────────────────────────────────────────────

def _compare_and_build(original: dict, scraped: dict, final_url: str) -> dict:
    """Compare original row values against scraped values. Returns enrichment columns."""
    out = {
        "enrichment_url": final_url,
        "enrichment_date": _now(),
    }

    any_enriched = False
    any_updated = False
    any_confirmed = False
    any_low_similarity = False

    for field in ENRICHABLE_FIELDS:
        orig = original.get(field)
        found = scraped.get(field)

        orig_norm = _normalize(orig)
        found_norm = _normalize(found)

        if found_norm is None:
            # Nothing scraped for this field
            out[f"{field}__status"] = "not_on_page"
            continue

        out[f"{field}__enriched"] = found

        if orig_norm is None:
            # Original was empty, fill it
            out[field] = found
            out[f"{field}__status"] = "enriched"
            any_enriched = True

        elif orig_norm == found_norm:
            out[f"{field}__status"] = "confirmed"
            any_confirmed = True

        else:
            # For dct:title: require ≥50% word-token overlap before replacing.
            # A very low similarity means the page's title is likely unrelated
            # (e.g. a site nav label instead of the document title).
            # Tokenize on non-word chars so "vliegtuiggeluid.nl" matches "vliegtuiggeluid".
            if field == "dct:title":
                orig_words = set(w for w in re.split(r'\W+', orig_norm) if w)
                found_words = set(w for w in re.split(r'\W+', found_norm) if w)
                denom = max(len(orig_words), len(found_words))
                sim = len(orig_words & found_words) / denom if denom else 0.0
                if sim < 0.50:
                    out[f"{field}__status"] = "low_similarity"
                    any_low_similarity = True
                    continue

            # Different values: update to official, preserve original
            out[f"{field}__original"] = orig
            out[field] = found
            out[f"{field}__status"] = "updated"
            any_updated = True

    # Overall status
    if any_updated:
        out["enrichment_status"] = "updated"
    elif any_enriched:
        out["enrichment_status"] = "enriched"
    elif any_confirmed:
        out["enrichment_status"] = "confirmed"
    elif any_low_similarity:
        out["enrichment_status"] = "low_similarity"
    else:
        out["enrichment_status"] = "not_on_page"

    return out


def _update_process_metadata(result: dict, original: dict, attribution: str):
    """Set dct:modified and prov:wasAttributedTo when enrichment changes data.

    These are process-level metadata (not scraped from the page), so they are
    handled separately from ENRICHABLE_FIELDS.
    """
    today = datetime.now().strftime("%Y-%m-%d")

    # dct:modified → set to today
    orig_modified = original.get("dct:modified")
    if orig_modified and str(orig_modified).strip():
        result["dct:modified__original"] = orig_modified
        result["dct:modified__status"] = "updated"
    else:
        result["dct:modified__status"] = "enriched"
    result["dct:modified"] = today

    # prov:wasAttributedTo → set to attribution value
    if attribution:
        orig_attr = original.get("prov:wasAttributedTo")
        if orig_attr and str(orig_attr).strip():
            result["prov:wasAttributedTo__original"] = orig_attr
            result["prov:wasAttributedTo__status"] = "updated"
        else:
            result["prov:wasAttributedTo__status"] = "enriched"
        result["prov:wasAttributedTo"] = attribution


def _normalize(val) -> str | None:
    """Normalize a value for comparison: strip whitespace, lowercase, collapse \\n."""
    if val is None:
        return None
    s = str(val).strip().lower()
    s = s.replace("\\n", " ").replace("\n", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s if s else None


# ── PLOOI API metadata fetch ──────────────────────────────────────────────────

def _fetch_plooi_metadata(title: str, url: str = "") -> dict | None:
    """Fetch metadata for an open.overheid.nl document via the PLOOI search API.

    Strategy:
    1. Extract the document ID from the /details/{id} URL and look for an exact
       pid match in the search results — reliable regardless of title quality.
    2. If no exact match, fall back to title similarity ≥ 0.45.

    Returns a dict with dct:title, dct:publisher, dct:issued (any may be None),
    or None if no suitable result is found.
    """
    import urllib.parse

    # Extract document ID from URL (e.g. /details/ronl-abc123 → "ronl-abc123")
    doc_id = None
    if url:
        try:
            path = urlparse(url).path  # e.g. /details/ronl-abc123
            parts = path.strip("/").split("/")
            if len(parts) >= 2 and parts[0] == "details":
                doc_id = parts[1]
        except Exception:
            pass

    # Need at least a title or an ID to search
    if not (title and title.strip()) and not doc_id:
        return None

    # Use title as search query if available, else use the doc ID
    search_term = title.strip() if title and title.strip() else doc_id
    query = urllib.parse.quote_plus(search_term)
    api_url = (
        f"https://open.overheid.nl/overheid/openbaarmakingen/api/v0/zoek"
        f"?zoektekst={query}&aantalResultaten=10"
    )
    try:
        resp = requests.get(
            api_url,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        print(f"  [WARN] PLOOI search: {e}", file=sys.stderr)
        return None

    def _s(v):
        return str(v).strip() if v and str(v).strip() else None

    resultaten = data.get("resultaten", [])

    # Strategy 1: exact pid match using the document ID from the URL
    if doc_id:
        expected_pid = f"https://open.overheid.nl/documenten/{doc_id}"
        for item in resultaten:
            doc = item.get("document", item)
            if _s(doc.get("pid")) == expected_pid:
                return {
                    "dct:title": _s(doc.get("titelMetSuffix") or doc.get("titel")),
                    "dct:publisher": _s(doc.get("publisher")),
                    "dct:issued": _s(doc.get("openbaarmakingsdatum")),
                }

    # Strategy 2: best title similarity match (fallback)
    if not (title and title.strip()):
        return None

    best_doc = None
    best_sim = 0.0
    for item in resultaten:
        doc = item.get("document", item)
        doc_title = _s(doc.get("titelMetSuffix") or doc.get("titel")) or ""
        a_words = set(title.lower().split())
        b_words = set(doc_title.lower().split())
        sim = len(a_words & b_words) / max(len(a_words), len(b_words), 1)
        if sim > best_sim:
            best_sim = sim
            best_doc = doc

    if best_doc is None or best_sim < 0.45:
        return None

    return {
        "dct:title": _s(best_doc.get("titelMetSuffix") or best_doc.get("titel")),
        "dct:publisher": _s(best_doc.get("publisher")),
        "dct:issued": _s(best_doc.get("openbaarmakingsdatum")),
    }


# ── URL utilities (shared with discover.py) ────────────────────────────────────

def _is_oo_details_url(url: str) -> bool:
    """Return True if URL is an open.overheid.nl/details/ page (React SPA, not scrapable)."""
    try:
        parsed = urlparse(url)
        domain = parsed.netloc.lower().lstrip("www.")
        return domain == "open.overheid.nl" and parsed.path.startswith("/details/")
    except Exception:
        return False


def _resolve_pdf_url(url: str) -> str | None:
    """Rewrite known PDF/file-download URLs to their HTML landing page equivalent.

    Currently handles open.overheid.nl patterns:
      /documenten/{id}/pdf  → /details/{id}
      /documenten/{id}/file → /details/{id}
      /documenten/{id}      → /details/{id}  (bare JS-shell URL, no suffix)

    Returns the rewritten URL, or None if no rule matches.
    """
    try:
        parsed = urlparse(url)
    except Exception:
        return None
    domain = parsed.netloc.lower().lstrip("www.")
    if domain != "open.overheid.nl":
        return None
    path = parsed.path.rstrip("/")
    m = re.match(r"^/documenten/([^/]+?)(?:/(pdf|file))?$", path, re.IGNORECASE)
    if m:
        doc_id = m.group(1)
        return f"{parsed.scheme}://{parsed.netloc}/details/{doc_id}"
    return None


def _is_file_url(url: str) -> bool:
    """Return True if the URL points directly to a file download rather than an HTML landing page."""
    try:
        path = urlparse(url).path.lower().rstrip('/')
    except Exception:
        return False
    _, ext = os.path.splitext(path)
    if ext in _FILE_EXTENSIONS:
        return True
    for pat in _FILE_PATH_PATTERNS:
        if path == pat or path.endswith(pat):
            return True
    for seg in ('/files/', '/downloads/', '/bijlagen/'):
        if seg in path:
            return True
    return False


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ── CLI entry point ───────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Enrich metadata from landing pages.")
    parser.add_argument("input", nargs="?", help="Path to input JSON, CSV, or Excel file")
    parser.add_argument("--no-cache", action="store_true", help="Re-fetch all pages, ignore cache")
    parser.add_argument("--dry-run", action="store_true", help="Show URLs that would be fetched, don't fetch")
    parser.add_argument("--clear-cache", action="store_true", help="Delete all cached HTTP responses and exit")
    args = parser.parse_args()

    if args.clear_cache:
        if CACHE_DIR.exists():
            files = list(CACHE_DIR.glob("*.json"))
            for f in files:
                f.unlink()
            print(f"Cleared {len(files)} cached responses from {CACHE_DIR}")
        else:
            print("Cache directory does not exist, nothing to clear.")
        return

    if not args.input:
        parser.error("input file is required (unless using --clear-cache)")

    input_path = Path(args.input)
    if not input_path.exists():
        print(f"Error: file not found: {input_path}", file=sys.stderr)
        sys.exit(1)

    print(f"Loading {input_path.name}...")
    rows = load_file(input_path)
    print(f"  {len(rows)} rows loaded.")

    if args.dry_run:
        print("\nDry run – URLs that would be fetched:\n")
        counts = {"http": 0, "no_url": 0, "internal_url": 0, "pdf_url": 0}
        for i, row in enumerate(rows):
            url = _get_url(row)
            title = row.get("dct:title", "")[:60]
            if url is None:
                counts["no_url"] += 1
                print(f"  [{i:3}] NO URL       {title}")
            elif not url.startswith(("http://", "https://")):
                counts["internal_url"] += 1
                print(f"  [{i:3}] INTERNAL     {url[:60]}")
            elif url.lower().endswith(".pdf"):
                counts["pdf_url"] += 1
                print(f"  [{i:3}] PDF          {url[:60]}")
            else:
                counts["http"] += 1
                print(f"  [{i:3}] FETCH        {url[:60]}")
        print(f"\n  Would fetch: {counts['http']}, no URL: {counts['no_url']}, "
              f"internal: {counts['internal_url']}, PDF: {counts['pdf_url']}")
        return

    print("\nEnriching...")
    enriched = enrich_all(rows, no_cache=args.no_cache)

    # Write output
    output_dir = input_path.parent.parent / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = input_path.stem
    timestamp = datetime.now().strftime("%Y%m%d_%H%M")

    json_out = output_dir / f"{stem}_enriched_{timestamp}.json"
    csv_out = output_dir / f"{stem}_enriched_{timestamp}.csv"

    json_out.write_text(
        json.dumps(enriched, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    pd.DataFrame(enriched).to_csv(csv_out, index=False, encoding="utf-8-sig")

    # Summary
    status_counts = {}
    for row in enriched:
        s = row.get("enrichment_status", "unknown")
        status_counts[s] = status_counts.get(s, 0) + 1

    print(f"\n{'─'*45}")
    print(f"  Results for {input_path.name}")
    print(f"{'─'*45}")
    labels = {
        "enriched":     "Enriched (was empty, now filled)",
        "updated":      "Updated (value changed to official)",
        "confirmed":    "Confirmed (already correct)",
        "not_on_page":  "Nothing found on page",
        "no_url":       "No URL available",
        "internal_url": "Internal/non-HTTP URL",
        "pdf_url":      "PDF URL (skipped)",
        "fetch_failed": "Fetch failed",
        "js_shell":     "JS shell (open.overheid.nl, not scrapable)",
    }
    for key, label in labels.items():
        n = status_counts.get(key, 0)
        if n:
            print(f"  {label:<40} {n:3}")
    print(f"{'─'*45}")
    print(f"  Total: {len(enriched)}")
    print(f"\nOutput written to:")
    print(f"  {json_out}")
    print(f"  {csv_out}")


if __name__ == "__main__":
    main()
