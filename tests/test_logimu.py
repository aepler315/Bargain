import asyncio
from datetime import UTC, datetime, timedelta
from time import time

import httpx

from dealhunter.config import Settings, SourceSettings, read_watchlist
from dealhunter.db import connect, initialize, transaction
from dealhunter.service import listing_verdict, store_listing, sync_config
from dealhunter.sources.logimu import LogimuCollector, baseline, parse_logimu


def history(now):
    date = datetime.fromtimestamp(now, UTC).date()
    return {
        "asin": "B0TEST1234", "title": "Samsung 990 PRO 2TB NVMe SSD", "brand": "Samsung",
        "as_of": datetime.fromtimestamp(now, UTC).isoformat(), "upc": "887276657004",
        "buybox_price_history": {"points": [
            {"date": str(date - timedelta(days=days)), "price": 180}
            for days in range(1, 181, 3)
        ]},
    }


def test_amazon_live_offers_score_against_daily_history(tmp_path):
    settings = Settings(db_path=tmp_path / "state.db", logimu_api_key="mock")
    initialize(settings.db_path)
    now = int(time())

    def api(request):
        assert request.headers["X-API-KEY"] == "mock"
        if request.url.path == "/v1/product":
            return httpx.Response(200, json=history(now))
        if request.url.path == "/v1/offers":
            assert request.url.params["include_used"] == "true"
            return httpx.Response(200, json={
                "source": "live", "currency": "USD", "current_sellers": {"sellers": [
                    {"seller": "Amazon Resale", "condition_class": "used_like_new", "price": 45, "shipping_cost": 2},
                    {"seller": "Unknown delivery", "condition_class": "used_like_new", "price": 1},
                ]},
            })
        if request.url.path == "/v1/serp":
            return httpx.Response(200, json={"search_results": [{"asin": "B0TEST1234"}]})
        assert request.url.path == "/v1/deals"
        return httpx.Response(200, json={"deals": []})

    async def discover():
        async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as client:
            source = LogimuCollector("amazon", SourceSettings(min_interval_s=.2), settings,
                                     min_interval_s=0, user_agent="test", client=client)
            return await source.discover()

    event, = asyncio.run(discover())
    listing, = parse_logimu(event)
    assert listing.external_id == "B0TEST1234:warehouse_like_new"
    assert listing.price_cents + listing.shipping_cents == 4700
    watchlist = read_watchlist(tmp_path / "rules.yaml")
    with connect(settings.db_path) as db, transaction(db):
        sync_config(db, watchlist)
        item_id = store_listing(db, listing, event.fetched_at, watchlist)
        row = dict(db.execute("SELECT * FROM listings_and_lots WHERE listing_id=?", (item_id,)).fetchone())
        _, verdict = listing_verdict(db, row, watchlist, event.fetched_at)
        assert verdict["qualified"]
        assert verdict["baseline_source"] == "logimu"
        assert verdict["baseline_cents"] == 18000
        assert db.execute("SELECT sum(credits) FROM retail_credit_reservations").fetchone()[0] == 4


def test_walmart_requires_live_price_stock_and_store_near_spokane(tmp_path):
    settings = Settings(db_path=tmp_path / "state.db", logimu_api_key="mock")
    initialize(settings.db_path)
    distance = 22

    def api(request):
        assert request.url.params["country"] == "walmart"
        if request.url.path == "/v1/serp":
            return httpx.Response(200, json={"search_results": [
                {"item_id": "1234", "price": {"value": 45}, "list_price": {"value": 79}},
            ]})
        assert request.url.params["zip"] == "99216"
        return httpx.Response(200, json={
            "source": "live", "in_stock": True, "price": 48, "title": "Coleman Camping Tent",
            "zip_match": {"zip": "99216", "distance_miles": distance, "store_name": "Spokane Valley"},
        })

    async def discover():
        async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as client:
            source = LogimuCollector("walmart", SourceSettings(), settings,
                                     min_interval_s=0, user_agent="test", client=client)
            return await source.discover()

    assert asyncio.run(discover()) == []
    distance = 4
    event, = asyncio.run(discover())
    listing, = parse_logimu(event)
    assert listing.price_cents == 4800
    assert listing.attrs["store_name"] == "Spokane Valley"
    assert listing.attrs["retail_evidence"] is None
    assert baseline({"price_history": []}, int(time()), walmart=True) is None
