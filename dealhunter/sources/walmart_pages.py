import json
import re
from time import time
from urllib.parse import parse_qs, urlsplit

from dealhunter.db import connect, transaction
from dealhunter.models import RawEvent

from .common import HTTPSource, SourceError, response_error


STORE_HOST = "www.walmart.com"
FETCH_SOURCE = "walmart_product_page"
IMPORT_SOURCE = "walmart_saved_page"
PAGE_PATTERN = re.compile(r"/ip/(?:[A-Za-z0-9._~%-]+/)?([0-9]{2,20})/?", re.ASCII)
MAX_PAGE_BYTES = 12_000_000
MIN_REQUEST_SECONDS = 60


def product_url(value: str) -> tuple[str, str]:
    try:
        parsed = urlsplit(value.strip())
        match = PAGE_PATTERN.fullmatch(parsed.path)
        if any(key.casefold() == "selectedsellerid" for key in parse_qs(parsed.query)):
            raise ValueError("Pin offer-specific sellers in product_pages.seller_ids and use a plain item URL")
        if (parsed.scheme == "https" and parsed.hostname in {STORE_HOST, "walmart.com"}
                and parsed.port in {None, 443} and not parsed.username and not parsed.password and match):
            item_id = match.group(1)
            return f"https://{STORE_HOST}/ip/{item_id}", item_id
    except ValueError:
        pass
    raise ValueError("Use an HTTPS Walmart US product link with a numeric /ip/ item ID")


def allowed_stores(config) -> set[str]:
    return {config.main_store_id, *config.nearby_store_ids}


def record_page(db, url, source, html, store_ids, observed_at, http_status=None, expected_seller_id=None):
    from .walmart_product_page import parse_product_page

    url, item_id = product_url(url)
    if len(html.encode()) > MAX_PAGE_BYTES:
        error = SourceError("parse_error", "Walmart HTML exceeds the page size limit")
        log_fetch(db, url, item_id, source, error.error_class, observed_at, http_status)
        raise error
    try:
        observations = parse_product_page(html, item_id, store_ids, seller_id=expected_seller_id)
    except SourceError as exc:
        log_fetch(db, url, item_id, source, exc.error_class, observed_at, http_status)
        raise
    observations = [
        {**item, "item_id": item_id, "source_url": url, "source": source, "observed_at": observed_at}
        for item in observations
    ]
    log_fetch(db, url, item_id, source, "observed" if observations else "store_not_confirmed",
              observed_at, http_status, observations)
    return observations


def log_fetch(db, url, item_id, source, outcome, at, status=None, observations=()):
    db.execute(
        """INSERT INTO walmart_page_fetches(
               fetched_at,item_id,source_url,source,outcome,http_status,observations_json
           ) VALUES (?,?,?,?,?,?,?)""",
        (at, item_id, url, source, outcome, status, json.dumps(list(observations), ensure_ascii=False, allow_nan=False)),
    )


def observation_event(observations, main_store_id, db=None):
    if not observations:
        return None
    listings = []
    at = max(item["observed_at"] for item in observations)
    for item in observations:
        price = item.get("price_cents")
        availability = item["availability"]
        store_id = item["store_id"]
        external_id = f"{item['item_id']}:store:{store_id}"
        if price is None and availability == "unavailable" and db is not None:
            existing = db.execute(
                "SELECT current_price_cents FROM listings_and_lots WHERE source_id='walmart' AND external_id=?",
                (external_id,),
            ).fetchone()
            price = existing[0] if existing else None
        if price is None or availability == "unknown":
            continue
        listings.append({
            "source_id": "walmart", "external_id": external_id,
            "url": item["source_url"], "title": item["title"], "price_cents": price,
            "condition": item.get("condition", "unknown"),
            "status": "active" if availability == "available" else "withdrawn",
            "verified_at": item["observed_at"], "brand": item.get("brand"), "gtin": item.get("gtin"),
            "mpn": item.get("mpn"),
            "image_url": item.get("image_url"),
            "attrs": {
                "store_name": item.get("store_name") or f"Store #{store_id}",
                "store_id": store_id, "primary_store": store_id == main_store_id,
                "pickup_availability": availability, "price_observation_source": item["source"],
            },
        })
    return RawEvent("walmart", {"listings": listings}, at) if listings else None


class WalmartPageCollector(HTTPSource):
    source_id = "walmart"
    last_discovery_complete = False

    def __init__(self, cfg, settings, **options):
        super().__init__(f"https://{STORE_HOST}", public_site=True, **options)
        self.cfg = cfg.product_pages
        self.db_path = settings.db_path
        self.store_ids = allowed_stores(self.cfg)

    def _cached(self, db, url, now):
        return db.execute(
            """SELECT fetched_at,outcome,observations_json FROM walmart_page_fetches
               WHERE source_url=? AND source=? AND fetched_at>=? AND outcome<>'started'
               ORDER BY fetched_at DESC,fetch_id DESC LIMIT 1""",
            (url, FETCH_SOURCE, now - self.cfg.cache_hours * 3600),
        ).fetchone()

    def _reserve(self, db, url, item_id, now):
        with transaction(db):
            if self._cached(db, url, now):
                return None
            paused = db.execute(
                "SELECT max(retry_at) FROM walmart_page_fetches WHERE source=? AND retry_at>?", (FETCH_SOURCE, now)
            ).fetchone()[0]
            if paused:
                raise SourceError("http_429", "Walmart product page collection is paused", paused - now)
            # Reserve before contacting Walmart, including across CLI/worker processes.
            last = db.execute(
                "SELECT max(fetched_at) FROM walmart_page_fetches WHERE source=?", (FETCH_SOURCE,)
            ).fetchone()[0]
            if last is not None and now - last < max(MIN_REQUEST_SECONDS, self.min_interval_s):
                return False
            return db.execute(
                """INSERT INTO walmart_page_fetches(fetched_at,item_id,source_url,source,outcome)
                   VALUES (?,?,?,?,'started')""", (now, item_id, url, FETCH_SOURCE)
            ).lastrowid

    async def probe(self, url):
        from .walmart_product_page import parse_product_page

        url, item_id = product_url(url)
        if url not in self.cfg.products:
            raise ValueError("Walmart URL is outside the configured product list")
        now = int(time())
        with connect(self.db_path) as db:
            fetch_id = self._reserve(db, url, item_id, now)
            if fetch_id is None:
                cached = self._cached(db, url, now)
                return {"url": url, "cached": True, "outcome": cached["outcome"],
                        "fetched_at": cached["fetched_at"], "observations": [
                            item for item in json.loads(cached["observations_json"]) if item["store_id"] in self.store_ids
                        ]}
            if fetch_id is False:
                return {"url": url, "cached": False, "outcome": "request_spacing", "observations": []}
            status = None
            observations = []
            try:
                response = await self.request("GET", f"/ip/{item_id}", check_status=False)
                status = response.status_code
                target = urlsplit(response.headers.get("Location", "")).path.casefold()
                if target.startswith(("/blocked", "/challenge", "/captcha")) or status in {401, 403, 412}:
                    raise SourceError("bot_challenge", "Walmart product page denied automated access")
                if problem := response_error(response, public_site=True):
                    raise problem
                if len(response.content) > MAX_PAGE_BYTES:
                    raise SourceError("parse_error", "Walmart HTML exceeds the page size limit")
                observations = parse_product_page(
                    response.text, item_id, self.store_ids, seller_id=self.cfg.seller_ids.get(item_id)
                )
                observed = int(time())
                observations = [
                    {**item, "item_id": item_id, "source_url": url, "source": FETCH_SOURCE, "observed_at": observed}
                    for item in observations
                ]
                outcome = "observed" if observations else "store_not_confirmed"
            except SourceError as exc:
                delay = exc.retry_after
                if exc.error_class in {"bot_challenge", "robots_denied"}:
                    delay = 21600
                elif exc.error_class == "http_429" and delay is None:
                    delay = 3600
                db.execute("UPDATE walmart_page_fetches SET outcome=?,http_status=?,retry_at=? WHERE fetch_id=?",
                           (exc.error_class, status, now + round(delay) if delay else None, fetch_id))
                raise
            db.execute(
                """UPDATE walmart_page_fetches SET outcome=?,http_status=?,observations_json=? WHERE fetch_id=?""",
                (outcome, status, json.dumps(observations, ensure_ascii=False, allow_nan=False), fetch_id),
            )
        return {"url": url, "cached": False, "outcome": outcome, "fetched_at": now, "observations": observations}

    async def discover(self):
        with connect(self.db_path) as db:
            now = int(time())
            candidates = [
                (db.execute(
                    "SELECT max(fetched_at) FROM walmart_page_fetches WHERE source_url=? AND source=?",
                    (url, FETCH_SOURCE),
                ).fetchone()[0] or 0, url)
                for url in self.cfg.products if self._cached(db, url, now) is None
            ]
            url = min(candidates)[1] if candidates else None
        if url is None:
            return []
        result = await self.probe(url)
        with connect(self.db_path) as db:
            event = observation_event(result["observations"], self.cfg.main_store_id, db) if not result["cached"] else None
        return [event] if event else []

    async def refresh(self, listing):
        result = await self.probe(listing["url"])
        with connect(self.db_path) as db:
            event = observation_event(result["observations"], self.cfg.main_store_id, db) if not result["cached"] else None
        return [event] if event else []

    async def canary(self):
        result = await self.probe(self.cfg.products[0])
        if result["outcome"] in {"bot_challenge", "robots_denied"}:
            raise SourceError(result["outcome"], "Walmart page collection was blocked")
        if result["outcome"] not in {"observed", "request_spacing"}:
            raise SourceError("parse_error", "Walmart page did not confirm a configured store")
        return f"Configured Walmart product page · {result['outcome']}"
