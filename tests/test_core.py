import asyncio
import json
from time import time

from dealhunter.config import Settings, read_watchlist
from dealhunter.db import backup, connect, get_state, initialize, transaction
from dealhunter.matching import extract_identity
from dealhunter.models import Listing, RawEvent
from dealhunter.service import replay, store_listing, store_raw, sync_config, upsert_product
from dealhunter.worker import Worker


def test_idempotent_snapshots_and_late_events(tmp_path):
    db_path = tmp_path / "state.db"
    initialize(db_path)
    rules = read_watchlist(tmp_path / "missing.yaml")
    item = Listing(
        "voltage", "lot-1", "https://voltagebids.com/Listing/1", "Milwaukee M18 drill", 2400,
        sale_format="auction", end_at=3_000, condition="open_box",
    )
    with connect(db_path) as db, transaction(db):
        sync_config(db, rules)
        first = store_listing(db, item, 1_000, rules)
        assert first == store_listing(db, item, 1_005, rules)
        item.end_at = 3_120
        assert first == store_listing(db, item, 1_010, rules)
        item.price_cents = 900
        store_listing(db, item, 1_009, rules)
        row = db.execute("SELECT * FROM listings_and_lots WHERE listing_id=?", (first,)).fetchone()
        assert row["current_price_cents"] == 2400
        assert row["end_extended_count"] == 1
        assert db.execute("SELECT COUNT(*) FROM price_snapshots").fetchone()[0] == 2
        assert json.loads(row["attrs_json"]) == {}


def test_raw_event_replay_scoring_and_soft_close_dedup(tmp_path):
    now = int(time())
    worker = Worker(Settings(db_path=tmp_path / "worker.db", rules_path=tmp_path / "rules.yaml", demo=True))
    try:
        worker.watchlist.sources["buywander"].enabled = True
        title = "Samsung 990 PRO 2TB NVMe SSD"
        with transaction(worker.db):
            sync_config(worker.db, worker.watchlist)
            product = extract_identity({"title": title, "brand": "Samsung"})
            upsert_product(worker.db, "B0TEST1234", title, "ssd", product, {
                "baseline_90d_cents": 20000, "baseline_180d_cents": 22000,
                "baseline_source": "keepa", "baseline_confidence": 1, "baseline_updated_at": now,
            })
            store_raw(worker.db, RawEvent("buywander", {"broken": True}, now))
        worker._parse_events()
        dead = worker.db.execute("SELECT dead_id FROM dead_letters WHERE stage='parse'").fetchone()[0]
        replay(worker.db, dead)
        worker._parse_events()
        assert worker.db.execute("SELECT count(*) FROM dead_letters WHERE resolved_at IS NULL").fetchone()[0] == 1

        listing = {
            "id": "lot-23", "title": title, "url": "https://buywander.com/auctions",
            "asin": "B0TEST1234", "condition": "open_box", "end_at": now + 299, "price_cents": 2500,
        }
        for price, end_at in [(2500, now + 299), (2500, now + 299), (2400, now + 310), (2400, now + 298)]:
            event = {"listings": [{**listing, "price_cents": price, "end_at": end_at}]}
            with transaction(worker.db):
                store_raw(worker.db, RawEvent("buywander", event, now))
            worker._parse_events()
            worker._score_queue()
        alerts = worker.db.execute("SELECT alert_type,dedup_key FROM sent_alerts ORDER BY alert_id").fetchall()
        assert [row["alert_type"] for row in alerts] == ["new_deal", "closing_soon", "closing_soon"]
        assert len({row["dedup_key"] for row in alerts}) == 3
        assert worker.db.execute("SELECT qualified FROM listing_scores").fetchone()[0] == 1
    finally:
        worker.db.close()


def test_worker_heartbeat_and_database_restore(tmp_path):
    settings = Settings(db_path=tmp_path / "live.db", rules_path=tmp_path / "rules.yaml", demo=True)

    async def run():
        task = asyncio.create_task(Worker(settings).run())
        try:
            for _ in range(30):
                with connect(settings.db_path) as db:
                    if get_state(db, "worker_heartbeat"):
                        return
                await asyncio.sleep(0.01)
            assert False, "Worker did not record a heartbeat"
        finally:
            task.cancel()
            result, = await asyncio.gather(task, return_exceptions=True)
            assert isinstance(result, asyncio.CancelledError)

    initialize(settings.db_path)
    asyncio.run(run())
    snapshot = tmp_path / "backup.db"
    restored = tmp_path / "restored.db"
    with connect(settings.db_path) as db:
        backup(db, snapshot)
    with connect(snapshot) as db:
        backup(db, restored)
    initialize(restored)
    with connect(restored) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("SELECT count(*) FROM sources").fetchone()[0] == 5
        assert get_state(db, "worker_heartbeat")
