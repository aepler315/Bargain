from time import time

from .alerts import health_alert
from .config import read_watchlist
from .db import connect, get_state, initialize, set_state, transaction
from .matching import extract_identity
from .models import Listing
from .service import dump, rescore, store_listing, sync_config, upsert_product


def seed_demo(settings):
    if not settings.demo:
        raise ValueError("Select the isolated demo database with DH_DEMO=1")
    initialize(settings.db_path)
    watchlist = read_watchlist(settings.rules_path)
    now = int(time())
    with connect(settings.db_path) as db, transaction(db):
        if get_state(db, "demo_seeded"):
            return False
        if db.execute("SELECT 1 FROM listings_and_lots LIMIT 1").fetchone():
            raise ValueError("Demo sample cannot be added to a populated database")
        sync_config(db, watchlist)
        db.execute("UPDATE sources SET enabled=1,health='ok',reason='Sample data',last_success_at=?", (now,))
        db.execute("UPDATE sources SET health='disabled' WHERE source_id='buywander'")
        demo_sources = watchlist.model_copy(deep=True)
        demo_sources.sources["buywander"].enabled = True
        entries = (
            ("B0DEMO0001", "Samsung 990 PRO 2TB NVMe SSD", "ssd", "Samsung", "MZ-V9P2T0B", 16999, [
                ("amazon", "B0DEMO0001:warehouse_like_new", 4999, "like_new", "fixed", None),
                ("bestbuy", "sample-ssd:excellent", 6999, "open_box", "fixed", None),
            ]),
            ("B0DEMO0002", "Milwaukee M18 FUEL Hammer Drill 2804-20", "tools", "Milwaukee", "2804-20", 22999, [
                ("voltage", "demo-204", 5200, "open_box", "auction", 24 * 60),
            ]),
            ("B0DEMO0003", "Boss Katana-50 MkII Guitar Combo Amp", "guitar", "Boss", "KTN-50MK2", 24999, [
                ("buywander", "demo-1032", 5500, "open_box", "auction", 72 * 60),
            ]),
            ("B0DEMO0004", "Coleman Sundome 6-Person Camping Tent", "camping", "Coleman", "2000036401", 14999, [
                ("bargain_reboot", "falling_price:99", 2400, "open_box", "falling_price", 7 * 3600),
                ("walmart", "sample-camping:rollback", 4999, "new", "fixed", None),
            ]),
            ("B0DEMO0005", "MSI GeForce RTX 4070 SUPER Graphics Card", "computer_components", "MSI", "RTX4070SUPER", 56999, [
                ("bestbuy", "sample-gpu:excellent", 24999, "open_box", "fixed", None),
            ]),
            ("B0DEMO0006", "Pioneer DMH-1770NEX Wireless CarPlay Receiver", "car_audio", "Pioneer", "DMH-1770NEX", 29999, [
                ("voltage", "demo-221", 6400, "like_new", "auction", 118 * 60),
            ]),
            ("B0DEMO0007", "Yamaha Pacifica 112V Electric Guitar", "guitar", "Yamaha", "PAC112V", 32999, [
                ("voltage", "demo-263", 14000, "unknown", "auction", 4 * 3600),
            ]),
        )
        links = {
            "amazon": "https://www.amazon.com/", "walmart": "https://www.walmart.com/",
            "bestbuy": "https://www.bestbuy.com/",
            "voltage": "https://voltagebids.com/", "buywander": "https://buywander.com/",
            "bargain_reboot": "https://www.bargainreboot.com/",
        }
        for asin, title, category, brand, mpn, baseline, offers in entries:
            baseline_fields = dict(
                baseline_90d_cents=baseline, baseline_180d_cents=baseline + 2000,
                avg_30d_cents=baseline + 1000, current_new_cents=baseline + 500,
                baseline_source="keepa", baseline_confidence=1.0, baseline_updated_at=now - 3600,
            )
            identity = extract_identity({"title": title, "brand": brand, "mpn": mpn})
            upsert_product(db, asin, title, category, identity, baseline_fields)
            for source, external_id, price, condition, sale_format, ends_in in offers:
                item = Listing(
                    source, external_id, links[source], title, price,
                    sale_format=sale_format, condition=condition, category=category, asin=asin,
                    brand=brand, mpn=mpn, end_at=now + ends_in if ends_in else None,
                    event_id="sample-event" if sale_format == "auction" else None,
                    bid_count=4 if sale_format == "auction" else None,
                    verified_at=now if source in {"amazon", "walmart", "bestbuy"} else None,
                    fall_step_cents=5 if sale_format == "falling_price" else None,
                    fall_interval_s=15 if sale_format == "falling_price" else None,
                )
                listing_id = store_listing(db, item, now, demo_sources)
                if source == "amazon":
                    db.execute("UPDATE listings_and_lots SET first_seen_at=? WHERE listing_id=?", (now - 25 * 60, listing_id))
                rescore(db, listing_id, demo_sources, now)
        latest = db.execute("SELECT product_id,title FROM canonical_products WHERE asin='B0DEMO0007'").fetchone()
        pending = store_listing(db, Listing(
            "bargain_reboot", "buy_now:sample-140", links["bargain_reboot"], "Yamaha Pacifica electric guitar",
            8900, condition="open_box", category="guitar",
        ), now, demo_sources)
        db.execute(
            """INSERT INTO match_reviews(listing_id,candidates_json) VALUES (?,?)
               ON CONFLICT(listing_id) DO UPDATE SET candidates_json=excluded.candidates_json""",
            (pending, dump([{"product_id": latest[0], "title": latest[1], "confidence": 0.81}])),
        )
        for index, source in enumerate(links):
            db.execute(
                """INSERT INTO collector_runs(source_id,job,started_at,finished_at,http_requests,items_parsed,
                     field_fill_json,tokens_spent,outcome) VALUES (?,'sweep',?,?,?,?,?,?,?)""",
                (source, now - 96 - index * 13, now - 78 - index * 13, 4 + index, 11 + index * 3,
                 dump({"title": 1.0, "price": 1.0, "end_at": 1.0}), 0, "ok"),
            )
            set_state(db, f"canary:{source}", "Sample payload parsed")
        for index in range(9):
            db.execute(
                """INSERT INTO token_ledger(observed_at,endpoint,priority,tokens_left,tokens_spent,refill_rate,refill_in_ms)
                   VALUES (?,'deal','deal_sweep',?,5,20,700)""", (now - index * 300, 1138 - index * 12),
            )
        health_alert(db, "buywander", "Sample mode. Live access uses the owner-approved feed.", now)
        db.execute("UPDATE sent_alerts SET delivery_status='sent' WHERE alert_type IN ('new_deal','parser_health')")
        db.execute("DELETE FROM pipeline_jobs")
        set_state(db, "demo_seeded", now)
        set_state(db, "worker_heartbeat", now)
    return True
