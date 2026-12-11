import re
from statistics import mean, median
from time import time

from dealhunter.db import connect, transaction
from dealhunter.models import Listing, RawEvent
from .common import HTTPSource, SourceError, epoch, json_object, money


ASIN = re.compile(r"[A-Z0-9]{10}")
GRADES = {"new": "new", "used_like_new": "like_new", "used_very_good": "very_good",
          "open_box": "open_box", "refurbished": "refurbished"}
DAY = 86400


def usd(value):
    if isinstance(value, dict):
        return money(value.get("value")) if value.get("currency") in (None, "USD") else None
    return money(value)


def baseline(record, now, walmart=False):
    day = now // DAY
    series = {}
    if walmart:
        points = ((row.get("at"), row.get("to")) for row in record.get("price_history") or []
                  if isinstance(row, dict))
    else:
        points = ((row.get("date"), row.get("price")) for row in
                  (record.get("buybox_price_history") or {}).get("points", []) if isinstance(row, dict))
    for date, value in points:
        when = epoch(date, local_zone="UTC")
        price = usd(value)
        if when and price and day - 180 <= when // DAY < day:
            stamp = when // DAY
            series[stamp] = min(price, series.get(stamp, price))
    if walmart and len(series) >= 4:
        samples = sorted(series.items())
        for (stamp, price), (following, _) in zip(samples, samples[1:]):
            # A recorded transition can support a short interval. Leave long gaps unpriced.
            for observed_day in range(stamp + 1, min(following, stamp + 15)):
                series[observed_day] = price
    evidence = {}
    for days, minimum, key, average in (
        (30, 8, "avg_30d_cents", mean), (90, 18, "baseline_90d_cents", median),
        (180, 36, "baseline_180d_cents", median),
    ):
        window = {stamp: price for stamp, price in series.items() if stamp >= day - days}
        if len(window) >= minimum and max(window) - min(window) >= days // 2:
            evidence[key] = round(average(window.values()))
    if not evidence:
        return None
    as_of = epoch(record.get("as_of"), local_zone="UTC")
    if walmart:
        # A clearance item's own current price must not cap its historical reference.
        evidence["baseline_updated_at"] = now
    elif as_of and 0 <= now - as_of <= 7 * DAY:
        new = usd(((record.get("current_sellers") or {}).get("lowest_new") or {}).get("price"))
        if new:
            evidence["current_new_cents"] = new
        evidence["baseline_updated_at"] = as_of
    else:
        evidence["baseline_updated_at"] = max(series) * DAY
    return {**evidence, "baseline_source": "walmart" if walmart else "logimu"}


def parse_logimu(event):
    rows = event.payload.get("listings")
    if not isinstance(rows, list):
        raise SourceError("parse_error", "Missing normalized retail offer list")
    return [Listing(**row) for row in rows]


class LogimuCollector(HTTPSource):
    def __init__(self, source_id, cfg, settings, **kwargs):
        super().__init__("https://api.logimu.com", **kwargs)
        self.source_id = source_id
        self.settings = settings
        self.cfg = cfg
        self.index = 0
        self.last_discovery_complete = False

    def _reserve(self, credits):
        now = int(time())
        with connect(self.settings.db_path) as db, transaction(db):
            db.execute("DELETE FROM retail_credit_reservations WHERE reserved_at < ?", (now - 31 * DAY,))
            day, month = db.execute(
                """SELECT coalesce(sum(CASE WHEN reserved_at>=? THEN credits END),0),coalesce(sum(credits),0)
                   FROM retail_credit_reservations""", (now - DAY,)
            ).fetchone()
            if month + credits > self.settings.logimu_credit_limit or day + credits > 600:
                raise SourceError("http_429", "Local Logimu credit cap reached", 3600)
            db.execute(
                """INSERT INTO retail_credit_reservations VALUES (?,?)
                   ON CONFLICT(reserved_at) DO UPDATE SET credits=credits+excluded.credits""", (now, credits)
            )

    async def _api(self, endpoint, cost, **params):
        self._reserve(cost)
        response = await self.request("GET", f"/v1/{endpoint}", params=params, timeout=120,
                                      headers={"X-API-KEY": self.settings.logimu_api_key})
        return json_object(response)

    async def history(self, *, asin=None, gtin=None):
        params = {"asin": asin} if asin else {"gtin": gtin}
        try:
            return await self._api("product", 1, country="us", mode="cache", offer_history="true", **params)
        except SourceError as exc:
            if exc.error_class == "not_found":
                return None
            raise

    async def _amazon(self, asin, metadata):
        history = await self.history(asin=asin)
        now = int(time())
        evidence = baseline(history, now) if history else None
        if not evidence:
            return []
        offer_page = await self._api("offers", 1, country="us", asin=asin, include_used="true",
                                     zip=self.cfg.postal_code)
        if offer_page.get("source") != "live" or offer_page.get("currency") != "USD":
            return []
        candidates = {}
        for row in (offer_page.get("current_sellers") or {}).get("sellers", []):
            grade = GRADES.get(row.get("condition_class"))
            price, shipping = usd(row.get("price")), usd(row.get("shipping_cost"))
            if not grade or not price or (shipping is None and (row.get("delivery") or {}).get("free") is not True):
                continue
            shipping = shipping or 0
            seller = str(row.get("seller") or "")
            label = ("warehouse_" if "amazon resale" in seller.casefold() or "amazon warehouse" in seller.casefold()
                     else "used_" if grade in {"like_new", "very_good"} else "") + grade
            key = f"{asin}:{label}"
            previous = candidates.get(key)
            if previous and previous["price_cents"] + previous["shipping_cents"] <= price + shipping:
                continue
            title = offer_page.get("title") or history.get("title") or metadata.get("title")
            if not title:
                continue
            candidates[key] = dict(
                source_id="amazon", external_id=key, url=f"https://www.amazon.com/dp/{asin}", title=title,
                price_cents=price, shipping_cents=shipping, condition=grade, asin=asin,
                gtin=history.get("upc"), brand=history.get("brand"), mpn=history.get("model_number"),
                image_url=offer_page.get("image_url"), verified_at=now,
                attrs={"retail_evidence": evidence, "seller": seller},
            )
        return list(candidates.values())

    async def _walmart(self, item_id):
        record = await self._api("product", 2, country="walmart", asin=item_id, mode="live",
                                 zip=self.cfg.postal_code, radius_miles=15)
        now = int(time())
        location = record.get("zip_match") or {}
        distance = location.get("distance_miles")
        if record.get("source") != "live" or location.get("zip") != self.cfg.postal_code or not (
            isinstance(distance, (int, float)) and 0 <= distance <= 15
        ):
            return []
        title, price = record.get("title"), usd(record.get("price"))
        if not title or not price or record.get("currency") not in (None, "USD"):
            return []
        if record.get("in_stock") is not True and (record.get("availability") or {}).get("in_stock") is not True:
            return []
        evidence = baseline(record, now, walmart=True)
        return [dict(
            source_id="walmart", external_id=item_id, url=f"https://www.walmart.com/ip/{item_id}", title=title,
            price_cents=price, condition="new", gtin=record.get("upc"), brand=record.get("brand"),
            mpn=record.get("model_number"), image_url=record.get("image_url"), verified_at=now,
            attrs={"retail_evidence": evidence, "store_name": location.get("store_name"), "store_distance_miles": distance},
        )]

    async def discover(self):
        terms = self.cfg.search_terms
        term = terms[self.index % len(terms)] if terms else "electronics"
        self.index += 1
        if self.source_id == "amazon":
            deals = await self._api("deals", 1, country="us", page_size=120, min_discount=35)
            search = await self._api("serp", 1, country="us", q=term, page=1, max_page=1, exclude_sponsored="true")
            rows = sorted(deals.get("deals") or [], key=lambda row: usd(row.get("percent_off")) or 0, reverse=True)
            search_rows = search.get("search_results") or []
            # Reserve half of each sweep for category search so used offers get checked.
            selected = search_rows[: (self.cfg.offer_checks + 1) // 2] + rows
        else:
            search = await self._api("serp", 2, country="walmart", q=term, page=1, max_page=1, exclude_sponsored="true")
            rows = search.get("search_results") or []
            selected = [row for row in rows if (usd(row.get("list_price")) or 0) > (usd(row.get("price")) or 0)
                        or any(word in str(row.get("flags", "")).casefold() for word in ("rollback", "clearance"))]
        ids = {}
        for row in selected:
            identifier = str(row.get("item_id") or row.get("asin") or "")
            if (self.source_id == "amazon" and ASIN.fullmatch(identifier)) or (
                self.source_id == "walmart" and identifier.isascii() and identifier.isdigit()
            ):
                ids.setdefault(identifier, row)
            if len(ids) >= self.cfg.offer_checks:
                break
        events = []
        for identifier, row in ids.items():
            try:
                offers = await (self._amazon(identifier, row) if self.source_id == "amazon" else self._walmart(identifier))
            except SourceError as exc:
                if exc.error_class == "not_found":
                    continue
                raise
            if offers:
                events.append(RawEvent(self.source_id, {"listings": offers}))
        return events

    async def refresh(self, listing):
        identifier = listing["external_id"].partition(":")[0]
        offers = await (self._amazon(identifier, listing) if self.source_id == "amazon" else self._walmart(identifier))
        exact = [row for row in offers if row["external_id"] == listing["external_id"]]
        if not exact:
            exact = [dict(source_id=self.source_id, external_id=listing["external_id"], url=listing["url"],
                          title=listing["title_raw"], price_cents=listing["current_price_cents"], status="withdrawn")]
        return [RawEvent(self.source_id, {"listings": exact})]

    async def canary(self):
        result = await self._api("account", 1)
        if not result:
            raise SourceError("parse_error", "Empty Logimu account response")
        return "Logimu account endpoint responded"
