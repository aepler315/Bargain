from __future__ import annotations

import asyncio
import math
import re
import time
from collections import deque
from contextlib import asynccontextmanager

from dealhunter.models import Listing, RawEvent

from .common import HTTPSource, SourceError, integer, json_object, response_error


DEAL_TYPES = (9, 19, 20, 27)
DEAL_CONDITIONS = {
    9: ("warehouse", None, None),
    19: ("used_like_new", "like_new", 2),
    20: ("used_very_good", "very_good", 3),
    27: ("refurbished", "refurbished", 6),
}
KEEPAMINUTE_OFFSET = 21564000
DAY = 86400


def keepa_timestamp(value):
    if (minutes := integer(value)) is not None and 0 < minutes < 100_000_000:
        return (minutes + KEEPAMINUTE_OFFSET) * 60
    return None


def array_price(values, index):
    if isinstance(values, list) and len(values) > index:
        item = values[index]
        if type(item) is int and item > 0:
            return item
    return None


def weighted_median(history, start, now):
    """Return the median of in-stock seconds and the observed in-stock coverage."""
    if not isinstance(history, list) or now <= start:
        return None, 0.0
    observations = sorted(
        (timestamp, price)
        for minute, price in zip(history[::2], history[1::2])
        if (timestamp := keepa_timestamp(minute)) is not None and type(price) is int
    )
    durations = {}
    for idx, (timestamp, price) in enumerate(observations):
        next_time = observations[idx + 1][0] if idx + 1 < len(observations) else now
        duration = min(next_time, now) - max(timestamp, start)
        if duration > 0 and price > 0:
            durations[price] = durations.get(price, 0) + duration
    covered = sum(durations.values())
    running = 0
    for price, duration in sorted(durations.items()):
        running += duration
        if running * 2 >= covered:
            return price, covered / (now - start)
    return None, 0.0


def product_baseline(product, now=None) -> dict:
    now = int(time.time()) if now is None else now
    csv = product.get("csv") or []
    amazon = csv[0] if len(csv) > 0 else None
    new = csv[1] if len(csv) > 1 else None
    stats = product.get("stats") or {}
    result = {}
    for days in (90, 180):
        value, coverage = weighted_median(amazon, now - days * DAY, now)
        if coverage < 0.6:
            value, coverage = weighted_median(new, now - days * DAY, now)
        result[f"baseline_{days}d_cents"] = value if coverage >= 0.6 else None
    current = stats.get("current")
    current_prices = [value for index in (0, 1) if (value := array_price(current, index))]
    result["current_new_cents"] = min(current_prices, default=None)
    result["avg_30d_cents"] = array_price(stats.get("avg30"), 0) or array_price(stats.get("avg30"), 1)
    if any(value is not None for value in result.values()):
        result.update(baseline_source="keepa", baseline_confidence=1.0, baseline_updated_at=now)
    return result


def deal_identity(deal, price_type):
    asin = deal.get("asin")
    if not isinstance(asin, str) or not re.fullmatch("[A-Z0-9]{10}", asin):
        return None
    label, condition, _ = DEAL_CONDITIONS[price_type]
    if price_type == 9:
        condition = {2: "like_new", 3: "very_good"}.get(deal.get("warehouseCondition"))
        if condition is None:
            return None
        label = f"warehouse_{condition}"
    return f"{asin}:{label}", condition


def deal_index(external_id):
    label = str(external_id).partition(":")[2]
    if label in ("warehouse_like_new", "warehouse_very_good"):
        return 9, {"warehouse_like_new": 2, "warehouse_very_good": 3}[label]
    for index, (candidate, _, condition) in DEAL_CONDITIONS.items():
        if candidate == label:
            return index, condition
    return None, None


def current_deal_price(product, external_id):
    index, _ = deal_index(external_id)
    return array_price((product.get("stats") or {}).get("current"), index) if index else None


def live_offer_details(product, external_id, now=None) -> tuple[int, int] | None:
    index, condition = deal_index(external_id)
    if index is None:
        return None
    offers = product.get("offers") or []
    now = int(time.time()) if now is None else now
    prices = []
    for position in product.get("liveOffersOrder") or []:
        if type(position) is not int or position < 0 or position >= len(offers):
            continue
        offer = offers[position]
        if not isinstance(offer, dict) or offer.get("condition") != condition:
            continue
        if bool(offer.get("isWarehouseDeal")) != (index == 9):
            continue
        if not offer.get("isShippable") or offer.get("isPreorder") or offer.get("isPrimeExcl"):
            continue
        seen = keepa_timestamp(offer.get("lastSeen"))
        if seen is not None and now - seen > 3600:
            continue
        if (integer(offer.get("minOrderQty")) or 1) != 1:
            continue
        csv = offer.get("offerCSV") or []
        if len(csv) < 3 or any(type(value) is not int for value in csv[-2:]):
            continue
        price, shipping = csv[-2:]
        if price > 0 and shipping >= 0:
            prices.append((price, shipping))
    return min(prices, key=sum, default=None)


def live_offer(product, external_id, now=None):
    found = live_offer_details(product, external_id, now=now)
    return sum(found) if found else None


def parse_keepa(event: RawEvent) -> list[Listing]:
    payload = event.payload
    if payload.get("kind") == "verified":
        return [Listing(**payload["listing"])]
    price_type = payload.get("price_type")
    if price_type not in DEAL_TYPES or not isinstance(payload.get("deals"), list):
        raise SourceError("parse_error", "Keepa response lacks a deal type and deal list")
    listings = []
    for deal in payload["deals"]:
        if not isinstance(deal, dict):
            continue
        identity = deal_identity(deal, price_type)
        price = array_price(deal.get("current"), price_type)
        title = deal.get("title")
        if identity is None or price is None or not title:
            continue
        external_id, grade = identity
        average = deal.get("avg")
        # Deal avg is per-window, per-price-type. Discovery prices never pass verification.
        avg_90 = None
        if isinstance(average, list) and len(average) > 3:
            avg_90 = array_price(average[3], 0) or array_price(average[3], 1)
        image = deal.get("image")
        if isinstance(image, list) and all(type(char) is int and 32 <= char <= 126 for char in image):
            image = bytes(image).decode("ascii")
        if not isinstance(image, str) or not re.fullmatch(r"[\w.+-]+", image):
            image = None
        categories = [str(node) for node in deal.get("categories") or [] if integer(node)]
        if root := integer(deal.get("rootCat")):
            categories.append(str(root))
        listings.append(Listing(
            source_id="keepa", external_id=external_id, url=f"https://www.amazon.com/dp/{deal['asin']}",
            title=title, price_cents=price, asin=deal["asin"], condition=grade,
            brand=deal.get("brand"), mpn=deal.get("model"),
            image_url=f"https://m.media-amazon.com/images/I/{image}" if image else None,
            attrs={"keepa_categories": categories, "keepa_last_update": keepa_timestamp(deal.get("lastUpdate")),
                   "keepa_deal_avg_90_cents": avg_90},
        ))
    if payload["deals"] and not listings:
        # Exhausted/stale results are normal as long as the documented fields exist.
        if not any(isinstance(row, dict) and {"current", "title", "asin"} <= row.keys() for row in payload["deals"]):
            raise SourceError("parse_error", "Keepa deals are missing required fields")
    return listings


class KeepaBudget:
    PRIORITY = {"verify": 0, "deal_sweep": 1, "identity": 2, "baseline": 3}
    RESERVE = {"verify": 0, "deal_sweep": 60, "identity": 200, "baseline": 400}

    def __init__(self, refill_per_min=20):
        self.tokens_left = 0
        self.refill_rate = refill_per_min
        self.refill_at = time.monotonic() + 60
        self.last_cost = 0
        self.initialized = False
        self._condition = asyncio.Condition()
        self._waiting = dict.fromkeys(self.PRIORITY, 0)
        self._busy = False

    def _update_refills(self) -> None:
        now = time.monotonic()
        if self.initialized and now >= self.refill_at:
            periods = 1 + math.floor((now - self.refill_at) / 60)
            self.refill_at += periods * 60
            self.tokens_left = min(self.refill_rate * 60, self.tokens_left + self.refill_rate * periods)

    def observe(self, payload: dict) -> None:
        if (balance := integer(payload.get("tokensLeft"))) is not None:
            self.initialized = True
            self.tokens_left = balance
        if (rate := integer(payload.get("refillRate"))) is not None and rate > 0:
            self.refill_rate = rate
        if (refill := integer(payload.get("refillIn"))) is not None:
            self.refill_at = time.monotonic() + max(0.1, refill / 1000)
        self.last_cost = integer(payload.get("tokensConsumed")) or 0

    def snapshot(self) -> dict:
        self._update_refills()
        return {
            "tokensLeft": self.tokens_left if self.initialized else None,
            "refillRate": self.refill_rate,
            "refillIn": int(max(0, self.refill_at - time.monotonic()) * 1000),
            "tokensConsumed": self.last_cost,
        }

    @asynccontextmanager
    async def request_slot(self, kind: str, cost: int):
        async with self._condition:
            self._waiting[kind] += 1
            try:
                while True:
                    self._update_refills()
                    reserve = min(self.RESERVE[kind], max(0, self.refill_rate * 60 - cost))
                    higher_waiting = any(
                        count and self.PRIORITY[name] < self.PRIORITY[kind]
                        for name, count in self._waiting.items()
                    )
                    allowed = not self.initialized or self.tokens_left - cost >= reserve
                    if not self._busy and not higher_waiting and allowed:
                        self._busy = True
                        if self.initialized:
                            self.tokens_left -= cost
                        break
                    try:
                        wait = max(0.1, min(60.0, self.refill_at - time.monotonic()))
                        await asyncio.wait_for(self._condition.wait(), wait)
                    except TimeoutError:
                        pass
            finally:
                self._waiting[kind] -= 1
                self._condition.notify_all()
        try:
            yield
        finally:
            async with self._condition:
                self._busy = False
                self._condition.notify_all()


class KeepaCollector(HTTPSource):
    source_id = "keepa"

    def __init__(self, api_key, *, category_ids=(), max_pages=3, known_deal=None, **kwargs):
        super().__init__("https://api.keepa.com", **kwargs)
        self.api_key = api_key
        self.category_ids = list(dict.fromkeys(int(v) for v in category_ids if str(v).isdigit()))[:500]
        self.max_pages = max_pages
        self.budget = KeepaBudget()
        self.observations = deque()
        self.tokens_spent = 0
        self.known_deal = known_deal
        self._seen: dict[tuple[int, str], int] = {}

    async def _api(self, endpoint, *, kind, cost, query=None, params=None):
        params = {"key": self.api_key, **(params or {})}
        async with self.budget.request_slot(kind, cost):
            if query is None:
                response = await self.request("GET", endpoint, params=params, check_status=False)
            else:
                response = await self.request("POST", endpoint, params=params, json=query, check_status=False)
            error = response_error(response, public_site=False)
            try:
                payload = json_object(response)
            except SourceError:
                payload = {}
                if error is None:
                    raise
            self.budget.observe(payload)
            tokens = integer(payload.get("tokensConsumed")) or 0
            self.tokens_spent += tokens
            self.observations.append({
                "endpoint": endpoint, "priority": kind, "observed_at": int(time.time()),
                "tokensLeft": integer(payload.get("tokensLeft")), "tokensConsumed": tokens,
                "refillRate": integer(payload.get("refillRate")), "refillIn": integer(payload.get("refillIn")),
            })
            if error:
                if error.error_class == "http_429" and error.retry_after is None:
                    error.retry_after = self.budget.snapshot()["refillIn"] / 1000
                raise error
            if payload.get("error"):
                raise SourceError("http_error", "Keepa returned an API error")
            return payload

    async def discover(self) -> list[RawEvent]:
        events = []
        this_sweep = {}
        for price_type in DEAL_TYPES:
            for page in range(self.max_pages):
                query = {
                    "page": page, "domainId": 1, "priceTypes": [price_type], "dateRange": 0,
                    "deltaPercentRange": [60, 100], "currentRange": [1000, 300000],
                    "isRangeEnabled": True, "includeCategories": self.category_ids, "sortType": 1,
                }
                if price_type == 9:
                    query["warehouseConditions"] = [2, 3]
                payload = await self._api("deal", kind="deal_sweep", cost=5, query=query)
                deals = (payload.get("deals") or {}).get("dr")
                if not isinstance(deals, list):
                    raise SourceError("parse_error", "Keepa response lacks the deals.dr list")
                events.append(RawEvent(self.source_id, {"price_type": price_type, "deals": deals}))
                had_known = False
                for deal in deals:
                    if not isinstance(deal, dict):
                        continue
                    identity = deal_identity(deal, price_type)
                    if not identity or (price := array_price(deal.get("current"), price_type)) is None:
                        continue
                    key = (price_type, identity[0])
                    had_known |= self._seen.get(key) == price
                    if self.known_deal is not None:
                        had_known |= bool(self.known_deal(identity[0], price))
                    this_sweep[key] = price
                if len(deals) < 150 or had_known:
                    break
        self._seen = this_sweep
        return events

    async def product(self, *, asin=None, code=None, kind="baseline", live=False, offers=False) -> dict | None:
        if bool(asin) == bool(code):
            raise ValueError("Specify exactly one ASIN or product code")
        params = {
            "domain": 1, "stats": 180, "history": 1, "days": 181, "update": 0 if live else -1,
            "asin" if asin else "code": asin or code,
        }
        if offers:
            params.update({"offers": 20, "only-live-offers": 1})
        payload = await self._api("product", kind=kind, cost=(13 if live else 12) if offers else (2 if live else 1), params=params)
        products = [item for item in payload.get("products") or [] if isinstance(item, dict) and item.get("asin")]
        if asin:
            return next((item for item in products if item["asin"] == asin), None)
        # Several distinct products can be returned for one code. Do not assign an ambiguous match.
        unique = {item["asin"]: item for item in products}
        return next(iter(unique.values())) if len(unique) == 1 else None

    async def search_product(self, brand, mpn) -> list[dict]:
        def normalized(value):
            return re.sub(r"[^A-Z0-9]+", "", str(value or "").upper())

        payload = await self._api(
            "search", kind="identity", cost=10,
            params={"domain": 1, "type": "product", "term": f"{brand} {mpn}", "history": 0},
        )
        requested_model = normalized(mpn)
        return [
            item for item in payload.get("products") or []
            if normalized(item.get("brand") or item.get("manufacturer")) == normalized(brand)
            and requested_model
            and (requested_model == normalized(item.get("model"))
                 or requested_model in {normalized(word) for word in re.findall(r"[\w-]+", item.get("title") or "")})
        ]

    async def resolve_category(self, term: str) -> list[dict]:
        payload = await self._api(
            "search", kind="identity", cost=1, params={"domain": 1, "type": "category", "term": term},
        )
        result = payload.get("categories") or {}
        return list(result.values()) if isinstance(result, dict) else [row for row in result if isinstance(row, dict)]

    async def seed_products(self, category_ids, brands, limit=100) -> list[str]:
        limit = max(1, min(1000, limit))
        selection = {"page": 0, "perPage": limit}
        if category_ids:
            selection["categories_include"] = list(category_ids)
        if brands:
            selection["brand"] = list(brands)
        payload = await self._api(
            "query", kind="baseline", cost=10 + math.ceil(limit / 100), query=selection, params={"domain": 1},
        )
        return list(payload.get("asinList") or [])

    async def refresh(self, listing: dict) -> list[RawEvent]:
        external_id = listing["external_id"]
        asin = str(external_id).partition(":")[0]
        product = await self.product(asin=asin, kind="verify", live=True, offers=True)
        offer = live_offer_details(product, external_id) if product else None
        _, condition_code = deal_index(external_id)
        grade = {2: "like_new", 3: "very_good", 6: "refurbished"}.get(condition_code, "unknown")
        price, shipping = offer if offer else (listing["current_price_cents"], None)
        now = int(time.time())
        fields = {
            "source_id": self.source_id, "external_id": external_id, "title": listing["title_raw"],
            "url": listing["url"], "asin": asin, "price_cents": price, "shipping_cents": shipping,
            "condition": grade, "status": "active" if offer else "withdrawn",
            "verified_at": now if offer else None,
        }
        if product:
            fields.update(product_baseline(product, now), brand=product.get("brand"), mpn=product.get("model"))
        return [RawEvent(self.source_id, {"kind": "verified", "listing": fields}, now)]

    async def canary(self) -> str:
        product = await self.product(asin="B00004ZCJE", kind="verify")
        if not product or not product.get("title") or not product.get("stats"):
            raise SourceError("parse_error", "Keepa canary is missing title or price statistics")
        return "Known ASIN returned a title and price statistics"
