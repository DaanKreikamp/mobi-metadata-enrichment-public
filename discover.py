"""Mobi Metadata Enrichment Tool — discovery engine.

Uses PLOOI API and LLMs with web search to find the best official landing page URL
for a dataset row.

Discovery flow (in order):
  1. Reroute existing PDF/file URLs → rerouted
  2. Already tier-0 (data.overheid.nl / open.overheid.nl) → already_sufficient
  3. PLOOI API search for ALL remaining rows (free, no LLM):
       - rijksoverheid.nl rows: trust PLOOI result, no title validation → improved
       - Other rows: validate title similarity
           sim ≥ 0.45 → improved / found / confirmed
           sim 0.20–0.45 → pending_review (Case A: low-confidence PLOOI match)
           sim < 0.20 → hard reject, fall through
  4. PLOOI found nothing (or hard-rejected):
       - existing domain in SECOND_TIER_ACCEPTED_DOMAINS → already_sufficient
       - existing domain is rijksoverheid.nl → pending_review (PLOOI failed)
       - otherwise → pending_review (Case B: no result, unknown domain)
  5. LLM with web search (only when force_llm=True — user-triggered):
       - Uses Gemini or OpenAI with web search tools

Discovery statuses:
  already_sufficient  — tier-0 URL or second-tier domain accepted after PLOOI failure
  rerouted            — PDF/file URL rewritten to HTML detail page
  improved            — URL replaced with higher-priority result
  found               — URL discovered for row that had none
  confirmed           — found URL matches existing
  alternative         — found URL but not from higher-priority domain
  pending_review      — user must decide: run LLM or accept current URL
  accepted_as_is      — user accepted current URL without running LLM
  not_found           — LLM couldn't find a reliable match
  failed              — API error
  no_api_key          — missing API key for the selected provider

Supported providers:
  - gemini: Google Gemini with Google Search grounding
  - openai: OpenAI with web_search_preview tool
"""

import json
import os
import re
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parent / ".env")

from enrich import (
    _resolve_pdf_url,
    _is_file_url,
    _fetch_page,
    _extract_metadata,
    _normalize,
    _now,
)

# ── Constants ─────────────────────────────────────────────────────────────────

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
DISCOVERY_MODEL = os.environ.get("DISCOVERY_MODEL", "gemini-2.5-flash")

# Domain priority for landing page selection (lower index = higher priority)
SOURCE_PRIORITY = [
    "data.overheid.nl",
    "open.overheid.nl",
    "rijksoverheid.nl",
    "cbs.nl",
    "rivm.nl",
    "pbl.nl",
    "kim.nl",
    "ndw.nu",
    "rws.nl",
    "crow.nl",
    "cpb.nl",
    "ns.nl",
    "prorail.nl",
]

# Domains considered tier-0 "already sufficient" — if existing URL is here, skip entirely.
# Only data.overheid.nl (0) and open.overheid.nl (1).
SUFFICIENT_PRIORITY_THRESHOLD = 1

# Domains considered "second tier" — accepted as sufficient after PLOOI finds nothing.
# These are reputable institutional sources where LLM search would rarely improve things.
SECOND_TIER_ACCEPTED_DOMAINS = {
    "cbs.nl", "rivm.nl", "pbl.nl", "kim.nl", "kimnet.nl",
    "ndw.nu", "rws.nl", "crow.nl", "cpb.nl", "ns.nl",
    "prorail.nl", "rioned.nl", "kcvs.nl", "nbstf.nl",
}


# ── Domain utilities ──────────────────────────────────────────────────────────

def _domain(url: str) -> str:
    """Extract the domain from a URL, stripping www."""
    try:
        return urlparse(url).netloc.lower().lstrip("www.")
    except Exception:
        return ""


def _domain_priority(domain: str) -> int:
    """Return the priority index of a domain (lower = higher priority, len = unknown)."""
    for i, d in enumerate(SOURCE_PRIORITY):
        if domain == d or domain.endswith("." + d):
            return i
    return len(SOURCE_PRIORITY)


def _is_second_tier(domain: str) -> bool:
    """Return True if the domain is in SECOND_TIER_ACCEPTED_DOMAINS."""
    return domain in SECOND_TIER_ACCEPTED_DOMAINS or any(
        domain == d or domain.endswith("." + d) for d in SECOND_TIER_ACCEPTED_DOMAINS
    )


def _title_similarity(a: str, b: str) -> float:
    """Word-token overlap similarity between two strings (0.0–1.0)."""
    if not a or not b:
        return 0.0
    a_words = set(a.lower().split())
    b_words = set(b.lower().split())
    if not a_words or not b_words:
        return 0.0
    return len(a_words & b_words) / max(len(a_words), len(b_words))


# ── Prompt builder ────────────────────────────────────────────────────────────

def _build_discovery_prompt(row: dict) -> str:
    """Build the shared prompt for discovery regardless of provider."""
    title = row.get("dct:title") or ""
    description = row.get("dct:description") or ""
    publisher = row.get("dct:publisher") or ""
    existing_url = row.get("dcat:landingPage") or ""

    return (
        "Find the best official Dutch government or institutional landing page for this mobility dataset or data application.\n\n"
        f"Title: {title}\n"
        f"Description: {description}\n"
        f"Publisher: {publisher}\n"
        f"Current URL: {existing_url or '(none)'}\n\n"
        "Priority order (highest to lowest):\n"
        "1. data.overheid.nl/dataset/...\n"
        "2. open.overheid.nl/details/... (HTML detail pages only — NOT /documenten/.../pdf or /documenten/.../file)\n"
        "3. cbs.nl, rivm.nl, pbl.nl, kim.nl, ndw.nu, rws.nl, or other reputable Dutch institutions\n\n"
        "Rules:\n"
        "- Never return a URL pointing to a file download (e.g. ending in .pdf, .docx, .zip, or paths "
        "like /file, /download, /bestand, /documenten/.../pdf). Return the HTML detail page, not the file itself.\n"
        "- For open.overheid.nl, return /details/{id} URLs, not /documenten/{id}/pdf or /documenten/{id}/file.\n"
        "- Before returning a URL, verify the page is actually about this SPECIFIC dataset or data application — "
        "the title on the page must match. Do not return policy letters, collection letters (verzamelbrieven), or "
        "press releases that merely mention the dataset. Return the page where the dataset ITSELF is described.\n"
        "- Do not confuse datasets with similar names. The page you return must describe exactly this item, not a related one.\n\n"
        "Search for this dataset online. Return ONLY valid JSON — no markdown fences, no explanation:\n"
        '{"url": "https://...", "source": "domain.nl", "confidence": "high|medium|low"}\n\n'
        "If no reliable match is found:\n"
        '{"url": null, "source": null, "confidence": "low"}'
    )


def _search_open_overheid(title: str) -> dict | None:
    """Search open.overheid.nl for a title via the PLOOI REST API.

    Returns the BEST matching result from the top 10 as {"url": str, "title": str,
    "similarity": float}, or None if no results have a resolvable URL.

    Picks the best by title similarity rather than taking the first result —
    the relevance ranking does not always put the exact document first.
    """
    import urllib.parse
    import requests

    query = urllib.parse.quote_plus(title)
    url = f"https://open.overheid.nl/overheid/openbaarmakingen/api/v0/zoek?zoektekst={query}&aantalResultaten=10"
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"}, timeout=15)
        r.raise_for_status()
        data = r.json()
        resultaten = data.get("resultaten", [])
        if not resultaten:
            return None

        best = None
        best_sim = -1.0
        for item in resultaten:
            doc = item.get("document", item)
            pid = doc.get("pid") or ""
            if not pid:
                continue
            details_url = _resolve_pdf_url(pid)
            if not details_url:
                continue
            doc_title = (
                doc.get("titel")
                or doc.get("titelMetSuffix")
                or ""
            )
            sim = _title_similarity(title, doc_title) if doc_title else 0.0
            if sim > best_sim:
                best_sim = sim
                best = {"url": details_url, "title": doc_title, "similarity": sim}

        return best  # None if no result had a resolvable URL
    except Exception:
        return None


# ── Provider call functions ───────────────────────────────────────────────────

def _call_gemini(prompt: str, api_key: str, model: str) -> str:
    """Call Gemini API with Google Search grounding. Returns raw response text."""
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            tools=[{"google_search": {}}],
            temperature=1.0,
        ),
    )
    return response.text.strip()


def _call_openai(prompt: str, api_key: str, model: str) -> str:
    """Call OpenAI API with web search. Returns raw response text."""
    from openai import OpenAI

    client = OpenAI(api_key=api_key)
    response = client.responses.create(
        model=model,
        tools=[{"type": "web_search_preview"}],
        input=prompt,
    )
    return response.output_text.strip()


# Provider → (call function, default model, env key for API key)
DISCOVERY_PROVIDERS = {
    "gemini": (_call_gemini, "gemini-2.5-flash", "GEMINI_API_KEY"),
    "openai": (_call_openai, "gpt-4o", "OPENAI_API_KEY"),
}


# ── Main discovery function ───────────────────────────────────────────────────

def discover_landing_page(row: dict, api_key: str = "",
                          provider: str = "gemini", model: str = "",
                          force_llm: bool = False) -> dict:
    """Find the best official landing page for a row.

    When force_llm=False (default): runs PLOOI API search first, returns
    pending_review for rows that need a human decision before spending API credits.

    When force_llm=True: skips PLOOI and goes directly to LLM web search.
    Use this when the user has explicitly opted in for a pending_review row.

    Args:
        row: Row dict with at least dct:title, dct:description, dct:publisher, dcat:landingPage.
        api_key: API key override. Falls back to env var for the provider.
        provider: "gemini" or "openai".
        model: Model override. Falls back to provider default.
        force_llm: Skip PLOOI and go directly to LLM search.

    Returns a dict of discovery columns to merge into the row.
    """
    if provider not in DISCOVERY_PROVIDERS:
        return {"discovery_status": "failed", "discovery_error": f"Unknown provider: {provider}"}

    call_fn, default_model, env_key = DISCOVERY_PROVIDERS[provider]
    use_model = model or os.environ.get("DISCOVERY_MODEL", default_model)
    existing_url = row.get("dcat:landingPage") or ""

    # ── Rewrite existing PDF/file URLs before any other checks ────────────────
    # e.g. open.overheid.nl/documenten/{id}/pdf → open.overheid.nl/details/{id}
    if existing_url:
        resolved_existing = _resolve_pdf_url(existing_url)
        if resolved_existing:
            return {
                "discovery_status": "rerouted",
                "discovery_url": resolved_existing,
                "discovery_url__original": existing_url,
                "discovery_source": _domain(resolved_existing),
                "discovery_confidence": "high",
                "dcat:landingPage": resolved_existing,
            }

    # ── Already sufficient: skip if existing URL is already tier-0 ────────────
    if existing_url:
        existing_domain = _domain(existing_url)
        if _domain_priority(existing_domain) <= SUFFICIENT_PRIORITY_THRESHOLD:
            return {
                "discovery_status": "already_sufficient",
                "discovery_url": existing_url,
                "discovery_source": existing_domain,
                "discovery_confidence": "high",
            }

    # ── PLOOI API search (always runs — even when force_llm=True) ────────────
    # PLOOI is free and fast. force_llm only means "fall through to LLM if PLOOI
    # can't find a confident match" — not "skip PLOOI entirely". This prevents
    # wasted LLM calls when PLOOI would have found the correct document anyway
    # (e.g. rows that previously got pending_review due to the old first-result bug).
    title = row.get("dct:title") or ""
    existing_domain = _domain(existing_url) if existing_url else ""
    is_rijksoverheid = existing_domain == "rijksoverheid.nl"

    plooi_result = _search_open_overheid(title) if title else None

    if plooi_result:
        plooi_url = plooi_result["url"]
        plooi_title = plooi_result["title"] or ""

        if is_rijksoverheid:
            # Trust PLOOI for rijksoverheid rows — content was migrated from rijksoverheid.nl
            # to open.overheid.nl, so a PLOOI match is almost always the same document.
            # Require at least a minimal title overlap to guard against completely wrong matches.
            rk_sim = plooi_result["similarity"]
            if rk_sim >= 0.20:
                return {
                    "discovery_status": "improved",
                    "discovery_url": plooi_url,
                    "discovery_url__original": existing_url,
                    "discovery_source": "open.overheid.nl",
                    "discovery_confidence": "high",
                    "dcat:landingPage": plooi_url,
                }
            # else: fall through — sim too low, try LLM if force_llm

        else:
            # For non-rijksoverheid rows, validate title similarity to avoid false positives.
            # Use the pre-computed similarity from _search_open_overheid (best match selected there).
            if plooi_title:
                title_sim = plooi_result["similarity"]
            else:
                # Can't validate (title not in API response) — surface for user review
                if not force_llm:
                    return {
                        "discovery_status": "pending_review",
                        "discovery_url": plooi_url,
                        "discovery_source": "open.overheid.nl",
                        "discovery_confidence": "medium",
                    }
                title_sim = 0.0  # fall through to LLM

            if title_sim >= 0.45:
                # Good match — apply it
                plooi_domain = "open.overheid.nl"
                if not existing_url:
                    return {
                        "discovery_status": "found",
                        "discovery_url": plooi_url,
                        "discovery_source": plooi_domain,
                        "discovery_confidence": "high",
                        "dcat:landingPage": plooi_url,
                    }
                if _normalize(plooi_url) == _normalize(existing_url):
                    return {
                        "discovery_status": "confirmed",
                        "discovery_url": plooi_url,
                        "discovery_source": plooi_domain,
                        "discovery_confidence": "high",
                    }
                if _domain_priority(plooi_domain) < _domain_priority(existing_domain):
                    return {
                        "discovery_status": "improved",
                        "discovery_url": plooi_url,
                        "discovery_url__original": existing_url,
                        "discovery_source": plooi_domain,
                        "discovery_confidence": "high",
                        "dcat:landingPage": plooi_url,
                    }
                return {
                    "discovery_status": "alternative",
                    "discovery_url": plooi_url,
                    "discovery_source": plooi_domain,
                    "discovery_confidence": "high",
                }

            if title_sim >= 0.20 and not force_llm:
                # Low-confidence PLOOI match — surface for user review (Case A).
                # discovery_url is populated so the UI can show the candidate URL.
                return {
                    "discovery_status": "pending_review",
                    "discovery_url": plooi_url,
                    "discovery_source": "open.overheid.nl",
                    "discovery_confidence": "low",
                }

            # sim < 0.20 (or 0.20-0.45 with force_llm) — fall through to LLM / second-tier

    # ── PLOOI found nothing (or hard-rejected) ────────────────────────────
    existing_domain = _domain(existing_url) if existing_url else ""

    if not force_llm:
        if is_rijksoverheid:
            # rijksoverheid.nl row but PLOOI has no match — may have moved elsewhere.
            # Surface for user: they can run LLM to find the new location, or accept.
            return {
                "discovery_status": "pending_review",
                "discovery_url": None,
                "discovery_source": None,
                "discovery_confidence": "low",
            }

        if existing_domain and _is_second_tier(existing_domain):
            # Existing URL is already on a reputable institutional domain.
            # No LLM search needed — accept as sufficient.
            return {
                "discovery_status": "already_sufficient",
                "discovery_url": existing_url,
                "discovery_source": existing_domain,
                "discovery_confidence": "medium",
            }

        # Unknown domain or no URL → surface for user review (Case B).
        # discovery_url is null — user can run LLM or accept current URL as-is.
        return {
            "discovery_status": "pending_review",
            "discovery_url": None,
            "discovery_source": None,
            "discovery_confidence": "low",
        }

    # ── LLM call (only reached when force_llm=True) ───────────────────────────
    key = api_key or os.environ.get(env_key, "")
    if not key:
        return {"discovery_status": "no_api_key"}

    prompt = _build_discovery_prompt(row)
    try:
        text = call_fn(prompt, key, use_model)
        text = re.sub(r"^```[a-z]*\n?|```$", "", text, flags=re.MULTILINE).strip()
        result = json.loads(text)
        found_url = result.get("url")
        source = result.get("source")
        confidence = result.get("confidence", "low")
    except Exception as e:
        return {"discovery_status": "failed", "discovery_error": str(e)[:300]}

    if not found_url:
        return {
            "discovery_status": "not_found",
            "discovery_url": None,
            "discovery_source": None,
            "discovery_confidence": "low",
        }

    # ── Reroute PDF/file URLs returned by the LLM ─────────────────────────────
    # Try _resolve_pdf_url FIRST — _is_file_url misses paths like /documenten/{id}/pdf
    # (no dot extension) that the LLM sometimes returns despite the prompt instructions.
    resolved = _resolve_pdf_url(found_url)
    if resolved:
        found_url = resolved
        source = _domain(found_url)
    elif _is_file_url(found_url):
        return {
            "discovery_status": "not_found",
            "discovery_url": None,
            "discovery_source": None,
            "discovery_confidence": "low",
        }

    # ── Content validation: verify the found page is about this dataset ────────
    original_title = row.get("dct:title") or ""
    found_scraped = None

    if original_title:
        html, _ = _fetch_page(found_url, no_cache=False)
        if html:
            found_scraped = _extract_metadata(html, found_url)
            page_title = found_scraped.get("dct:title") or ""

            # Detect JS-rendered shell pages (e.g. open.overheid.nl/details/ returns
            # a React SPA with static title "Open overheid" — no real content to scrape).
            page_words = set(page_title.lower().split())
            original_words = set(original_title.lower().split())
            is_js_shell = page_title and len(page_words) <= 5 and not (page_words & original_words)

            if page_title and not is_js_shell:
                title_sim = _title_similarity(original_title, page_title)

                # Hard reject: titles completely unrelated
                if title_sim < 0.20:
                    return {
                        "discovery_status": "not_found",
                        "discovery_url": None,
                        "discovery_source": None,
                        "discovery_confidence": "low",
                    }

                if title_sim < 0.45:
                    # Low overlap — keep URL but downgrade confidence
                    confidence = "low"

            # else: is_js_shell → skip validation (can't scrape JS shell content)

    # ── Compare found URL against existing ────────────────────────────────────
    # Include _discovery_model so app.py can track which AI model was used
    _model_info = {"_discovery_model": use_model}

    if not existing_url:
        return {
            "discovery_status": "found",
            "discovery_url": found_url,
            "discovery_source": source,
            "discovery_confidence": confidence,
            "dcat:landingPage": found_url,
            **_model_info,
        }

    if _normalize(found_url) == _normalize(existing_url):
        return {
            "discovery_status": "confirmed",
            "discovery_url": found_url,
            "discovery_source": source,
            "discovery_confidence": confidence,
            **_model_info,
        }

    found_prio = _domain_priority(_domain(found_url))
    existing_prio = _domain_priority(_domain(existing_url))
    if found_prio < existing_prio:
        # Cross-validate: fetch existing page and compare titles to ensure same dataset.
        # Skip for rijksoverheid.nl → open.overheid.nl migration: rijksoverheid is deprecated
        # and its titles are formatted differently, causing false rejections. The title
        # similarity check against the original row already confirmed the page is correct.
        existing_is_rijksoverheid = _domain(existing_url) == "rijksoverheid.nl"
        # Also skip cross-validation if the found page is a JS shell (e.g. open.overheid.nl/details/)
        found_page_title_for_cross = (found_scraped or {}).get("dct:title") or ""
        found_page_words = set(found_page_title_for_cross.lower().split())
        original_words_set = set(original_title.lower().split())
        found_is_js_shell = (found_page_title_for_cross and len(found_page_words) <= 5
                             and not (found_page_words & original_words_set))
        if original_title and not existing_is_rijksoverheid and not found_is_js_shell:
            existing_html, _ = _fetch_page(existing_url, no_cache=False)
            if existing_html and found_scraped:
                existing_scraped = _extract_metadata(existing_html, existing_url)
                existing_page_title = existing_scraped.get("dct:title") or ""
                found_page_title = found_scraped.get("dct:title") or ""
                cross_sim = _title_similarity(existing_page_title, found_page_title)
                if cross_sim < 0.25:
                    # Found page and existing page describe different things — reject
                    return {
                        "discovery_status": "alternative",
                        "discovery_url": found_url,
                        "discovery_source": source,
                        "discovery_confidence": "low",
                        **_model_info,
                    }

        return {
            "discovery_status": "improved",
            "discovery_url": found_url,
            "discovery_url__original": existing_url,
            "discovery_source": source,
            "discovery_confidence": confidence,
            "dcat:landingPage": found_url,
            **_model_info,
        }

    return {
        "discovery_status": "alternative",
        "discovery_url": found_url,
        "discovery_source": source,
        "discovery_confidence": confidence,
        **_model_info,
    }
