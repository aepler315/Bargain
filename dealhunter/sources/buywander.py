from __future__ import annotations

import time
from urllib.parse import urljoin, urlsplit

from dealhunter.models import Listing, RawEvent

from .common import HTTPSource, SourceError, condition, epoch, integer, json_object, safe_url


SALE_FORMATS = {"auction", "fixed", "falling_price"}
STATUSES = {"active", "closing", "ended", "sold", "withdrawn"}


def parse_buywander(event: RawEvent) -> list[Listing]:
    payload = event.payload
    if payload.get("kind") == "withdrawn":
        return [Listing(**payload["listing"])]
    rows = payload.get("listings")
    if not isinstance(rows, list):
        raise SourceError("parse_error", "Approved BuyWander feed is missing its listings array")
    listings = []
    for row in rows:
        if not isinstance(row, dict):
            raise SourceError("parse_error", "Approved BuyWander feed contains a non-object listing")
        identifier = row.get("external_id")
        if identifier is None:
            identifier = row.get("id")
        if isinstance(identifier, bool) or not isinstance(identifier, (int, str)):
            raise SourceError("parse_error", "BuyWander listing lacks a usable identifier")
        identifier = str(identifier).strip()
        title = row.get("title")
        url = safe_url(row.get("url"))
        price = integer(row.get("price_cents"))
        sale_format = row.get("sale_format", "auction")
        status = row.get("status", "active")
        end = epoch(row.get("end_at"))
        if (
            not identifier or not isinstance(title, str) or not title.strip() or not url
            or price is None or price < 0 or sale_format not in SALE_FORMATS or status not in STATUSES
            or (sale_format == "auction" and end is None)
        ):
            raise SourceError("parse_error", "BuyWander listing lacks valid title, URL, price, format, status or end date")
        location = row.get("location")
        if isinstance(location, str) and location and "spokane" not in location.casefold():
            continue
        premium = integer(row.get("premium_bps"))
        if premium is not None and not 0 <= premium <= 5000:
            raise SourceError("parse_error", "BuyWander premium_bps is outside the expected range")
        listings.append(Listing(
            source_id="buywander", external_id=identifier, title=title.strip(), url=url, price_cents=price,
            description=str(row.get("description") or ""), sale_format=sale_format, status=status,
            condition=condition(row.get("condition")), category=str(row.get("category") or ""),
            asin=row.get("asin"), gtin=row.get("gtin"), sku=row.get("sku"),
            brand=row.get("brand"), mpn=row.get("mpn"),
            attrs=row["attrs"] if isinstance(row.get("attrs"), dict) else {},
            end_at=end, premium_bps=premium, bid_count=integer(row.get("bid_count")),
            claimed_retail_cents=integer(row.get("claimed_retail_cents")),
            image_url=safe_url(row.get("image_url")), event_id=row.get("event_id"),
            shipping_cents=integer(row.get("shipping_cents")), bid_increment_cents=integer(row.get("bid_increment_cents")),
            fall_step_cents=integer(row.get("fall_step_cents")), fall_interval_s=integer(row.get("fall_interval_s")),
        ))
    return listings


class BuyWanderCollector(HTTPSource):
    """Consume an owner-approved read-only feed without interacting with bidder accounts."""

    source_id = "buywander"

    def __init__(self, feed_url, *, feed_token=None, detail_url=None, max_pages=20, **kwargs):
        target = safe_url(feed_url)
        if target is None or urlsplit(target).scheme != "https":
            raise ValueError("BuyWander feed URL must use HTTPS")
        super().__init__(target, **kwargs)
        self.feed_url = feed_url
        self.feed_token = feed_token
        self.detail_url = detail_url
        self.max_pages = max_pages
        self.last_discovery_complete = True
        self._cached_events: tuple[float, list[RawEvent]] | None = None

    async def _page(self, url, params=None):
        headers = {"Accept": "application/json"}
        if self.feed_token:
            headers["Authorization"] = f"Bearer {self.feed_token}"
        response = await self.request("GET", url, headers=headers, params=params, conditional=True)
        return json_object(response)

    async def discover(self) -> list[RawEvent]:
        events = []
        visited = set()
        url = self.feed_url
        while url and len(events) < self.max_pages:
            if url in visited:
                raise SourceError("parse_error", "BuyWander feed pagination repeats a page")
            visited.add(url)
            payload = await self._page(url)
            rows = payload.get("listings")
            if not isinstance(rows, list):
                raise SourceError("parse_error", "Approved BuyWander feed is missing its listings array")
            events.append(RawEvent(self.source_id, {"listings": rows}))
            next_url = payload.get("next")
            if next_url and not isinstance(next_url, str):
                raise SourceError("parse_error", "BuyWander next page link is invalid")
            url = urljoin(url, next_url) if next_url else None
        self.last_discovery_complete = not url
        self._cached_events = time.monotonic(), events
        return events

    async def refresh(self, listing: dict) -> list[RawEvent]:
        external_id = listing["external_id"]
        if self.detail_url:
            try:
                payload = await self._page(self.detail_url, params={"id": external_id})
            except SourceError as error:
                if error.error_class != "not_found":
                    raise
                payload = {"listings": []}
            if "listing" in payload:
                payload = {"listings": [payload["listing"]]}
            events = [RawEvent(self.source_id, payload)]
        else:
            cache = self._cached_events
            events = cache[1] if cache and time.monotonic() - cache[0] < 15 else await self.discover()
        for event in events:
            for row in event.payload.get("listings") or []:
                if isinstance(row, dict) and str(row.get("external_id", row.get("id"))) == external_id:
                    return [RawEvent(self.source_id, {"listings": [row]}, event.fetched_at)]
        # Absence from a bounded discovery page is not evidence that a lot closed.
        if not self.detail_url:
            return []
        return [RawEvent(self.source_id, {"kind": "withdrawn", "listing": {
            "source_id": self.source_id, "external_id": external_id, "url": listing["url"],
            "title": listing["title_raw"], "price_cents": listing["current_price_cents"],
            "sale_format": listing["sale_format"], "end_at": listing.get("auction_end_at"), "status": "withdrawn",
        }})]

    async def canary(self) -> str:
        payload = await self._page(self.feed_url)
        items = parse_buywander(RawEvent(self.source_id, {"listings": payload.get("listings")}))
        return f"Approved feed returned {len(items)} Spokane listings on the first page"
