"""AI Visibility & Conversion Audit engine powered by Context.dev."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

CONTEXT_BASE = "https://api.context.dev/v1"
CACHE_TTL = 6 * 3600
_CACHE: dict[str, tuple[float, Any]] = {}


@dataclass
class Check:
    id: str
    title: str
    status: str  # pass | warn | fail
    points: int
    max_points: int
    detail: str
    fix: str
    prompt: str = ""


@dataclass
class Audit:
    url: str
    domain: str
    score: int
    grade: str
    checks: list[Check] = field(default_factory=list)
    competitors: list[dict[str, str]] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    data_sources: list[str] = field(default_factory=list)

    @property
    def top_issues(self) -> list[Check]:
        return sorted([c for c in self.checks if c.status != "pass"], key=lambda c: (c.points / max(c.max_points, 1)))[:3]


class ContextClient:
    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or (os.getenv("CONTEXT_DEV_API_KEY") or os.getenv("CONTEXT_API_KEY") or "").strip()
        self._usage_checked = 0
        self._check_credits()

    def _check_credits(self):
        """Fall back to free keyless endpoints when the key has no credits left."""
        if not self.api_key or time.time() - self._usage_checked < 600:
            return
        self._usage_checked = time.time()
        try:
            req = urllib.request.Request(
                CONTEXT_BASE + "/org/usage",
                headers={"Authorization": f"Bearer {self.api_key}", "User-Agent": "AI-Visibility-Audit/1.0"},
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                usage = json.loads(r.read().decode("utf-8", "ignore"))
            if "credits_remaining" in usage and usage["credits_remaining"] <= 0:
                self.api_key = ""  # keyless mode: /web/scrape + /search still work free
        except Exception:
            pass

    def _request(self, method: str, path: str, body: dict | None = None, use_cache: bool = True):
        key = f"{method}:{path}:{json.dumps(body, sort_keys=True) if body else ''}"
        if use_cache and key in _CACHE:
            ts, value = _CACHE[key]
            if time.time() - ts < CACHE_TTL:
                return value
        data = json.dumps(body).encode() if body is not None else None
        headers = {"User-Agent": "AI-Visibility-Audit/1.0"}
        if data:
            headers["Content-Type"] = "application/json"
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(CONTEXT_BASE + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                result = json.loads(r.read().decode("utf-8", "ignore"))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(2.5)
                try:
                    with urllib.request.urlopen(req, timeout=30) as r:
                        result = json.loads(r.read().decode("utf-8", "ignore"))
                except Exception as e2:
                    result = {"_error": 429, "_message": f"Context.dev rate limit: {str(e2)[:120]}"}
            else:
                result = {"_error": e.code, "_message": e.read().decode("utf-8", "ignore")[:300]}
        except Exception as e:
            result = {"_error": 0, "_message": str(e)[:200]}
        if use_cache and not isinstance(result, dict) or (isinstance(result, dict) and "_error" not in result):
            _CACHE[key] = (time.time(), result)
        return result

    def scrape(self, url: str) -> dict:
        return self._request("POST", "/web/scrape", {"url": url, "formats": {"markdown": True, "html": True}})

    def search(self, query: str) -> dict:
        return self._request("POST", "/search", {"query": query[:480]})

    def map_urls(self, domain: str) -> dict:
        if not self.api_key:
            return {}
        return self._request("GET", f"/web/urls?domain={urllib.parse.quote(domain)}&limit=50")

    def brand(self, domain: str) -> dict:
        if not self.api_key:
            return {}
        return self._request("POST", "/brand", {"type": "by_domain", "domain": domain})


def normalize_url(raw: str) -> tuple[str, str]:
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("Please enter a website URL.")
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    p = urllib.parse.urlparse(raw)
    host = (p.hostname or "").lower()
    if not host or "." not in host:
        raise ValueError("That doesn't look like a valid website URL.")
    if host in ("localhost", "127.0.0.1", "0.0.0.0") or host.endswith(".local") or host.startswith("192.168."):
        raise ValueError("Public websites only.")
    # Normalize root URLs with a trailing slash to avoid split caches / redirects
    p = urllib.parse.urlparse(raw)
    if p.path in ("", "/"):
        raw = f"{p.scheme}://{p.netloc}/"
    domain = host[4:] if host.startswith("www.") else host
    return raw, domain


def _text_of(node: Any) -> str:
    if isinstance(node, dict) and node.get("success") is not False:
        return str(node.get("data") or "")
    return ""


def _status(pts: int, mx: int) -> str:
    ratio = pts / mx if mx else 0
    return "pass" if ratio >= 0.75 else ("warn" if ratio >= 0.4 else "fail")


def _mk(cid, title, pts, mx, detail, fix, prompt=""):
    return Check(cid, title, _status(pts, mx), pts, mx, detail, fix, prompt)


def run_audit(raw_url: str) -> Audit:
    url, domain = normalize_url(raw_url)
    client = ContextClient()
    sources = ["Context.dev /web/scrape", "Context.dev /search"]
    scraped = client.scrape(url)
    if scraped.get("_error"):
        raise RuntimeError(f"Could not scan that site (Context.dev error {scraped.get('_error')}). Check the URL and try again.")

    html_text = _text_of(scraped.get("html"))
    markdown = _text_of(scraped.get("markdown"))
    meta = scraped.get("metadata") or {}
    page_title = str(meta.get("title") or "")
    h1s = re.findall(r"<h1[^>]*>(.*?)</h1>", html_text, re.I | re.S)
    h1 = re.sub(r"<[^>]+>", "", h1s[0]).strip() if h1s else ""
    h2s = re.findall(r"<h2[^>]*>(.*?)</h2>", html_text, re.I | re.S)
    desc_m = re.search(r'<meta\s+name=["\']description["\']\s+content=["\'](.*?)["\']', html_text, re.I | re.S)
    meta_desc = html.unescape(desc_m.group(1)).strip() if desc_m else ""
    canonical = bool(re.search(r'<link[^>]+rel=["\']canonical["\']', html_text, re.I))
    viewport = bool(re.search(r'<meta[^>]+name=["\']viewport["\']', html_text, re.I))
    jsonld = re.findall(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', html_text, re.I | re.S)
    schema_types = set()
    for block in jsonld:
        for t in re.findall(r'"@type"\s*:\s*"([^"]+)"', block):
            schema_types.add(t)
    imgs = re.findall(r"<img\b[^>]*>", html_text, re.I | re.S)
    imgs_with_alt = [i for i in imgs if re.search(r'\balt\s*=\s*["\'][^"\']{3,}["\']', i, re.I)]
    scripts = re.findall(r"<script\b[^>]*>", html_text, re.I | re.S)
    ext_scripts = [s for s in scripts if re.search(r'\bsrc\s*=', s, re.I)]
    clean_for_phone = re.sub(r"data:image/svg\+xml[^'\"]*|<svg.*?</svg>", " ", html_text, flags=re.I | re.S)
    has_phone = any(len(re.sub(r"\D", "", c)) >= 9
                    for c in re.findall(r"(?:tel:|\+?\d[\d\s\-().]{8,}\d)", clean_for_phone))
    email_matches = re.findall(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}", html_text, re.I)
    contact_email = next((m for m in email_matches if not any(x in m.lower() for x in ("example.com", "wixpress", "sentry", "schema.org", "domain.com", "email.com"))), "")
    has_email = bool(contact_email or re.search(r"\b(support:|contact support|help center)\b", html_text, re.I))
    has_address = bool(re.search(r"\b(address|street|avenue|road|postcode|zip|suite|worldwide|online delivery|instant delivery)\b", html_text, re.I))
    cta_hits = re.findall(r"\b(book now|get a quote|request a quote|call us|contact us|free estimate|schedule|get started|enquire|book online|get in touch|buy now|buy \d?-?page|get full report|get report|run free|start audit)\b", html_text + " " + markdown, re.I)
    faq_hits = bool(re.search(r"\b(faq|frequently asked|how much|how do i|what is)\b", html_text + " " + markdown, re.I))
    words = len(re.findall(r"\w+", markdown or html_text))
    robots_noindex = bool(re.search(r'<meta[^>]+name=["\']robots["\'][^>]+content=["\'][^"\']*noindex', html_text, re.I))

    urls_data = client.map_urls(domain)
    total_urls = 0
    if urls_data and not urls_data.get("_error"):
        sources.append("Context.dev /web/urls")
        total_urls = len(urls_data.get("urls") or [])
    sm = client.scrape(f"https://{domain}/sitemap.xml")
    sm_body = (_text_of(sm.get("html")) + _text_of(sm.get("markdown"))).lower()
    sitemap_found = ("<urlset" in sm_body or "<sitemapindex" in sm_body)
    brand_data = client.brand(domain)
    brand_info = ""
    if brand_data and not brand_data.get("_error"):
        sources.append("Context.dev /brand")
        brand_info = json.dumps(brand_data, ensure_ascii=False)[:400]

    search_query = f"{page_title or domain.replace('-', ' ')} official services"
    search_data = client.search(search_query)
    results = (search_data.get("results") or []) if not search_data.get("_error") else []
    competitors = []
    for r in results:
        u = str(r.get("url") or "")
        if u and domain not in urllib.parse.urlparse(u).netloc and len(competitors) < 3:
            competitors.append({"url": u, "title": str(r.get("title") or "")[:120], "description": str(r.get("description") or "")[:180]})

    checks = []
    # 1. Entity clarity
    brand_word = domain.split(".")[0].replace("-", " ").lower()
    # Strip auto-generated hosting suffixes (e.g. my-app-z6jb.onrender.com)
    if domain.endswith((".onrender.com", ".vercel.app", ".netlify.app", ".pages.dev")):
        brand_word = re.sub(r"\s+[a-z0-9]{4,6}$", "", brand_word)
    entity_ok = bool(brand_word and (brand_word in (page_title + " " + h1).lower())) and bool(h1)
    checks.append(_mk("entity", "AI entity clarity", 10 if entity_ok else 3, 10,
        f"Brand token '{brand_word}' {'appears' if entity_ok else 'was not found'} in title/H1. Title: {page_title[:110] or '(missing)'}. H1: {h1[:110] or '(missing)'}.",
        "Put your exact business name + primary service + city in both the <title> and one single H1 so AI assistants can identify your entity unambiguously.",
        "Rewrite my homepage <title> and H1 so they clearly state: [business name], [main service], [city]. Keep under 60 and 70 characters."))
    # 2. Schema — points match the exact advice (LocalBusiness + FAQPage)
    has_local_business = "LocalBusiness" in schema_types
    has_faq_schema = "FAQPage" in schema_types
    schema_pts = (4 if schema_types else 0) + (3 if has_local_business else 0) + (3 if has_faq_schema else 0)
    checks.append(_mk("schema", "Structured data / Schema.org", schema_pts, 10,
        f"Detected JSON-LD types: {', '.join(sorted(schema_types)) or 'none'}. "
        f"LocalBusiness: {has_local_business}; FAQPage: {has_faq_schema}.",
        "Add JSON-LD for LocalBusiness (name, address, telephone, openingHours, service area) plus FAQPage and BreadcrumbList.",
        "Generate valid JSON-LD LocalBusiness + FAQPage + BreadcrumbList markup for this website URL: " + url))
    # 3. Meta — identical thresholds in check and advice
    desc_ok = 140 <= len(meta_desc) <= 160
    title_ok = 50 <= len(page_title) <= 60
    checks.append(_mk("meta", "Title & meta description", (5 if title_ok else 1) + (5 if desc_ok else 0), 10,
        f"Title length {len(page_title)} chars (target 50–60): {'ok' if title_ok else 'outside target'}; "
        f"description length {len(meta_desc)} chars (target 140–160): {'ok' if desc_ok else 'missing or outside target'}.",
        "Write a 50–60 char title and a 140–160 char description with your main service, location and a clear benefit.",
        "Write an SEO title (55 chars) and meta description (150 chars) for " + url))
    # 4. Headings
    h_pts = (5 if h1 and len(h1s) == 1 else (2 if h1 else 0)) + (5 if len(h2s) >= 2 else 1)
    checks.append(_mk("headings", "Heading hierarchy", h_pts, 10,
        f"H1 count: {len(h1s)}; H2 count: {len(h2s)}.",
        "Use exactly one H1 and descriptive H2s that answer the questions buyers actually ask.",
        "Propose an H1 + 6 H2 headings for " + url + " based on buyer questions."))
    # 5. Image alt
    alt_ratio = (len(imgs_with_alt) / len(imgs)) if imgs else 0.5
    checks.append(_mk("alt", "Image alt-text coverage", round(alt_ratio * 10), 10,
        f"{len(imgs_with_alt)} of {len(imgs)} images have descriptive alt text ({round(alt_ratio*100)}%).",
        "Add descriptive alt text that mentions the service/location, not filenames.",
        "Write descriptive alt text for all images on " + url))
    # 6. Trust — 2 points per actually found signal, no rounded-up 10/10
    has_policy = bool(re.search(r"\b(refund policy|privacy policy|terms of service|terms)\b", html_text, re.I))
    trust_signals = sum([has_phone, bool(contact_email), has_policy, has_address, url.startswith("https://")])
    trust = trust_signals * 2
    checks.append(_mk("trust", "Contact & trust signals", trust, 10,
        f"Phone: {has_phone}, email: {bool(contact_email)}, refund/privacy policy: {has_policy}, "
        f"address/service area: {has_address}, HTTPS: {url.startswith('https://')} ({trust_signals}/5 signals found).",
        "Show a phone number, a real email, a refund/privacy policy, an address or service area, and HTTPS.",
        "List the exact trust elements missing on " + url + " and where to place them."))
    # 7. CTA — displayed list always equals the counted phrases
    cta_unique = sorted(set(x.lower() for x in cta_hits))
    cta_pts = min(10, 4 * len(cta_unique))
    checks.append(_mk("cta", "Conversion calls to action", cta_pts, 10,
        f"Found {len(cta_unique)} distinct CTA phrases: {', '.join(cta_unique) or 'none'}.",
        "Add one primary action (call / book / get quote) in the header, hero and after each service section.",
        "Suggest 3 specific CTA button labels for " + url))
    # 8. Mobile
    mobile_pts = 7 if viewport else 0
    if len(ext_scripts) <= 10:
        mobile_pts = min(10, mobile_pts + 3)
    checks.append(_mk("mobile", "Mobile & viewport readiness", mobile_pts, 10,
        f"Viewport meta: {viewport}; external script tags: {len(ext_scripts)}.",
        "Ensure viewport meta, responsive layouts and minimal blocking scripts on mobile.",
        "Identify mobile usability problems in the HTML of " + url))
    # 9. Weight
    kb = len(html_text.encode("utf-8", "ignore")) / 1024
    perf_pts = 10 if kb < 120 else (6 if kb < 300 else 2)
    checks.append(_mk("perf", "Page weight basics", perf_pts, 10,
        f"HTML size ~{kb:.0f} KB, {len(scripts)} total script tags.",
        "Compress images (WebP), defer non-critical scripts, and eliminate unused libraries.",
        "Give a 5-step performance checklist for " + url))
    # 10. Indexability
    idx = 5 if canonical and not robots_noindex else (3 if not robots_noindex else 0)
    if total_urls >= 5 or sitemap_found:
        idx = min(10, idx + 5)
    elif total_urls:
        idx = min(10, idx + 2)
    checks.append(_mk("index", "Indexability & site footprint", idx, 10,
        f"Canonical: {canonical}; noindex: {robots_noindex}; XML sitemap: {sitemap_found or 'not detected'}; mapped URLs: {total_urls if total_urls else ('sitemap detected' if sitemap_found else 'not mapped')}.",
        "Set a canonical URL, keep noindex off public pages, and publish an XML sitemap.",
        "Write a robots.txt and sitemap.xml plan for " + domain))
    # 11. Answerability
    ans_pts = (4 if faq_hits else 0) + (6 if words >= 500 else (3 if words >= 200 else 0))
    checks.append(_mk("answers", "AI answerability & content depth", ans_pts, 10,
        f"Visible text ~{words} words; FAQ / question-style phrases: {faq_hits}.",
        "Add concise Q&A blocks with direct answers (40–60 words) that AI assistants can quote.",
        "Draft 5 FAQ question+answer pairs for " + url + " using only facts visible on the site."))
    # 12. Search visibility: 0 points if the audited domain is absent; competitors are informational only
    own_in_results = any(domain in urllib.parse.urlparse(str(r.get("url") or "")).netloc for r in results)
    vis_pts = 6 if own_in_results else 0
    checks.append(_mk("visibility", "Search visibility", vis_pts, 10,
        f"Audited domain {'appears' if own_in_results else 'did NOT appear'} in {len(results)} results for '{search_query[:60]}'. "
        f"Competitors found (informational, no points): {len(competitors)}.",
        "Compare your entity and service descriptions against top-ranking local competitors; close the specific gaps above.",
        "Compare " + url + " with these competitors and list 5 concrete content gaps: " + ", ".join(c["url"] for c in competitors)))

    max_total = sum(c.max_points for c in checks) or 100
    score = round(sum(c.points for c in checks) * 100 / max_total)
    grade = "Strong" if score >= 75 else ("Needs work" if score >= 50 else "At risk")
    return Audit(
        url=url,
        domain=domain,
        score=score,
        grade=grade,
        checks=checks,
        competitors=competitors,
        summary={"title": page_title, "h1": h1, "meta_description": meta_desc, "schema_types": sorted(schema_types),
                 "mapped_urls": total_urls, "word_count": words, "brand_data": bool(brand_info), "html_kb": round(kb, 1),
                 "contact_email": contact_email},
        data_sources=sources,
    )


def render_report(audit: Audit, plan: str = "single") -> str:
    e = html.escape
    rows = []
    for c in audit.checks:
        badge = {"pass": ("#16a34a", "PASS"), "warn": ("#d97706", "WARN"), "fail": ("#dc2626", "FAIL")}[c.status]
        rows.append(f"""
        <div class="check">
          <div class="check-head"><span class="badge" style="background:{badge[0]}">{badge[1]}</span>
          <h3>{e(c.title)}</h3><span class="pts">{c.points}/{c.max_points}</span></div>
          <p class="detail">{e(c.detail)}</p>
          <p class="fix"><strong>Fix:</strong> {e(c.fix)}</p>
        </div>""")
    comp_rows = "".join(f"<li><a href='{e(c['url'])}' target='_blank' rel='noopener'>{e(c['title'] or c['url'])}</a></li>" for c in audit.competitors) or "<li>No competitor pages returned.</li>"
    fixes_hour = [c for c in audit.checks if c.status == "fail"][:3]
    fix_list = "".join(f"<li>{e(c.title)} — {e(c.fix)}</li>" for c in fixes_hour)
    prompts = "".join(f"<li><code>{e(c.prompt)}</code></li>" for c in audit.checks if c.prompt and c.status != "pass")
    plan_label = "3-Page Deep Audit + 30-Day Recheck" if plan == "deep" else "12-Point Audit"
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Audit report — {e(audit.domain)}</title><style>
body{{font:16px/1.6 system-ui,-apple-system,Segoe UI,sans-serif;color:#111827;max-width:860px;margin:0 auto;padding:36px 22px;background:#f8fafc}}
header{{background:#0f172a;color:#fff;border-radius:16px;padding:28px 30px;margin-bottom:26px}}
h1{{margin:0 0 6px;font-size:26px}} h2{{font-size:20px;margin:34px 0 12px}} h3{{margin:0;font-size:16px}}
.sub{{color:#cbd5e1}} .score{{font-size:46px;font-weight:800;color:#38bdf8}}
.card{{background:#fff;border:1px solid #e2e8f0;border-radius:12px;padding:18px 20px;margin:12px 0}}
.check-head{{display:flex;align-items:center;gap:10px}} .pts{{margin-left:auto;font-weight:700;color:#475569}}
.badge{{color:#fff;font-size:11px;font-weight:700;padding:3px 8px;border-radius:6px;letter-spacing:.05em}}
.detail{{color:#475569;margin:8px 0 4px;font-size:14px}} .fix{{margin:0;font-size:14px}}
code{{background:#f1f5f9;padding:2px 6px;border-radius:4px;font-size:13px;word-break:break-word}}
a{{color:#0284c7}} footer{{color:#64748b;font-size:13px;margin-top:36px;border-top:1px solid #e2e8f0;padding-top:14px}}
.btn{{float:right;background:#fff;color:#0f172a;border:0;border-radius:8px;padding:9px 14px;font-weight:700;cursor:pointer;font-size:13px}}
@media print{{body{{background:#fff}} header{{background:#0f172a !important;-webkit-print-color-adjust:exact}} .btn{{display:none}}}}
</style></head><body>
<header><button class="btn" onclick="window.print()">Print / Save as PDF</button>
<div class="sub">AI VISIBILITY &amp; CONVERSION AUDIT · {e(plan_label)}</div>
<h1>{e(audit.domain)}</h1><div class="score">{audit.score}/100 <span style="font-size:16px;color:#e2e8f0">· {e(audit.grade)}</span></div>
<div class="sub">Generated with live web data from Context.dev · {e(audit.url)}</div></header>
<div class="card"><h2>Your 1-hour priority fixes</h2><ol>{fix_list or '<li>No critical failures — focus on the WARN items below.</li>'}</ol></div>
<h2>12-point breakdown</h2>{''.join(rows)}
<h2>Competitor snapshot</h2><div class="card"><ul>{comp_rows}</ul></div>
<h2>Copy-paste prompts for your developer or AI coding tool</h2><div class="card"><ul>{prompts}</ul></div>
<footer>{'Bookmark this page URL: it is your private report link and re-runs a fresh scan when opened within 30 days (3-Page Deep Audit only). ' if plan == 'deep' else ''}Print / Save as PDF with Ctrl/Cmd+P.<br>Data sources: {e(', '.join(audit.data_sources))}. Pricing: $29 single report / $79 deep audit.</footer>
</body></html>"""
