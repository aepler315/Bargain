from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import service
from .config import load_settings, read_watchlist, read_watchlist_text
from .db import connect, initialize, transaction

PACKAGE_DIR = Path(__file__).parent
PACIFIC = ZoneInfo("America/Los_Angeles")
SOURCES = {
    "keepa": "Amazon Resale",
    "amazon": "Amazon",
    "walmart": "Walmart",
    "bestbuy": "Best Buy",
    "voltage": "Voltage Bids",
    "bargain_reboot": "Bargain Reboot",
    "buywander": "BuyWander",
}
CATEGORIES = {
    "ssd": "Storage",
    "computer_components": "PC components",
    "car_audio": "Car audio",
    "camping": "Camping",
    "guitar": "Guitars & gear",
    "tools": "Tools",
}
PAGES = (
    ("deals", "Deals", "tag"),
    ("auctions", "Auctions", "clock"),
    ("review", "Match review", "match"),
    ("rules", "Watchlist", "sliders"),
    ("alerts", "Alerts", "bell"),
    ("purchases", "Purchases", "receipt"),
    ("health", "Source health", "pulse"),
)
SORTS = {
    "score": ("Best match", "score DESC, discount_bps DESC"),
    "savings": ("Most savings", "savings_cents DESC, score DESC"),
    "price": ("Lowest landed cost", "landed_cents ASC, score DESC"),
    "recent": ("Recently seen", "last_seen_at DESC, score DESC"),
}
PAGE_SIZE = 50
CSRF_COOKIE = "dh_csrf"


def money(value: int | None) -> str:
    return "—" if value is None else f"${value / 100:,.2f}"


def pct(value: int | None) -> str:
    return "—" if value is None else f"{value / 100:.1f}%"


def human(value: str | None) -> str:
    return value.replace("_", " ").capitalize() if value else "—"


def local_time(value: int | None) -> str:
    if not value:
        return "—"
    return datetime.fromtimestamp(value, PACIFIC).strftime("%b %d · %I:%M %p").replace(" 0", " ")


def remaining(ends: int | None, now: int) -> str:
    if not ends:
        return "—"
    minutes = (ends - now + 59) // 60
    if minutes <= 0:
        return "At close"
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes:02d}m" if minutes else f"{hours} hr"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


def safe_url(url: str | None) -> str | None:
    if not url or any(char.isspace() or ord(char) < 32 for char in url):
        return None
    try:
        parsed = urlsplit(url)
        if parsed.scheme in {"http", "https"} and parsed.hostname and parsed.username is None:
            return url
    except ValueError:
        pass
    return None


def list_rows(conn: sqlite3.Connection, query: str, args: tuple = ()) -> list[dict]:
    return [dict(row) for row in conn.execute(query, args)]


def json_field(value: str | None, default):
    if not value:
        return default
    try:
        result = json.loads(value)
        return result if isinstance(result, type(default)) else default
    except (json.JSONDecodeError, TypeError):
        return default


def sanitize_error(value: str | None) -> str:
    if not value:
        return ""
    # Request URLs in HTTP exceptions can carry secrets in the path or query.
    return re.sub(r"https?://[^\s'\"<>]+", "[request URL]", value)[:400]


LISTING_QUERY = """
    WITH listing_view AS (
        SELECT l.*, r.rule_key, CASE WHEN r.enabled = 1 THEN s.qualified ELSE 0 END AS qualified,
               s.reason, s.landed_cents, s.adjusted_cents,
               s.baseline_cents, s.effective_baseline_cents, s.discount_bps, s.savings_cents,
               s.max_bid_cents, s.score, s.details_json, s.scored_at,
               l.category AS category_key, p.baseline_source,
               p.baseline_90d_cents, p.baseline_180d_cents, p.baseline_updated_at, p.title AS product_title
        FROM listings_and_lots l
        LEFT JOIN listing_scores s ON s.listing_id = l.listing_id
        LEFT JOIN watchlist_rules r ON r.rule_id = s.rule_id
        LEFT JOIN canonical_products p ON p.product_id = l.product_id
    )
"""


def listings(conn: sqlite3.Connection, *, now: int, lots: bool = False, source: str = "",
             category: str = "", query: str = "", sort: str = "score", page: int = 1) -> tuple[list[dict], int, int]:
    clauses = ["status IN ('active', 'closing')"]
    args = []
    if lots:
        clauses.extend(["sale_format = 'auction'", "auction_end_at >= ?"])
        args.append(now)
    else:
        clauses.extend(["qualified = 1", "missed_sweeps < 2", "(auction_end_at IS NULL OR auction_end_at >= ?)"])
        args.append(now)
    if source:
        clauses.append("source_id = ?")
        args.append(source)
    if category:
        clauses.append("category_key = ?")
        args.append(category)
    if query:
        clauses.append("instr(lower(title_raw || ' ' || coalesce(product_title, '')), lower(?)) > 0")
        args.append(query)
    order = "auction_end_at, listing_id" if lots else SORTS[sort][1] + ", listing_id"
    where = " AND ".join(clauses)
    # Group the displayed deals by canonical product while keeping every auction lot independently visible.
    if not lots:
        cte = LISTING_QUERY + f""", grouped AS (
            SELECT *, ROW_NUMBER() OVER (
                PARTITION BY COALESCE('product:' || product_id, 'listing:' || listing_id)
                ORDER BY adjusted_cents, score DESC, listing_id
            ) AS group_rank
            FROM listing_view WHERE {where}
        )"""
        filtered = "FROM grouped WHERE group_rank = 1"
    else:
        cte = LISTING_QUERY
        filtered = f"FROM listing_view WHERE {where}"
    total = conn.execute(f"{cte} SELECT count(*) {filtered}", args).fetchone()[0]
    page = min(page, max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE))
    rows = list_rows(
        conn, f"{cte} SELECT * {filtered} ORDER BY {order} LIMIT ? OFFSET ?",
        (*args, PAGE_SIZE, (page - 1) * PAGE_SIZE),
    )
    product_ids = tuple({row["product_id"] for row in rows if row["product_id"] is not None})
    alternatives_by_product: dict[int, list[dict]] = {}
    if product_ids and not lots:
        marks = ",".join("?" for _ in product_ids)
        alternatives = list_rows(conn, LISTING_QUERY + f"""
            SELECT listing_id, product_id, title_raw, source_id, url, landed_cents, adjusted_cents
            FROM listing_view WHERE product_id IN ({marks}) AND status IN ('active', 'closing')
              AND missed_sweeps < 2 AND (auction_end_at IS NULL OR auction_end_at >= ?) AND landed_cents IS NOT NULL
            ORDER BY adjusted_cents, listing_id
        """, (*product_ids, now))
        for alternative in alternatives:
            alternatives_by_product.setdefault(alternative["product_id"], []).append(alternative)
    for row in rows:
        row["details"] = json_field(row.get("details_json"), {})
        row["cost_breakdown"] = row["details"].get("cost_breakdown") or {}
        row["alternatives"] = [
            item for item in alternatives_by_product.get(row["product_id"], [])
            if item["listing_id"] != row["listing_id"]
        ]
    return rows, total, page


def summary(conn: sqlite3.Connection, now: int) -> dict:
    counts = conn.execute(LISTING_QUERY + """
        SELECT count(DISTINCT CASE WHEN qualified = 1 AND missed_sweeps < 2 THEN
               COALESCE('product:' || product_id, 'listing:' || listing_id) END) AS deals,
               max(CASE WHEN qualified = 1 AND missed_sweeps < 2 THEN discount_bps END) AS best_discount,
               sum(sale_format = 'auction' AND auction_end_at BETWEEN ? AND ?) AS close_count,
               max(last_seen_at) AS last_observation
        FROM listing_view WHERE status IN ('active','closing')
          AND (auction_end_at IS NULL OR auction_end_at >= ?)
    """, (now, now + 3600, now)).fetchone()
    return dict(counts)


def health_snapshot(conn: sqlite3.Connection) -> dict:
    sources = list_rows(conn, "SELECT * FROM sources ORDER BY display_name")
    for source in sources:
        source["reason"] = sanitize_error(source.get("reason"))
    runs = list_rows(conn, "SELECT * FROM collector_runs ORDER BY run_id DESC LIMIT 35")
    for run in runs:
        run["field_fill"] = json_field(run.pop("field_fill_json", None), {})
    dead = list_rows(conn, """
        SELECT dead_id, source_id, stage, error_class, error_detail, attempts, created_at
        FROM dead_letters WHERE resolved_at IS NULL ORDER BY dead_id DESC LIMIT 50
    """)
    for failure in dead:
        failure["error_detail"] = sanitize_error(failure["error_detail"])
    dead_count = conn.execute("SELECT count(*) FROM dead_letters WHERE resolved_at IS NULL").fetchone()[0]
    tokens = list_rows(conn, "SELECT * FROM token_ledger ORDER BY observed_at DESC, ledger_id DESC LIMIT 25")
    today = int(time.time()) - 86400
    spent = conn.execute(
        "SELECT coalesce(sum(tokens_spent), 0) FROM token_ledger WHERE observed_at >= ?", (today,)
    ).fetchone()[0]
    logimu_today, logimu_month = conn.execute(
        """SELECT coalesce(sum(CASE WHEN reserved_at>=? THEN credits END),0), coalesce(sum(credits),0)
           FROM retail_credit_reservations WHERE reserved_at>=?""", (today, today - 30 * 86400)
    ).fetchone()
    walmart_checks = list_rows(conn, """
        SELECT fetched_at,source_url,source,outcome,http_status,observations_json
        FROM walmart_page_fetches ORDER BY fetched_at DESC,fetch_id DESC LIMIT 15
    """)
    for check in walmart_checks:
        check["observations"] = json_field(check.pop("observations_json", None), [])
    pending = conn.execute("SELECT count(*) FROM raw_events WHERE processed_at IS NULL").fetchone()[0]
    worker = conn.execute("SELECT value FROM worker_state WHERE key = 'worker_heartbeat'").fetchone()
    return dict(sources=sources, runs=runs, dead=dead, dead_count=dead_count, tokens=tokens, spent=spent, pending=pending,
                worker_heartbeat=worker[0] if worker else None, logimu_today=logimu_today, logimu_month=logimu_month,
                walmart_checks=walmart_checks)


def check_password(request: Request, password: str) -> bool:
    if not password:
        return True
    scheme, _, encoded = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        _, colon, provided = base64.b64decode(encoded, validate=True).partition(b":")
    except (ValueError, binascii.Error):
        return False
    return bool(colon) and hmac.compare_digest(provided, str(password).encode())


def csrf_signature(secret: bytes, nonce: str) -> str:
    return hmac.new(secret, nonce.encode(), hashlib.sha256).hexdigest()


def request_nonce(request: Request) -> str | None:
    nonce = request.cookies.get(CSRF_COOKIE, "")
    return nonce if re.fullmatch(r"[a-f0-9]{64}", nonce) else None


async def read_form(request: Request) -> dict[str, str]:
    origin = request.headers.get("Origin")
    if request.headers.get("Sec-Fetch-Site") == "cross-site" or (
        origin is not None and origin != f"{request.url.scheme}://{request.url.netloc}"
    ):
        raise HTTPException(403, "Open the dashboard and submit the form again.")
    if request.headers.get("Content-Type", "").split(";", 1)[0] != "application/x-www-form-urlencoded":
        raise HTTPException(415, "Submit a dashboard form.")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 262144:
            raise HTTPException(413, "The submitted form is too large.")
    try:
        data = {key: values[-1] for key, values in parse_qs(
            body.decode("utf-8"), keep_blank_values=True, max_num_fields=16
        ).items()}
    except (UnicodeError, ValueError) as exc:
        raise HTTPException(400, "The submitted form is invalid.") from exc
    nonce = request_nonce(request)
    token = data.pop("csrf", "")
    if not nonce or not re.fullmatch(r"[a-f0-9]{64}", token) or not hmac.compare_digest(
        token, csrf_signature(request.app.state.form_secret, nonce)
    ):
        raise HTTPException(403, "Open the dashboard and submit the form again.")
    return data


def page_context(request: Request, page: str, **values) -> dict:
    return {"page": page, "pages": PAGES, "demo": bool(request.app.state.settings.demo),
            "source_names": SOURCES, "categories": CATEGORIES, "now": int(time.time()), **values}


def page_number(raw: str) -> int:
    return max(1, min(int(raw), 10000)) if len(raw) <= 5 and raw.isascii() and raw.isdecimal() else 1


def create_app(settings=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configured = settings if settings is not None else load_settings()
        app.state.settings = configured
        app.state.form_secret = secrets.token_bytes(32)
        initialize(configured.db_path)
        with connect(configured.db_path) as conn:
            if not conn.execute("SELECT 1 FROM sources LIMIT 1").fetchone():
                with transaction(conn):
                    service.sync_config(conn, read_watchlist(Path(configured.rules_path)))
            has_listings = conn.execute("SELECT 1 FROM listings_and_lots LIMIT 1").fetchone()
        if configured.demo and not has_listings:
            from .demo import seed_demo

            seed_demo(configured)
        yield

    app = FastAPI(title="Spokane Deal Hunter", lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.mount("/static", StaticFiles(directory=PACKAGE_DIR / "static"), name="static")
    templates = Jinja2Templates(directory=PACKAGE_DIR / "templates")
    templates.env.filters.update(money=money, pct=pct, local_time=local_time, remaining=remaining,
                                 human=human, safe_url=safe_url)

    def render(request: Request, template: str, page: str, status_code: int = 200, **values):
        nonce = request_nonce(request)
        new_nonce = nonce is None
        nonce = nonce or secrets.token_hex(32)
        context = page_context(request, page, csrf=csrf_signature(app.state.form_secret, nonce), **values)
        response = templates.TemplateResponse(request, template, context, status_code=status_code)
        if new_nonce:
            response.set_cookie(CSRF_COOKIE, nonce, secure=request.url.scheme == "https", httponly=True,
                                samesite="strict")
        return response

    @app.middleware("http")
    async def protect_dashboard(request: Request, call_next):
        is_static = request.url.path.startswith("/static/")
        if app.state.settings.read_only and request.method not in {"GET", "HEAD", "OPTIONS"}:
            return PlainTextResponse("This hosted demo is read-only.", status_code=405)
        if not is_static and not check_password(request, app.state.settings.dashboard_password):
            return PlainTextResponse("Dashboard password required.", status_code=401,
                                     headers={"WWW-Authenticate": 'Basic realm="Deal Hunter", charset="UTF-8"',
                                              "Cache-Control": "no-store"})
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' https: http:; "
            "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
        )
        if not is_static:
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def index():
        return RedirectResponse("/deals", status_code=303)

    def listing_response(request: Request, is_auction: bool):
        params = request.query_params
        source = params.get("source", "")
        category = params.get("category", "")
        query = params.get("q", "").strip()[:100]
        sort = params.get("sort", "score")
        source = source if source in SOURCES else ""
        sort = sort if sort in SORTS else "score"
        page = page_number(params.get("page", "1"))
        now = int(time.time())
        with connect(app.state.settings.db_path) as conn:
            enabled_categories = {
                key: CATEGORIES.get(key, human(key)) for (key,) in conn.execute(
                    "SELECT distinct category FROM watchlist_rules WHERE enabled = 1 ORDER BY category"
                )
            }
            category = category if category in enabled_categories else ""
            values, total, page = listings(conn, now=now, lots=is_auction, source=source,
                                           category=category, query=query, sort=sort, page=page)
            metrics = summary(conn, now)
        tab = "auctions" if is_auction else "deals"
        fragment = request.headers.get("HX-Request") == "true" and request.headers.get("HX-History-Restore-Request") != "true"
        template = "listing_results.html" if fragment else "listings.html"
        response = render(request, template, tab, rows=values, total=total, filters=dict(
            source=source, category=category, q=query, sort=sort,
        ), metrics=metrics, sorts=SORTS, categories=enabled_categories, active_page=page,
            page_size=PAGE_SIZE, is_auction=is_auction)
        response.headers["Vary"] = "HX-Request, HX-History-Restore-Request"
        return response

    @app.get("/deals")
    def deals(request: Request):
        return listing_response(request, False)

    @app.get("/auctions")
    def auctions(request: Request):
        return listing_response(request, True)

    @app.get("/review")
    def review(request: Request):
        with connect(app.state.settings.db_path) as conn:
            rows = list_rows(conn, """
                SELECT r.*, l.title_raw, l.url, l.source_id, l.category, l.description_raw, l.image_url,
                       l.current_price_cents
                FROM match_reviews r JOIN listings_and_lots l ON l.listing_id = r.listing_id
                WHERE r.state = 'pending' ORDER BY r.updated_at DESC LIMIT 100
            """)
            query = request.query_params.get("q", "").strip()[:100]
            products = list_rows(conn, """
                SELECT product_id, title, asin FROM canonical_products
                WHERE instr(lower(title || ' ' || coalesce(asin, '') || ' ' || coalesce(mpn, '')), lower(?)) > 0
                ORDER BY title LIMIT 30
            """, (query,)) if query else []
        for row in rows:
            row["candidates"] = json_field(row["candidates_json"], [])
        return render(request, "review.html", "review", rows=rows, products=products, query=query,
                      notice=request.query_params.get("notice"))

    @app.post("/review/{listing_id}")
    async def decide_match(listing_id: int, request: Request):
        values = await read_form(request)
        try:
            product_id = int(values["product_id"]) if values.get("product_id") else None
            with connect(app.state.settings.db_path) as conn:
                service.review_match(conn, listing_id, product_id)
        except (ValueError, sqlite3.IntegrityError) as exc:
            raise HTTPException(422, str(exc)) from exc
        return RedirectResponse("/review?notice=saved", status_code=303)

    @app.get("/rules")
    def rules(request: Request):
        path = Path(app.state.settings.rules_path)
        text = read_watchlist_text(path)
        return render(request, "rules.html", "rules", yaml=text)

    @app.post("/rules")
    async def edit_rules(request: Request):
        values = await read_form(request)
        text = values.get("yaml", "")
        action = values.get("action")
        try:
            if action == "validate":
                service.rules_validate(text)
                return render(request, "rules.html", "rules", yaml=text, notice="Rules are valid.")
            if action not in {"preview", "save"}:
                raise ValueError("Choose Validate, Dry run, or Save rules.")
            with connect(app.state.settings.db_path) as conn:
                if action == "save":
                    rows = service.rules_save(conn, text, app.state.settings)
                else:
                    rows = service.rules_dry_run(conn, text, app.state.settings)
            notice = "Rules saved. Active listings are queued for rescoring." if action == "save" else None
            return render(request, "rules.html", "rules", yaml=text, preview=rows, notice=notice)
        except (ValueError, OSError) as exc:
            return render(request, "rules.html", "rules", status_code=422, yaml=text, error=str(exc))

    @app.get("/health")
    def health(request: Request):
        with connect(app.state.settings.db_path) as conn:
            result = health_snapshot(conn)
        return render(request, "health.html", "health", health=result, notice=request.query_params.get("notice"))

    @app.get("/api/health")
    def api_health():
        with connect(app.state.settings.db_path) as conn:
            return health_snapshot(conn)

    @app.post("/health/replay/{dead_id}")
    async def replay_dead(dead_id: int, request: Request):
        await read_form(request)
        try:
            with connect(app.state.settings.db_path) as conn:
                service.replay(conn, dead_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return RedirectResponse("/health?notice=replayed#queue", status_code=303)

    @app.get("/alerts")
    def alerts(request: Request):
        with connect(app.state.settings.db_path) as conn:
            rows = list_rows(conn, """
                SELECT a.*, l.title_raw, l.url, l.source_id, r.rule_key,
                       CASE WHEN a.alert_type='parser_health' THEN json_extract(a.payload_json,'$.title') END AS health_title
                FROM sent_alerts a LEFT JOIN listings_and_lots l ON l.listing_id = a.listing_id
                LEFT JOIN watchlist_rules r ON r.rule_id = a.rule_id
                ORDER BY a.sent_at DESC, a.alert_id DESC LIMIT 150
            """)
        return render(request, "alerts.html", "alerts", rows=rows)

    @app.get("/purchases")
    def purchases(request: Request):
        with connect(app.state.settings.db_path) as conn:
            rows = list_rows(conn, """
                SELECT p.*, l.title_raw, l.source_id, l.url FROM purchases p
                JOIN listings_and_lots l ON l.listing_id = p.listing_id
                ORDER BY p.created_at DESC, p.purchase_id DESC LIMIT 150
            """)
            options = list_rows(conn, """
                SELECT l.listing_id, l.title_raw, l.source_id FROM listings_and_lots l
                JOIN listing_scores s ON s.listing_id=l.listing_id WHERE s.landed_cents IS NOT NULL
                ORDER BY l.last_seen_at DESC, l.listing_id DESC LIMIT 100
            """)
            selected_raw = request.query_params.get("listing", "")
            selected = int(selected_raw) if re.fullmatch(r"[0-9]{1,18}", selected_raw) else None
            if selected is not None and not any(item["listing_id"] == selected for item in options):
                options += list_rows(conn, """
                    SELECT l.listing_id, l.title_raw, l.source_id FROM listings_and_lots l
                    JOIN listing_scores s ON s.listing_id=l.listing_id
                    WHERE l.listing_id = ? AND s.landed_cents IS NOT NULL
                """, (selected,))
        return render(request, "purchases.html", "purchases", rows=rows, options=options, selected=selected,
                      notice=request.query_params.get("notice"))

    @app.post("/purchases")
    async def add_purchase(request: Request):
        values = await read_form(request)
        try:
            listing_id = int(values.get("listing_id", ""))
            amount = Decimal(values.get("invoice", ""))
            if not amount.is_finite() or not (0 <= amount <= 1000000) or (amount * 100) % 1:
                raise ValueError("Enter an invoice total in dollars and cents.")
            outcome = values.get("outcome", "unknown")
            if outcome not in {"working", "defective", "returned", "unknown"}:
                raise ValueError("Choose a purchase outcome.")
            with connect(app.state.settings.db_path) as conn:
                service.record_purchase(conn, listing_id, int(amount * 100), outcome, values.get("notes", "")[:1000])
        except (ValueError, InvalidOperation, sqlite3.IntegrityError) as exc:
            raise HTTPException(422, str(exc) or "Enter an invoice total in dollars and cents.") from exc
        return RedirectResponse("/purchases?notice=saved", status_code=303)

    return app


app = create_app()
