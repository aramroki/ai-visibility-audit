"""AI Visibility & Conversion Audit — FastAPI app (Hackmas entry)."""

from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any

import requests
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from pydantic import BaseModel

from auditor import Audit, render_report, run_audit

BASE_DIR = Path(__file__).resolve().parent
ORDERS_FILE = BASE_DIR / "orders.json"
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(title="AI Visibility & Conversion Audit")


class SecurityHeaders(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
        )
        return resp


app.add_middleware(SecurityHeaders)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

_RATE: dict[str, list[float]] = {}
ORDERS_RETENTION_SEC = 90 * 24 * 3600  # Privacy policy: delete order records after 90 days
_ORDERS: dict[str, dict[str, Any]] = json.loads(ORDERS_FILE.read_text(encoding="utf-8")) if ORDERS_FILE.exists() else {}


def purge_old_orders():
    """Enforce the 90-day retention promised in /privacy."""
    cutoff = time.time() - ORDERS_RETENTION_SEC
    for key in list(_ORDERS.keys()):
        val = _ORDERS[key]
        if key == "_processed_webhooks":
            if isinstance(val, dict):
                for wid, ts in list(val.items()):
                    if isinstance(ts, (int, float)) and ts < cutoff:
                        del val[wid]
            continue
        created = val.get("created") if isinstance(val, dict) else None
        if isinstance(created, (int, float)) and created < cutoff:
            del _ORDERS[key]


purge_old_orders()


def save_orders():
    purge_old_orders()
    ORDERS_FILE.write_text(json.dumps(_ORDERS, indent=1, ensure_ascii=False), encoding="utf-8")


def dodo_config():
    key = os.getenv("DODO_API_KEY", "").strip()
    host = "https://test.dodopayments.com" if key.startswith("dodo_test_") else "https://live.dodopayments.com"
    return key, host


def safe_url(url: str) -> str:
    """Basic guard against oversized input and internal/metadata hosts."""
    import ipaddress
    import urllib.parse
    u = (url or "").strip()
    if not u or len(u) > 500:
        raise HTTPException(400, "Please enter a website URL under 500 characters.")
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    host = (urllib.parse.urlparse(u).hostname or "").lower()
    if not host or "." not in host:
        raise HTTPException(400, "That doesn't look like a valid website URL.")
    blocked = ("localhost", "127.0.0.1", "0.0.0.0", "::1", "169.254.169.254")
    if host in blocked or host.endswith(".local") or host.startswith(("10.", "192.168.", "169.254.")) \
            or host.startswith("172.") and 16 <= int(host.split(".")[1] or 0) <= 31:
        raise HTTPException(400, "Public websites only.")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise HTTPException(400, "Public websites only.")
    except ValueError:
        pass
    return u


def rate_limit(request: Request, max_per_hour: int = 8):
    ip = request.client.host if request.client else "unknown"
    now = time.time()
    bucket = [t for t in _RATE.get(ip, []) if now - t < 3600]
    if len(bucket) >= max_per_hour:
        raise HTTPException(429, "Too many checks this hour. Try again later.")
    bucket.append(now)
    _RATE[ip] = bucket


class CheckRequest(BaseModel):
    url: str
    plan: str = "single"  # single | deep


@app.get("/", response_class=HTMLResponse)
def index():
    return (STATIC_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/api/health")
def health():
    return {"ok": True, "context_key": bool(os.getenv("CONTEXT_DEV_API_KEY") or os.getenv("CONTEXT_API_KEY")), "dodo_key": bool(os.getenv("DODO_API_KEY"))}


@app.post("/api/preview")
def preview(req: CheckRequest, request: Request):
    rate_limit(request)
    url = safe_url(req.url)
    try:
        audit = run_audit(url)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    return {
        "url": audit.url,
        "domain": audit.domain,
        "score": audit.score,
        "grade": audit.grade,
        "top_issues": [
            {"title": c.title, "status": c.status, "detail": c.detail, "fix": c.fix}
            for c in audit.top_issues
        ],
        "competitors": audit.competitors,
        "data_sources": audit.data_sources,
        "token": _token(audit.url, req.plan),
    }


def _token(url: str, plan: str) -> str:
    return hashlib.sha256(f"{url}|{plan}|{secrets.token_hex(8)}".encode()).hexdigest()[:24]


@app.post("/api/checkout")
def checkout(req: CheckRequest, request: Request):
    rate_limit(request, 12)
    url = safe_url(req.url)
    req = CheckRequest(url=url, plan=req.plan)
    key, host = dodo_config()
    product_id = os.getenv("DODO_PRODUCT_DEEP" if req.plan == "deep" else "DODO_PRODUCT_SINGLE", "").strip()
    if not key or not product_id:
        return {"mode": "demo", "message": "Dodo Payments not configured yet; preview mode only.", "checkout_url": None}
    try:
        audit = run_audit(req.url)
    except (ValueError, RuntimeError) as e:
        raise HTTPException(400, str(e))
    token = _token(audit.url, req.plan)
    _ORDERS[token] = {"status": "pending", "url": audit.url, "plan": req.plan, "created": time.time()}
    save_orders()
    public_base = os.getenv("PUBLIC_BASE_URL", str(request.base_url).rstrip("/"))
    body = {
        "product_cart": [{"product_id": product_id, "quantity": 1}],
        "return_url": f"{public_base}/report/{token}",
        "metadata": {"audit_token": token, "site_url": audit.url, "plan": req.plan},
    }
    r = requests.post(f"{host}/checkouts", json=body, headers={"Authorization": f"Bearer {key}"}, timeout=25)
    if r.status_code >= 400:
        raise HTTPException(502, f"Dodo checkout error {r.status_code}: {r.text[:200]}")
    data = r.json()
    sid = data.get("session_id")
    if sid:
        _ORDERS[f"_session_{sid}"] = {"token": token, "created": time.time()}
        save_orders()
    return {"mode": "live", "checkout_url": data.get("checkout_url"), "token": token, "session_id": sid}


def _verify_standard_webhook(raw: bytes, headers) -> bool:
    """Standard Webhooks spec used by Dodo Payments."""
    secret = os.getenv("DODO_WEBHOOK_SECRET", "").strip()
    if not secret:
        return True  # not configured yet (test/demo)
    wid = headers.get("webhook-id", "")
    ts = headers.get("webhook-timestamp", "")
    sig_header = headers.get("webhook-signature", "")
    if not (wid and ts and sig_header):
        return False
    try:
        if abs(time.time() - int(ts)) > 300:
            return False
    except ValueError:
        return False
    key = secret[6:] if secret.startswith("whsec_") else secret
    try:
        signing_key = base64.b64decode(key)
    except Exception:
        signing_key = key.encode()
    signed_content = f"{wid}.{ts}.".encode() + raw
    expected = base64.b64encode(hmac.new(signing_key, signed_content, hashlib.sha256).digest()).decode()
    return any(hmac.compare_digest(expected, part.split(",", 1)[1].strip())
               for part in sig_header.split() if part.startswith("v1,"))


@app.post("/api/webhook/dodo")
async def dodo_webhook(request: Request):
    raw = await request.body()
    if not _verify_standard_webhook(raw, request.headers):
        raise HTTPException(401, "Invalid webhook signature")
    try:
        event = json.loads(raw.decode("utf-8", "ignore"))
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    wid = request.headers.get("webhook-id", "")
    if wid and wid in _ORDERS.get("_processed_webhooks", {}):
        return {"ok": True, "duplicate": True}
    data = event.get("data") or {}
    meta = data.get("metadata") or {}
    token = meta.get("audit_token")
    if not token:
        for sid_key in ("checkout_session_id", "session_id"):
            sid = data.get(sid_key)
            if sid and f"_session_{sid}" in _ORDERS:
                token = _ORDERS[f"_session_{sid}"]["token"]
                break
    status = str(event.get("type") or data.get("status") or "")
    if token and token in _ORDERS and any(s in status.lower() for s in ("succeeded", "paid")):
        _ORDERS[token]["status"] = "paid"
        _ORDERS[token]["payment_id"] = data.get("payment_id") or data.get("id")
    if wid:
        _ORDERS.setdefault("_processed_webhooks", {})[wid] = time.time()
    save_orders()
    return {"ok": True}


@app.get("/report/{token}", response_class=HTMLResponse)
def report(token: str):
    order = _ORDERS.get(token)
    demo_mode = not os.getenv("DODO_API_KEY", "").strip()
    if order and order.get("status") not in ("paid",) and not demo_mode:
        return HTMLResponse("<h2>Payment not confirmed yet</h2><p>If you just paid, wait a few seconds or contact support.</p>", status_code=402)
    url = order["url"] if order else ""
    plan = order.get("plan", "single") if order else "single"
    if not url:
        raise HTTPException(404, "Report not found")
    try:
        audit: Audit = run_audit(url)
    except (ValueError, RuntimeError) as e:
        raise HTTPException(502, str(e))
    return HTMLResponse(render_report(audit, plan))


@app.get("/sample-report", response_class=HTMLResponse)
def sample_report():
    """Always-available static sample report (no API call, no credit use)."""
    return HTMLResponse((STATIC_DIR / "sample-report.html").read_text(encoding="utf-8"))


@app.get("/demo-report", response_class=HTMLResponse)
def demo_report(url: str = "https://example.com"):
    try:
        audit = run_audit(url)
    except (ValueError, RuntimeError):
        return sample_report()
    return HTMLResponse(render_report(audit, "single"))


def _admin_auth(request: Request):
    token = os.getenv("ADMIN_TOKEN", "").strip()
    if token and request.query_params.get("token") != token:
        raise HTTPException(403, "Invalid admin token")
    if not token and request.client and request.client.host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(403, "Set ADMIN_TOKEN to access admin from the internet")


@app.get("/sitemap.xml")
def sitemap(request: Request):
    base = os.getenv("PUBLIC_BASE_URL", str(request.base_url).rstrip("/"))
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>{base}/</loc></url><url><loc>{base}/refund</loc></url><url><loc>{base}/privacy</loc></url><url><loc>{base}/terms</loc></url><url><loc>{base}/sample-report</loc></url></urlset>'
    return Response(content=xml, media_type="application/xml")


@app.get("/robots.txt")
def robots(request: Request):
    base = os.getenv("PUBLIC_BASE_URL", str(request.base_url).rstrip("/"))
    return Response(content=f"User-agent: *\nAllow: /\nSitemap: {base}/sitemap.xml\n", media_type="text/plain")


@app.get("/refund", response_class=HTMLResponse)
def refund():
    return HTMLResponse("""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Refund policy</title>
<style>body{font:16px/1.6 system-ui;max-width:700px;margin:40px auto;padding:0 20px;color:#0f172a}</style></head><body>
<h1>Refund policy</h1><p>If our automated scan cannot produce a complete 12-point report for the submitted URL,
we issue a full refund. Because the report is generated and delivered immediately after payment, all other sales are final.
For help before or after buying, email <strong><a href="mailto:aramrokofficial@gmail.com">aramrokofficial@gmail.com</a></strong>, message <strong>@ArOk430039 on X</strong>, or use the support address printed on your receipt and include your order ID.</p>
<p><a href="/">Back to the audit</a> · <a href="/terms">Terms</a> · <a href="/privacy">Privacy</a></p></body></html>""")


@app.get("/privacy", response_class=HTMLResponse)
def privacy():
    return HTMLResponse("""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Privacy policy</title>
<style>body{font:16px/1.6 system-ui;max-width:700px;margin:40px auto;padding:0 20px;color:#0f172a}</style></head><body>
<h1>Privacy policy</h1>
<p><strong>Seller:</strong> AI Visibility Audit, operated by Amir Aitkhozhin (individual, Kazakhstan).</p>
<p><strong>What we collect:</strong> only the website URL you enter and basic payment confirmation from our payment provider (order ID, amount, date). We do not ask for your email address and we do not store card details — payments are handled entirely by Dodo Payments.</p>
<p><strong>Why:</strong> to generate and deliver your report, and to process refunds or support requests.</p>
<p><strong>How long we keep it:</strong> anonymized order records are deleted automatically after 90 days. Submitted URLs are used only to run the scan; we do not sell them or share them with anyone except our web-data provider Context.dev.</p>
<p><strong>Questions:</strong> email <strong><a href="mailto:aramrokofficial@gmail.com">aramrokofficial@gmail.com</a></strong> or message <strong>@ArOk430039 on X</strong>.</p>
<p><a href="/">Back to the audit</a> · <a href="/terms">Terms</a> · <a href="/refund">Refund policy</a></p></body></html>""")


@app.get("/terms", response_class=HTMLResponse)
def terms():
    return HTMLResponse("""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Terms of service</title>
<style>body{font:16px/1.6 system-ui;max-width:700px;margin:40px auto;padding:0 20px;color:#0f172a}</style></head><body>
<h1>Terms of service</h1>
<p><strong>Seller:</strong> AI Visibility Audit, operated by Amir Aitkhozhin (individual, Kazakhstan).</p>
<p><strong>What you buy:</strong> a self-serve digital audit report for one website URL — not consulting, agency work, or ongoing client services.</p>
<p><strong>Delivery:</strong> right after payment you are redirected to your report page — that page's URL is your private link. The $29 12-Point Audit is ready in about 90 seconds and can be printed or saved as PDF; it is a one-time report. The $79 3-Page Deep Audit covers up to 3 pages and <strong>includes a 30-day recheck</strong>: bookmark your private link and open the same URL within 30 days to re-run a fresh scan of your site and verify your fixes. The 30-day recheck is included only with the $79 plan. No email is collected or required; if you lose the link, write to us and we will resend it after verifying your order ID.</p>
<p><strong>Refunds:</strong> see our <a href="/refund">Refund policy</a> — if the scan fails, we refund you in full.</p>
<p><strong>Contact before buying:</strong> email <strong><a href="mailto:aramrokofficial@gmail.com">aramrokofficial@gmail.com</a></strong> or message <strong>@ArOk430039 on X</strong>.</p>
<p><a href="/">Back to the audit</a> · <a href="/privacy">Privacy policy</a></p></body></html>""")


@app.get("/admin", response_class=HTMLResponse)
def admin(request: Request):
    _admin_auth(request)
    orders = {k: v for k, v in _ORDERS.items() if not k.startswith("_")}
    paid = [o for o in orders.values() if o.get("status") == "paid"]
    revenue = sum(79 if o.get("plan") == "deep" else 29 for o in paid)
    rows = "".join(
        f"<tr><td>{o.get('created', 0):.0f}</td><td>{o.get('url', '')}</td><td>{o.get('plan', '')}</td>"
        f"<td>{o.get('status', '')}</td><td>{o.get('payment_id', '')}</td></tr>"
        for o in sorted(orders.values(), key=lambda x: x.get("created", 0), reverse=True)
    )
    return f"""<!doctype html><html><head><meta charset="utf-8"><title>Hackmas orders</title>
<style>body{{font:15px system-ui;padding:24px;max-width:1000px;margin:auto}}table{{border-collapse:collapse;width:100%}}
td,th{{border:1px solid #e2e8f0;padding:8px;text-align:left;font-size:13px}}h1{{font-size:22px}}</style></head><body>
<h1>Orders &amp; contest profit tracker</h1>
<p>Paid orders: <strong>{len(paid)}</strong> · Gross revenue approx: <strong>${revenue}</strong> · All sessions: {len(_ORDERS)}
 · <a href="/admin/export.csv?token={request.query_params.get('token', '')}">Export CSV for judges</a></p>
<table><tr><th>Created (epoch)</th><th>Site URL</th><th>Plan</th><th>Status</th><th>Payment ID</th></tr>{rows}</table>
</body></html>"""


@app.get("/admin/export.csv")
def admin_export(request: Request):
    _admin_auth(request)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["token", "created_epoch", "site_url", "plan", "status", "payment_id"])
    for token, o in _ORDERS.items():
        if token.startswith("_"):
            continue
        w.writerow([token, o.get("created", ""), o.get("url", ""), o.get("plan", ""), o.get("status", ""), o.get("payment_id", "")])
    return Response(content=buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=hackmas-orders.csv"})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="127.0.0.1", port=int(os.getenv("PORT", "8000")), reload=True)
