from __future__ import annotations

import re
from fractions import Fraction
from urllib.parse import urlencode, urljoin, urlsplit

from selectolax.lexbor import LexborHTMLParser

from dealhunter.models import Listing, RawEvent

from .common import HTTPSource, SourceError, condition, epoch, integer, json_object, money, safe_url


EVENT_PATH = re.compile(r"^/Event/Details/(\d+)(?:/|$)", re.I)
LOT_PATH = re.compile(r"^/Event/LotDetails/(\d+)(?:/|$)", re.I)
FORMATS = {"auction": "auction", "falling_price": "falling_price", "buy_now": "fixed", "fixed": "fixed"}


def node_text(root, selector, default=""):
    node = root.css_first(selector)
    return node.text(separator=" ", strip=True).strip() if node else default


def node_attr(root, selector, attribute):
    node = root.css_first(selector)
    return node.attributes.get(attribute) if node else None


def markup_text(value):
    return LexborHTMLParser(str(value or "")).text(separator=" ", strip=True)


def find_paths(tree, route):
    matches = {}
    for link in tree.css("a[href]"):
        path = link.attributes["href"]
        if (match := route.match(path)) and path.startswith("/") and not path.startswith("//"):
            matches.setdefault(match.group(1), path)
    return matches


def voltage_price(card, selector):
    return money(node_text(card, f"{selector} .NumberPart") or node_text(card, selector))


def voltage_end(card):
    return epoch(node_attr(card, '[data-epoch="ending"]', "data-action-time"))


def voltage_card(row, base, event_id):
    path = node_attr(row, ".galleryTitle a", "href")
    image = node_attr(row, ".galleryImage img", "src")
    title = node_attr(row, ".galleryImage img", "alt") or node_text(row, ".bid-conf-title")
    id_match = LOT_PATH.match(path or "")
    price = voltage_price(row, ".awe-rt-CurrentPrice")
    end = voltage_end(row)
    if not id_match or not title or price is None or end is None:
        return None
    next_bid = voltage_price(row, ".awe-rt-MinimumBid")
    bid_count = integer(node_attr(row, ".awe-rt-AcceptedListingActionCount", "data-previous-value"))
    return Listing(
        source_id="voltage", external_id=id_match.group(1), url=urljoin(base, path),
        title=title, price_cents=price, end_at=end, sale_format="auction", condition=condition(title),
        bid_count=bid_count, premium_bps=800, image_url=safe_url(urljoin(base, image)) if image else None,
        event_id=event_id, bid_increment_cents=next_bid - price if next_bid is not None and next_bid > price else None,
    )


def voltage_detail(tree, event):
    payload = event.payload
    prior = payload.get("prior") or {}
    url = payload["url"]
    id_match = LOT_PATH.match(urlsplit(url).path)
    title = node_attr(tree, 'meta[property="og:title"]', "content")
    description = node_attr(tree, 'meta[property="og:description"]', "content") or node_text(tree, "#ListingDescription")
    badge = node_text(tree, ".detail__status-label").lower()
    status = {
        "active": "active", "closing": "closing", "successful": "sold", "sold": "sold",
        "closed": "ended", "unsuccessful": "ended", "ended": "ended", "completed": "ended",
        "canceled": "withdrawn", "cancelled": "withdrawn", "withdrawn": "withdrawn",
    }.get(badge)
    end = voltage_end(tree) or prior.get("auction_end_at")
    price = voltage_price(tree, ".awe-rt-CurrentPrice")
    if price is None and status in ("ended", "sold", "withdrawn"):
        price = prior.get("current_price_cents")
    if not id_match or not title or end is None or price is None or status is None:
        raise SourceError("parse_error", "Voltage lot is missing price, title, end date, or recognized status")
    next_bid = voltage_price(tree, ".awe-rt-MinimumBid")
    image = node_attr(tree, 'meta[property="og:image"]', "content") or node_attr(tree, "#previewimg", "src")
    return Listing(
        source_id="voltage", external_id=id_match.group(1), url=url, title=title, description=description,
        price_cents=price, end_at=end, sale_format="auction", status=status,
        condition=condition(f"{description} {title}"),
        bid_count=integer(node_attr(tree, ".awe-rt-AcceptedListingActionCount", "data-previous-value")),
        premium_bps=800, image_url=safe_url(urljoin(url, image)) if image else None,
        event_id=next(iter(find_paths(tree, EVENT_PATH)), prior.get("event_id")),
        bid_increment_cents=next_bid - price if next_bid is not None and next_bid > price else None,
    )


def parse_voltage(event: RawEvent) -> list[Listing]:
    payload = event.payload
    if payload.get("kind") == "withdrawn":
        return [Listing(**payload["listing"])]
    tree = LexborHTMLParser(payload["html"])
    if payload.get("kind") == "lot":
        return [voltage_detail(tree, event)]
    if payload.get("kind") != "event":
        raise SourceError("parse_error", "Unrecognized Voltage event type")
    rows = tree.css(".galleryUnit")
    listings = [item for row in rows if (item := voltage_card(row, payload["url"], payload["event_id"]))]
    if rows and len(listings) / len(rows) < 0.95:
        raise SourceError("parse_error", f"Voltage price, title and end date filled on {len(listings)}/{len(rows)} lots")
    if not rows and tree.css_first("#EventCatalogFilterForm") is None:
        raise SourceError("parse_error", "Voltage event is missing its lot catalog")
    return listings


class VoltageCollector(HTTPSource):
    source_id = "voltage"

    def __init__(self, index, *, detail_batch=12, **kwargs):
        super().__init__(index, public_site=True, **kwargs)
        self.index = index
        self.detail_batch = detail_batch
        self.last_discovery_complete = True
        self._details_seen: set[str] = set()

    async def _html(self, path, **params):
        response = await self.request("GET", path, params=params or None, conditional=True)
        return response.text

    async def discover(self) -> list[RawEvent]:
        index = await self._html(self.index)
        tree = LexborHTMLParser(index)
        events = find_paths(tree, EVENT_PATH)
        if not events and "current auctions" not in tree.text(separator=" ", strip=True).lower():
            raise SourceError("parse_error", "Voltage event index is missing its current auctions navigation")
        raw = []
        details = {}
        self.last_discovery_complete = True
        for event_id, path in events.items():
            for _ in range(10):
                body = await self._html(path, SortFilterOptions=1)
                url = urljoin(self.index, path)
                raw.append(RawEvent(self.source_id, {"kind": "event", "html": body, "event_id": event_id, "url": url}))
                catalog = LexborHTMLParser(body)
                details.update(find_paths(catalog, LOT_PATH))
                after = node_attr(catalog, ".pagination a[rel=next], .pagination .next a", "href")
                if not after or after == path or not after.startswith("/"):
                    break
                path = after
            else:
                self.last_discovery_complete = False
        self._details_seen.intersection_update(details)
        for lot_id in [value for value in details if value not in self._details_seen][:self.detail_batch]:
            path = details[lot_id]
            try:
                body = await self._html(path)
            except SourceError as error:
                if error.error_class == "not_found":
                    continue
                raise
            raw.append(RawEvent(self.source_id, {"kind": "lot", "html": body, "url": urljoin(self.index, path)}))
            self._details_seen.add(lot_id)
        return raw

    async def refresh(self, listing: dict) -> list[RawEvent]:
        url = listing["url"]
        if not LOT_PATH.match(urlsplit(url).path):
            raise SourceError("invalid_url", "Unrecognized Voltage lot path")
        try:
            body = await self._html(url)
        except SourceError as error:
            if error.error_class != "not_found":
                raise
            return [RawEvent(self.source_id, {"kind": "withdrawn", "listing": {
                "source_id": self.source_id, "external_id": listing["external_id"], "url": url,
                "title": listing["title_raw"], "price_cents": listing["current_price_cents"], "sale_format": "auction",
                "end_at": listing["auction_end_at"], "status": "withdrawn",
            }})]
        prior = {key: listing.get(key) for key in ("auction_end_at", "current_price_cents", "event_id")}
        return [RawEvent(self.source_id, {"kind": "lot", "html": body, "url": url, "prior": prior})]

    async def canary(self) -> str:
        tree = LexborHTMLParser(await self._html(self.index))
        if "current auctions" not in tree.text(separator=" ", strip=True).lower():
            raise SourceError("parse_error", "Voltage current auctions navigation is missing")
        events = find_paths(tree, EVENT_PATH)
        if events:
            event_id, path = next(iter(events.items()))
            sample = RawEvent(self.source_id, {
                "kind": "event", "html": await self._html(path), "event_id": event_id,
                "url": urljoin(self.index, path),
            })
            return f"Current catalog and {len(parse_voltage(sample))} lots parsed"
        return "Current auctions navigation is present with zero events"


def parse_bargain(event: RawEvent) -> list[Listing]:
    payload = event.payload
    if payload.get("kind") == "withdrawn":
        return [Listing(**payload["listing"])]
    if not isinstance(payload.get("listings"), list):
        raise SourceError("parse_error", "Bargain Reboot response lacks a listings list")
    base = payload["base"]
    listings = []
    for row in payload["listings"]:
        if not isinstance(row, dict):
            continue
        listing_type = row.get("listing_type")
        sale_format = FORMATS.get(listing_type)
        id_value = integer(row.get("listing_id"))
        title = markup_text(row.get("title")) or markup_text(row.get("description"))
        price = money(row.get("current_price"))
        # Both values are used as UTC by the site's public browser code.
        end = epoch(row.get("end_time") or row.get("listing_end_date_time"), local_zone="UTC")
        if not id_value or not sale_format or not title or price is None or (sale_format == "auction" and end is None):
            continue
        photos = row.get("img") or []
        path = f"?{urlencode({'listing_id': id_value, 'type': listing_type})}"
        complete = row.get("ended") in (True, 1, "1", "true")
        sold = row.get("sold") in (True, 1, "1", "true")
        is_withdrawn = row.get("status") in ("withdrawn", "canceled", "cancelled")
        step = money(row.get("drop_amount"))
        interval = integer(row.get("drop_interval_seconds"))
        estimated = False
        if sale_format == "falling_price" and not (step and interval):
            prior = payload.get("prior") or {}
            previous_price = integer(prior.get("current_price_cents"))
            previous_time = integer(prior.get("last_seen_at"))
            if previous_price is not None and previous_time is not None:
                elapsed = event.fetched_at - previous_time
                drop = previous_price - price
                if 30 <= elapsed <= 1800 and drop > 0:
                    rate = Fraction(drop, elapsed).limit_denominator(60)
                    step, interval = (rate.numerator, rate.denominator) if rate else (1, round(elapsed / drop))
                    estimated = True
        listings.append(Listing(
            source_id="bargain_reboot", external_id=f"{listing_type}:{id_value}", url=urljoin(base, path),
            title=title, description=" ".join(filter(None, (markup_text(row.get("description")), markup_text(row.get("notes"))))),
            price_cents=price, sale_format=sale_format, category=markup_text(row.get("category_name")),
            condition=condition(row.get("condition_description") or f"{title} {row.get('notes') or ''}"),
            bid_count=integer(row.get("bid_count")),
            premium_bps=0, claimed_retail_cents=money(row.get("retail_price")), end_at=end,
            status="withdrawn" if is_withdrawn else "sold" if sold else "ended" if complete else "active",
            image_url=safe_url(urljoin(base, photos[0])) if isinstance(photos, list) and photos and isinstance(photos[0], str) else None,
            fall_step_cents=step, fall_interval_s=interval,
            attrs={"falling_price_rate_estimated": True} if estimated else {},
            bid_increment_cents=100 if sale_format == "auction" else None,
        ))
    count = len(payload["listings"])
    if count and len(listings) / count < 0.95:
        raise SourceError("parse_error", f"Bargain Reboot normalized {len(listings)}/{count} listing records")
    return listings


class BargainCollector(HTTPSource):
    source_id = "bargain_reboot"

    def __init__(self, index, *, max_pages=20, **kwargs):
        super().__init__(index, public_site=True, **kwargs)
        self.index = index
        self.max_pages = max_pages
        self.last_discovery_complete = True

    async def _page(self, page):
        response = await self.request(
            "GET", "/load_listings.php", params={"type": "all_listings", "page": page, "limit": 12},
            conditional=True,
        )
        payload = json_object(response)
        if not isinstance(payload.get("listings"), list):
            raise SourceError("parse_error", "Bargain Reboot catalog is missing its listings array")
        return payload

    async def discover(self) -> list[RawEvent]:
        events = []
        self.last_discovery_complete = True
        for page in range(1, self.max_pages + 1):
            payload = await self._page(page)
            events.append(RawEvent(self.source_id, {"listings": payload["listings"], "base": self.index}))
            if not payload.get("hasMore") or not payload["listings"]:
                break
        else:
            self.last_discovery_complete = False
        return events

    async def refresh(self, listing: dict) -> list[RawEvent]:
        listing_type, _, id_value = listing["external_id"].partition(":")
        if listing_type not in FORMATS or integer(id_value) is None:
            raise SourceError("parse_error", "Invalid Bargain Reboot listing identifier")
        try:
            response = await self.request(
                "GET", "/listing_details.php", params={"listing_id": id_value, "type": listing_type},
                conditional=True,
            )
            payload = json_object(response)
        except SourceError as error:
            if error.error_class != "not_found":
                raise
            payload = {}
        if integer(payload.get("listing_id")) == integer(id_value):
            payload.setdefault("listing_type", listing_type)
            if listing_type == "falling_price":
                response = await self.request("GET", "/get_prices.php", params={"ids": id_value})
                try:
                    live_rows = response.json()
                except ValueError:
                    raise SourceError("parse_error", "Bargain Reboot live price response is invalid") from None
                if not isinstance(live_rows, list):
                    raise SourceError("parse_error", "Bargain Reboot live price response lacks an array")
                for row in live_rows:
                    if integer(row.get("listing_id")) == integer(id_value) and money(row.get("price")) is not None:
                        payload["current_price"] = row["price"]
                        break
            prior = {key: listing.get(key) for key in ("last_seen_at", "current_price_cents")}
            return [RawEvent(self.source_id, {"listings": [payload], "base": self.index, "prior": prior})]
        if payload and not (payload.get("error") or payload.get("success") is False):
            raise SourceError("parse_error", "Bargain Reboot detail response contains a mismatched listing ID")
        return [RawEvent(self.source_id, {"kind": "withdrawn", "listing": {
            "source_id": self.source_id, "external_id": listing["external_id"], "url": listing["url"],
            "title": listing["title_raw"], "price_cents": listing["current_price_cents"],
            "sale_format": FORMATS[listing_type], "end_at": listing.get("auction_end_at"), "status": "withdrawn",
        }})]

    async def canary(self) -> str:
        payload = await self._page(1)
        items = parse_bargain(RawEvent(self.source_id, {"listings": payload["listings"], "base": self.index}))
        return f"Public catalog returned {len(items)} valid listings"
