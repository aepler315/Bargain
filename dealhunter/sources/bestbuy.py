from __future__ import annotations

import html
import re
from datetime import UTC, datetime, timedelta

from dealhunter.models import Listing, RawEvent

from .common import HTTPSource, SourceError, condition, integer, json_object, money, safe_url


FIELDS = "sku,upc,modelNumber,manufacturer,name,salePrice,regularPrice,condition,shortDescription,image,onlineAvailability"
DEFAULT_CATEGORY_IDS = ("abcat0500000", "abcat0300000", "abcat0200000")
OFFER_CONDITIONS = {"excellent", "certified", "good", "fair"}


def sku_text(value) -> str | None:
    candidate = str(value or "")
    return candidate if re.fullmatch(r"\d{4,12}", candidate) else None


def open_box_rows(payload):
    rows = payload.get("results")
    if not isinstance(rows, list):
        raise SourceError("parse_error", "Best Buy Buying Options response lacks a results list")
    # The product links can echo the request's API key. Store merchant data without those links.
    allowed = ("sku", "names", "descriptions", "images", "prices")
    return [
        {
            **{field: item.get(field) for field in allowed},
            "offers": [
                {field: offer.get(field) for field in ("condition", "prices", "availability")}
                for offer in item.get("offers") or [] if isinstance(offer, dict)
            ],
        }
        for item in rows if isinstance(item, dict)
    ]


def parse_bestbuy(event: RawEvent) -> list[Listing]:
    payload = event.payload
    listing_type = payload.get("kind")
    if listing_type == "withdrawn":
        return [Listing(**payload["listing"])]
    if not isinstance(payload.get("items"), list) or listing_type not in ("open_box", "clearance"):
        raise SourceError("parse_error", "Best Buy event lacks a known type and an items list")
    listings = []
    products = payload.get("products") or {}
    for item in payload["items"]:
        if not isinstance(item, dict) or not (sku := sku_text(item.get("sku"))):
            continue
        details = products.get(sku, {}) if listing_type == "open_box" else item
        title = (item.get("names") or {}).get("title") or details.get("name")
        if not title:
            continue
        raw_description = (item.get("descriptions") or {}).get("short") or details.get("shortDescription")
        image = (item.get("images") or {}).get("standard") or details.get("image")
        common = dict(
            source_id="bestbuy", title=html.unescape(title), description=html.unescape(raw_description or ""),
            sku=sku, gtin=details.get("upc"), brand=details.get("manufacturer"), mpn=details.get("modelNumber"),
            image_url=safe_url(image), verified_at=event.fetched_at,
        )
        if listing_type == "clearance":
            price = money(details.get("salePrice"))
            if price is None or price <= 0 or details.get("onlineAvailability") is False:
                continue
            grade = condition(details.get("condition"))
            if grade == "unknown":
                grade = "new"
            listings.append(Listing(
                **common, external_id=f"{sku}:clearance", url=f"https://www.bestbuy.com/site/{sku}.p",
                price_cents=price, condition=grade,
            ))
            continue
        comparable_new = money((item.get("prices") or {}).get("current"))
        baseline = {}
        if comparable_new:
            baseline = {
                "current_new_cents": comparable_new, "baseline_source": "bestbuy",
                "baseline_confidence": 0.85, "baseline_updated_at": event.fetched_at,
            }
        cheapest = {}
        for offer in item.get("offers") or []:
            grade = str(offer.get("condition") or "").lower()
            price = money((offer.get("prices") or {}).get("current"))
            if grade not in OFFER_CONDITIONS or not price or offer.get("availability") is False:
                continue
            cheapest[grade] = min(cheapest.get(grade, price), price)
        for grade, price in cheapest.items():
            condition_grade = {"good": "good", "fair": "acceptable"}.get(grade, "open_box")
            listings.append(Listing(
                **common, **baseline, external_id=f"{sku}:{grade}",
                url=f"https://www.bestbuy.com/site/{sku}.p?skuId={sku}#tab=buyingOptions",
                price_cents=price, condition=condition_grade, attrs={"bestbuy_offer_grade": grade},
            ))
    return listings


class BestBuyCollector(HTTPSource):
    source_id = "bestbuy"

    def __init__(self, api_key, *, category_ids=(), max_pages=3, **kwargs):
        super().__init__("https://api.bestbuy.com", **kwargs)
        self.api_key = api_key
        self.category_ids = tuple(dict.fromkeys(
            value for cid in category_ids if re.fullmatch(r"[a-zA-Z0-9]+", value := str(cid))
        )) or DEFAULT_CATEGORY_IDS
        self.max_pages = max_pages

    async def _api(self, endpoint, **params):
        try:
            return json_object(await self.request("GET", endpoint, params={**params, "apiKey": self.api_key}))
        except SourceError as error:
            if str(error) == "Source returned 403":
                raise SourceError("http_429", "Best Buy API quota or access rejected (403)", 900) from None
            raise

    async def products(self, skus):
        skus = list(dict.fromkeys(sku for value in skus if (sku := sku_text(value))))
        product_rows = {}
        for start in range(0, len(skus), 100):
            selection = ",".join(skus[start:start + 100])
            payload = await self._api(
                f"v1/products(sku in({selection}))", format="json", show=FIELDS, pageSize=100,
            )
            rows = payload.get("products")
            if not isinstance(rows, list):
                raise SourceError("parse_error", "Best Buy Products response lacks a products list")
            product_rows.update({str(item["sku"]): item for item in rows if item.get("sku")})
        return product_rows

    async def discover(self) -> list[RawEvent]:
        events = []
        open_items = {}
        for category_id in self.category_ids:
            for page in range(1, self.max_pages + 1):
                payload = await self._api(f"beta/products/openBox(categoryId={category_id})", page=page)
                rows = open_box_rows(payload)
                for row in rows:
                    if sku := sku_text(row.get("sku")):
                        if sku in open_items:
                            open_items[sku]["offers"].extend(row["offers"])
                        else:
                            open_items[sku] = row
                page_total = integer((payload.get("page") or {}).get("total"))
                if not rows or page_total is None or page >= page_total:
                    break
        products = await self.products(open_items)
        events.append(RawEvent(self.source_id, {
            "kind": "open_box", "items": list(open_items.values()), "products": products,
        }))
        cutoff = (datetime.now(UTC) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S")
        for category_id in self.category_ids:
            cursor = "*"
            for _ in range(self.max_pages):
                payload = await self._api(
                    f"v1/products(onSale=true&percentSavings>=50&categoryPath.id={category_id}&itemUpdateDate>{cutoff})",
                    format="json", show=FIELDS, pageSize=100, cursorMark=cursor,
                )
                rows = payload.get("products")
                if not isinstance(rows, list):
                    raise SourceError("parse_error", "Best Buy clearance response lacks a products list")
                events.append(RawEvent(self.source_id, {"kind": "clearance", "items": rows}))
                next_cursor = payload.get("nextCursorMark")
                if not rows or not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
        return events

    async def refresh(self, listing: dict) -> list[RawEvent]:
        sku, _, edition = listing["external_id"].partition(":")
        if sku_text(sku) is None:
            raise SourceError("parse_error", "Invalid Best Buy SKU")
        products = await self.products([sku])
        kind = "clearance" if edition == "clearance" else "open_box"
        if kind == "clearance":
            rows = [item for item in products.values() if item.get("salePrice") is not None]
        else:
            try:
                rows = open_box_rows(await self._api(f"beta/products/{sku}/openBox"))
            except SourceError as error:
                if error.error_class != "not_found":
                    raise
                rows = []
        event = RawEvent(self.source_id, {"kind": kind, "items": rows, "products": products})
        if any(item.external_id == listing["external_id"] for item in parse_bestbuy(event)):
            return [event]
        return [RawEvent(self.source_id, {"kind": "withdrawn", "listing": {
            "source_id": self.source_id, "external_id": listing["external_id"], "url": listing["url"],
            "title": listing["title_raw"], "price_cents": listing["current_price_cents"], "sku": sku,
            "status": "withdrawn",
        }})]

    async def canary(self) -> str:
        payload = await self._api(f"beta/products/openBox(categoryId={self.category_ids[0]})", page=1)
        return f"Buying Options API returned {len(open_box_rows(payload))} products"
