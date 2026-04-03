# Mobi Metadata Enrichment Tool

A web-based tool that automatically enriches a shadow database of mobility-related datasets and data applications ("datatoepassingen") maintained by the Ministry of Infrastructure and Water Management (IenW). The tool finds official government sources for each entry and updates titles, descriptions, publishers, and issue dates to match what is formally published.

---

## Background

IenW maintains a shadow database of datasets and data applications relevant to mobility policy. Many entries in this database have informal titles, outdated descriptions, missing publishers, or broken links — they do not match the metadata officially published on government data portals. Manually correcting hundreds of entries is time-consuming and error-prone.

This tool automates that process in two steps:

1. **Discovery** — find the best official landing page URL for each entry (e.g. on `data.overheid.nl` or `open.overheid.nl`)
2. **Enrichment** — visit that page, extract the official metadata, compare it to what is in the database, and write back corrections with a full audit trail

---

## What it does

### Step 1 — Discovery (optional)

For each entry, the tool finds the best official source URL:

- Entries already on `data.overheid.nl` or `open.overheid.nl` are considered sufficient and skipped
- Entries with a `rijksoverheid.nl` URL are re-searched via the PLOOI REST API (the government's publication index) to find the canonical open.overheid.nl record
- All other entries are searched using an AI language model with live web search (Google Gemini or OpenAI GPT-4o)

The found URL replaces the existing one only if it comes from a higher-priority source. The original URL is preserved in a separate column for reference.

### Step 2 — Enrichment

For each entry with a landing page URL, the tool:

1. Fetches the page (with caching to avoid redundant requests)
2. Extracts the official title, description, publisher, and issue date from the page HTML
3. Compares each extracted value against what is currently in the database
4. Writes the result back with a status per field: `confirmed` (matched), `updated` (differed — original preserved), `enriched` (was empty, now filled), or `not_on_page` (not found)

---

## Collections

| Collection | Entries | Notes |
|---|---|---|
| `datasets` | 107 | Most from the ntm-pipeline; ~50 have landing page URLs |
| `datatoepassingen` | 173 | 163 have landing pages; some titles were previously generated with GPT |

---

## Setup

**Requirements:** Python 3.13, pip

```bash
# Clone the repository
git clone https://github.com/DaanKreikamp/mobi-metadata-enrichment.git
cd mobi-metadata-enrichment

# Create a virtual environment and install dependencies
python3.13 -m venv .venv
source .venv/bin/activate      # on Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### API keys (optional — only needed for discovery)

Create a file named `.env` in the project root with your API keys:

```
GEMINI_API_KEY=your_google_gemini_key_here
OPENAI_API_KEY=your_openai_key_here
```

At least one key is required to run the AI-powered discovery step. Enrichment (step 2) works without any API key.

---

## Running the web app

```bash
python app.py
```

Then open **http://localhost:5000** in your browser.

### Workflow

1. **Open a file** — select or upload a CSV, JSON, or Excel file from the landing page
2. **Discover** (optional) — click "Discover All" to find official URLs for all entries, or use the discovery button per row
3. **Enrich** — click "Enrich All" to fetch and compare metadata for all entries, or enrich individual rows
4. **Review** — use Compare view to see what changed; accept or revert individual fields
5. **Export** — download the result in your preferred format and schema

### View modes

| Mode | What is shown |
|---|---|
| **Full** | All columns, including all enrichment and discovery metadata |
| **Compare** | Only enrichable fields and their change status — filtered to rows that changed |
| **Merged** | Original schema with enriched values baked in; no auxiliary columns |

Use **Compare** to review changes before exporting. Use **Merged** or **Clean** for a clean export that can go back into the database.

### Export options

| Strategy | Description |
|---|---|
| **Clean** | Exactly the original input columns, enriched values written in — nothing extra |
| **Merged** | Original schema + `enrichment_status` and `enrichment_date` as minimal provenance |
| **Full** | All columns including all `__enriched`, `__status`, `__original`, and discovery columns |
| **Compare** | Only enrichable fields + change status columns |

Formats available: **CSV**, **JSON**, **Excel (.xlsx)**

Before downloading, a diff modal shows all changed rows so you can selectively revert individual fields or entire rows.

---

## Row actions

Each row in the grid has action buttons on the right:

| Button | Action |
|---|---|
| **Discover** | Find the best official URL for this row |
| **✗** | Discard a discovery result and restore the original URL |
| **✓ Accept** | Accept a pending discovery suggestion |
| **Enrich** | Fetch the landing page and extract metadata |
| **Accept title** | Accept an enriched title that was flagged as low-similarity (shows a confirmation with old and new title) |
| **↩** | Revert enrichment for this row only |
| **✏** | Manually edit any field in this row |
| **☐ / ✓ / 🔒** | Flag toggle: cycle through unflagged → reviewed → final |

---

## Discovery statuses

| Status | Meaning |
|---|---|
| `already_sufficient` | Existing URL is on a top-priority domain — no search needed |
| `rerouted` | PDF link rewritten to HTML landing page |
| `found` | No URL existed — one was found and written |
| `improved` | Found a higher-priority source — URL updated, original preserved |
| `confirmed` | Found URL matches existing |
| `alternative` | Found a URL but not from a higher-priority domain — existing URL unchanged |
| `pending_review` | PLOOI API returned a low-confidence match — user must accept or search the web |
| `accepted_as_is` | User accepted the existing URL or a pending suggestion |
| `not_found` | No reliable match found |
| `discarded` | User discarded the discovery result |
| `failed` | API error |

---

## Enrichment statuses

**Row-level (`enrichment_status`):**

| Status | Meaning |
|---|---|
| `enriched` | At least one field was newly filled in |
| `updated` | At least one field differed from the official source and was corrected |
| `confirmed` | All fields matched the official source — nothing changed |
| `low_similarity` | The enriched title has too little overlap with the original to auto-apply |
| `no_url` | No landing page URL in this row |
| `internal_url` | URL is an internal `contentmanager://` link — skipped |
| `pdf_url` | URL points to a PDF with no known HTML equivalent — skipped |
| `fetch_failed` | Could not reach the page |
| `js_shell` | Page is a JavaScript-rendered shell (e.g. some open.overheid.nl pages) — no scrapable content |

**Field-level (`{field}__status`):**

| Status | Meaning |
|---|---|
| `enriched` | Field was empty — filled from official source |
| `confirmed` | Field matched official source |
| `updated` | Field differed — official value written, original preserved in `{field}__original` |
| `not_on_page` | Field not found on the page — original left unchanged |
| `low_similarity` | Title only: scraped title has < 50% word overlap with original — left unchanged, visible in `{field}__enriched` for review |
| `accepted` | User manually accepted a low-similarity title |

---

## Review flags

Rows can be flagged for review tracking:

| Flag | Meaning |
|---|---|
| *(none)* | Not yet reviewed |
| **✓ reviewed** | Verified correct (green left border) |
| **🔒 final** | Done — skip in future passes (blue left border) |

Flags are saved automatically to a sidecar file (`data/flags/`) and restored when you reopen the file. When reopening, if saved enrichment/discovery data is found, you are asked whether to restore it.

---

## Project structure

```
├── enrich.py          # All enrichment logic — HTML fetching, extraction, comparison
├── discover.py        # Discovery engine — PLOOI API + AI web search
├── app.py             # Flask web app — all routes and state management
├── requirements.txt
├── templates/
│   ├── base.html      # Shared navigation and styles
│   ├── index.html     # Landing page: open a file
│   ├── sheet.html     # Main spreadsheet view (AG Grid)
│   ├── dashboard.html # Statistics dashboard (Chart.js)
│   └── help.html      # User guide
├── static/
├── data/
│   ├── input/         # Source files (CSV/JSON/Excel) — not in git
│   ├── output/        # Enriched export files — not in git
│   ├── cache/html/    # HTTP response cache — not in git
│   └── flags/         # Review flag sidecar files — tracked in git
└── tests/
```

---

## CLI usage (alternative to the web app)

```bash
# Enrich a file directly from the command line
python enrich.py data/input/datatoepassingen_backup_2026-03-04.json

# Skip the HTTP cache (re-fetch all pages)
python enrich.py data/input/datasets_backup_2026-03-04.json --no-cache

# Preview what would change without writing anything
python enrich.py data/input/datasets_backup_2026-03-04.json --dry-run

# Clear the HTTP cache
python enrich.py --clear-cache
```

Output is written to `data/output/` with a timestamped filename.

---

## Technical notes

- **data.overheid.nl CKAN API** is no longer available (returns 404). Enrichment for these pages uses HTML scraping with JSON-LD extraction.
- **open.overheid.nl** is a React single-page application — the HTML shell contains no content. The tool uses the PLOOI REST API (`open.overheid.nl/overheid/openbaarmakingen/api/v0/zoek`) instead of scraping.
- **rijksoverheid.nl** uses Dublin Core meta tags (`dc.title`, `dcterms.description`) in the page `<head>` — these are extracted directly.
- HTTP responses are cached in `data/cache/html/` (keyed by MD5 of the URL) to avoid redundant fetches during bulk runs. Use `--no-cache` or "Enrich All" with cache disabled to force fresh fetches.
- The tool inserts a 0.5-second delay between real (non-cached) HTTP requests to avoid rate-limiting.
