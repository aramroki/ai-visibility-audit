"""AI Visibility & Conversion Audit — FastAPI app (Hackmas entry)."""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

import requests
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from auditor import Audit, render_report, run_audit

BASE_DIR = Path(__file__).resolve().parent
ORDERS_FILE = BASE_DIR / "orders.json"
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(title="AI Visibility & Conversion Audit")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

_RATE: dict[str, list[float]] = {}
_ORDERS: dict[str, dict[str, Any]] = json.loads(ORDERS_FILE.read_text(encoding="utf-8")) if ORDERS_FILE.exists() else {}


def save_orders():
    ORDERS_FILE.write_text(json.dumps(_ORDERS, indent=1, ensure_ascii=False), encoding="utf-8")


def dodo_config():
    key = os.getenv("DODO_API_KEY", "").strip()
    host = "https://test.dodopayments.com" if key.startswith("dodo_test_") else "https://live.dodopayments.com"
    return key, host


def rate_limit(request: Request, max_per_hour: int = 12):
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
    try:
        audit = run_audit(req.url)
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
    rate_limit(request, 20)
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
    return {"mode": "live", "checkout_url": data.get("checkout_url"), "token": token, "session_id": data.get("session_id")}


@app.post("/api/webhook/dodo")
async def dodo_webhook(request: Request):
    raw = await request.body()
    secret = os.getenv("DODO_WEBHOOK_SECRET", "").strip()
    if secret:
        sig = request.headers.get("dodo-signature", "")
        expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            raise HTTPException(401, "Invalid webhook signature")
    try:
        event = json.loads(raw.decode("utf-8", "ignore"))
    except Exception:
        raise HTTPException(400, "Invalid JSON")
    data = event.get("data") or {}
    meta = data.get("metadata") or {}
    token = meta.get("audit_token")
    status = str(event.get("type") or data.get("status") or "")
    if token and token in _ORDERS and any(s in status.lower() for s in ("succeeded", "paid", "payment.succeeded")):
        _ORDERS[token]["status"] = "paid"
        _ORDERS[token]["payment_id"] = data.get("payment_id") or data.get("id")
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


@app.get("/demo-report", response_class=HTMLResponse)
def demo_report(url: str = "https://example.com"):
    try:
        audit = run_audit(url)
    except (ValueError, RuntimeError) as e:
        raise HTTPException(400, str(e))
    return HTMLResponse(render_report(audit, "single"))


def _admin_auth(request: Request):
    token = os.getenv("ADMIN_TOKEN", "").strip()
    if token and request.query_params.get("token") != token:
        raise HTTPException(403, "Invalid admin token")
    if not token and request.client and request.client.host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(403, "Set ADMIN_TOKEN to access admin from the internet")


@app.get("/refund", response_class=HTMLResponse)
def refund():
    return HTMLResponse("""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Refund policy</title>
<style>body{font:16px/1.6 system-ui;max-width:700px;margin:40px auto;padding:0 20px;color:#0f172a}</style></head><body>
<h1>Refund policy</h1><p>If our automated scan cannot produce a complete 12-point report for the submitted URL,
we issue a full refund. Because the report is generated and delivered immediately after payment, all other sales are final.
Contact the support address printed on your receipt and include your order ID.</p>
<p><a href="/">Back to the audit</a></p></body></html>""")


@app.get("/privacy", response_class=HTMLResponse)
def privacy():
    return HTMLResponse("""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Privacy policy</title>
<style>body{font:16px/1.6 system-ui;max-width:700px;margin:40px auto;padding:0 20px;color:#0f172a}</style></head><body>
<h1>Privacy policy</h1><p>We process only the website URL you submit and the payment confirmation from our payment provider.
We do not store customer personal data in the audit tool; payment details are handled exclusively by Dodo Payments.
Audit results and anonymized transaction records (order ID, date, amount, fees) are kept for contest verification.</p>
<p><a href="/">Back to the audit</a></p></body></html>""")


@app.get("/admin", response_class=HTMLResponse)
def admin(request: Request):
    _admin_auth(request)
    paid = [o for o in _ORDERS.values() if o.get("status") == "paid"]
    revenue = sum(79 if o.get("plan") == "deep" else 29 for o in paid)
    rows = "".join(
        f"<tr><td>{o.get('created', 0):.0f}</td><td>{o.get('url', '')}</td><td>{o.get('plan', '')}</td>"
        f"<td>{o.get('status', '')}</td><td>{o.get('payment_id', '')}</td></tr>"
        for o in sorted(_ORDERS.values(), key=lambda x: x.get("created", 0), reverse=True)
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
        w.writerow([token, o.get("created", ""), o.get("url", ""), o.get("plan", ""), o.get("status", ""), o.get("payment_id", "")])
    return Response(content=buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=hackmas-orders.csv"})


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="127.0.0.1", port=int(os.getenv("PORT", "8000")), reload=True)
