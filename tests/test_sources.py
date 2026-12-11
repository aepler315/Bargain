import asyncio
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from dealhunter.models import RawEvent
from dealhunter.sources import SourceError, parse
from dealhunter.sources.bestbuy import open_box_rows
from dealhunter.sources.buywander import BuyWanderCollector
from dealhunter.sources.common import HTTPSource
from dealhunter.sources.keepa import DAY, KEEPAMINUTE_OFFSET, KeepaBudget, KeepaCollector, live_offer_details, product_baseline


FIXTURES = Path(__file__).with_name("fixtures") / "sources"
ASIN = "B012345678"
NOW = int(datetime(2026, 12, 11, tzinfo=UTC).timestamp())


def test_voltage_uses_public_lot_id_and_local_time_and_detail_extension():
    events = [
        RawEvent("voltage", {
            "kind": "event", "html": (FIXTURES / "voltage_event.html").read_text(),
            "url": "https://voltagebids.com/Event/Details/123/sale", "event_id": "123",
        }),
        RawEvent("voltage", {
            "kind": "lot", "html": (FIXTURES / "voltage_detail.html").read_text(),
            "url": "https://voltagebids.com/Event/LotDetails/111/samsung-990-pro",
        }),
    ]
    card, detail = (parse(event)[0] for event in events)
    assert card.external_id == detail.external_id == "111"
    assert card.end_at == datetime(2026, 12, 14, 3, 1, tzinfo=UTC).timestamp()
    assert detail.end_at - card.end_at == 240
    assert detail.bid_increment_cents == 300
    assert detail.event_id == "123"
    assert detail.price_cents == 4300 and detail.bid_count == 7
    assert "MZ-V9P2T0B" in detail.description


def test_bargain_parses_prices_and_end_date_using_public_payload():
    items = [
        {
            "listing_id": "42", "listing_type": "auction", "title": "Power supply",
            "description": "<b>Corsair 850 W</b>", "current_price": "12.00",
            "retail_price": "95.00", "end_time": "2026-12-13 19:00:00", "condition_description": "Open Box",
        },
        {
            "listing_id": 42, "listing_type": "falling_price", "title": "Tent",
            "current_price": 30, "drop_amount": "0.05", "drop_interval_seconds": 15,
        },
    ]
    auction, falling = parse(RawEvent("bargain_reboot", {"listings": items, "base": "https://www.bargainreboot.com/"}))
    assert auction.external_id == "auction:42" and falling.external_id == "falling_price:42"
    assert auction.end_at == datetime(2026, 12, 13, 19, tzinfo=UTC).timestamp()
    assert auction.condition == "open_box" and auction.claimed_retail_cents == 9500
    assert auction.description == "Corsair 850 W" and auction.bid_increment_cents == 100
    assert falling.fall_step_cents == 5 and falling.fall_interval_s == 15


def test_bargain_estimates_schedule_rate_from_observed_prices_without_forecasting_price():
    item = {"listing_id": 42, "listing_type": "falling_price", "title": "Tent", "current_price": 30}
    event = RawEvent("bargain_reboot", {
        "listings": [item], "base": "https://www.bargainreboot.com/",
        "prior": {"current_price_cents": 3020, "last_seen_at": NOW - 60},
    }, NOW)
    listing = parse(event)[0]
    assert listing.price_cents == 3000
    assert listing.fall_step_cents == 1 and listing.fall_interval_s == 3
    assert listing.attrs["falling_price_rate_estimated"]


def test_keepa_uses_each_deal_type_index_and_does_not_verify_discovery_prices():
    current = [-1] * 28
    current[9] = 6999
    current[20] = 8500
    item = {"asin": ASIN, "title": "Audio interface", "current": current, "warehouseCondition": 2}
    warehouse = parse(RawEvent("keepa", {"price_type": 9, "deals": [item]}))[0]
    used = parse(RawEvent("keepa", {"price_type": 20, "deals": [item]}))[0]
    assert warehouse.external_id.endswith(":warehouse_like_new") and warehouse.price_cents == 6999
    assert used.external_id.endswith(":used_very_good") and used.price_cents == 8500
    assert warehouse.verified_at is None


def test_keepa_baseline_uses_weighted_stock_coverage_and_price_cap():
    now_minute = NOW // 60 - KEEPAMINUTE_OFFSET
    sku_history = {
        "csv": [
            [now_minute - 181 * 1440, -1, now_minute - 30 * 1440, 10000],
            [now_minute - 181 * 1440, 23000, now_minute - 50 * 1440, 19000],
        ],
        "stats": {"current": [10000, 19000], "avg30": [10000, 19000]},
    }
    baseline = product_baseline(sku_history, NOW)
    assert baseline["baseline_90d_cents"] == 19000
    assert baseline["baseline_180d_cents"] == 23000
    assert baseline["current_new_cents"] == 10000
    assert baseline["baseline_updated_at"] == NOW
    assert product_baseline({"csv": [[], [now_minute - 1440, 23000]]}, NOW)["baseline_90d_cents"] is None


def test_keepa_live_offer_requires_exact_condition_and_known_shipping():
    offers = [
        {"isWarehouseDeal": True, "condition": 2, "isShippable": True, "offerCSV": [1, 3000, 400]},
        {"isWarehouseDeal": True, "condition": 2, "isShippable": True, "offerCSV": [1, 2000, -1]},
        {"isWarehouseDeal": False, "condition": 2, "isShippable": True, "offerCSV": [1, 1900, 500]},
        {"isWarehouseDeal": True, "condition": 3, "isShippable": True, "offerCSV": [1, 2900, 0]},
        {"isWarehouseDeal": True, "condition": 2, "isShippable": True, "offerCSV": [1, 1999, 0]},
    ]
    product = {"offers": offers, "liveOffersOrder": [0, 1, 2, 3]}
    assert live_offer_details(product, f"{ASIN}:warehouse_like_new") == (3000, 400)
    assert live_offer_details(product, f"{ASIN}:used_like_new") == (1900, 500)


def test_keepa_records_error_token_metadata():
    async def run():
        def handler(request):
            assert request.url.params["key"] == "secret"
            return httpx.Response(429, headers={"Retry-After": "9"}, json={
                "tokensLeft": -4, "refillRate": 20, "refillIn": 1000, "tokensConsumed": 0,
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter = KeepaCollector("secret", client=client, user_agent="test", min_interval_s=0)
            with pytest.raises(SourceError) as failed:
                await adapter.product(asin=ASIN, kind="verify")
            assert failed.value.error_class == "http_429" and failed.value.retry_after == 9
            assert adapter.observations[0]["tokensLeft"] == -4
            assert adapter.budget.snapshot()["refillRate"] == 20

    asyncio.run(run())


def test_keepa_verification_takes_priority_over_waiting_baseline():
    async def run():
        budget = KeepaBudget()
        budget.observe({"tokensLeft": 600, "refillRate": 20, "refillIn": 60000})
        order = []

        async def spend(kind):
            async with budget.request_slot(kind, 1):
                order.append(kind)

        async with budget.request_slot("deal_sweep", 1):
            tasks = [asyncio.create_task(spend("baseline")), asyncio.create_task(spend("verify"))]
            await asyncio.sleep(0)
        await asyncio.gather(*tasks)
        assert order == ["verify", "baseline"]

    asyncio.run(run())


def test_bestbuy_only_stores_public_offer_fields_and_uses_lowest_duplicate():
    rows = open_box_rows({"results": [{
        "sku": "1234567", "names": {"title": "Audio interface"}, "prices": {"current": 200},
        "links": {"product": "https://api.bestbuy.com/product?apiKey=secret"},
        "offers": [
            {"condition": "excellent", "prices": {"current": 81}},
            {"condition": "excellent", "prices": {"current": 79.99}},
        ],
    }]})
    assert "secret" not in repr(rows)
    item = parse(RawEvent("bestbuy", {
        "kind": "open_box", "items": rows, "products": {"1234567": {
            "upc": "012345678905", "modelNumber": "UI-200", "manufacturer": "Test",
        }},
    }))[0]
    assert item.price_cents == 7999 and item.current_new_cents == 20000
    assert item.baseline_source == "bestbuy" and item.gtin == "012345678905"


def test_buywander_pagination_stays_on_approved_feed_origin():
    async def run():
        item = {
            "id": 42, "title": "Tent", "url": "https://buywander.com/auctions/42",
            "price_cents": 900, "end_at": NOW + DAY,
        }
        requests = []

        def handler(request):
            requests.append(str(request.url))
            assert request.headers["Authorization"] == "Bearer demo"
            return httpx.Response(200, json={"listings": [item], "next": "https://wrong.example/feed"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter = BuyWanderCollector(
                "https://feed.example/data", feed_token="demo", client=client,
                user_agent="test", min_interval_s=0,
            )
            with pytest.raises(SourceError, match="configured origin"):
                await adapter.discover()
            assert requests == ["https://feed.example/data"]
        lot = parse(RawEvent("buywander", {"listings": [item]}))[0]
        assert lot.external_id == "42" and lot.end_at == NOW + DAY

    asyncio.run(run())


def test_public_source_robots_denial_does_not_fetch_forbidden_path():
    async def run():
        def handler(request):
            assert request.url.path == "/robots.txt"
            return httpx.Response(200, text="User-agent: *\nDisallow: /private")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter = HTTPSource(
                "https://example.test", min_interval_s=0, user_agent="DealHunter",
                public_site=True, client=client,
            )
            with pytest.raises(SourceError) as error:
                await adapter.request("GET", "/private")
            assert error.value.error_class == "robots_denied"
            assert adapter.request_count == 1

    asyncio.run(run())
