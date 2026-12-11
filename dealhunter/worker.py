import asyncio
from datetime import datetime
import json
import logging
from random import uniform
from time import time
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
import httpx

from .alerts import Dispatcher, health_alert
from .config import read_watchlist, resolve_sources
from .db import backup, connect, get_state, initialize, retain, set_state, transaction
from .matching import extract_identity
from .models import RawEvent
from .service import (
    dead_letter, dump, enqueue, enqueue_product_scores, listing_verdict, resolve_listing_match,
    rescore, store_listing, store_raw, store_retail_baseline, sync_config, upsert_product,
)
from .sources import make_collectors, parse
from .sources.common import SourceError
from .sources.keepa import current_deal_price, product_baseline
from .sources.logimu import ASIN, baseline as retail_baseline


LOG = logging.getLogger(__name__)
LOCAL_ZONE = ZoneInfo("America/Los_Angeles")
RETRY = {"timeout": (4, 5, 300), "http_5xx": (4, 10, 600), "http_429": (6, 60, 3600)}


def now_s():
    return int(time())


class Worker:
    def __init__(self, settings):
        self.settings = settings
        initialize(settings.db_path)
        self.db = connect(settings.db_path)
        self.watchlist = read_watchlist(settings.rules_path)
        self.settings.sources = resolve_sources(self.watchlist)
        self.collectors = {} if settings.demo else make_collectors(settings)
        self._wire_keepa()
        self.source_tasks = {}
        self.scheduler = AsyncIOScheduler(timezone=LOCAL_ZONE)
        with transaction(self.db):
            sync_config(self.db, self.watchlist)
            self._mark_unconfigured()
            self.db.execute(
                "UPDATE collector_runs SET outcome='failed',finished_at=? WHERE outcome='running'", (now_s(),)
            )

    @property
    def keepa(self):
        return self.collectors.get("keepa")

    def _wire_keepa(self):
        if self.keepa:
            self.keepa.known_deal = lambda external_id, price: self.db.execute(
                """SELECT 1 FROM listings_and_lots WHERE source_id='keepa' AND external_id=?
                   AND current_price_cents=? AND status='active'""", (external_id, price)
            ).fetchone() is not None

    def _mark_unconfigured(self):
        for source_id, config in self.settings.sources.items():
            if source_id in self.collectors:
                self.db.execute(
                    "UPDATE sources SET health='idle',reason=NULL WHERE source_id=? AND health IN ('unconfigured','disabled')",
                    (source_id,),
                )
                continue
            reason = "Sample data" if self.settings.demo else "Source disabled"
            state = "disabled"
            if config.enabled and not self.settings.demo:
                state = "unconfigured"
                reason = {
                    "keepa": "Set KEEPA_KEY",
                    "bestbuy": "Set BESTBUY_KEY",
                    "amazon": "Set LOGIMU_API_KEY",
                    "walmart": "Set LOGIMU_API_KEY",
                    "buywander": "Set BUYWANDER_FEED_URL to the owner-approved Spokane feed",
                }.get(source_id, "Source configuration is incomplete")
                if config.product_pages and not config.product_pages.poll_pages:
                    state, reason = "idle", "Saved Walmart product pages are accepted"
            self.db.execute("UPDATE sources SET health=?,reason=? WHERE source_id=?", (state, reason, source_id))

    def _flush_tokens(self):
        if not self.keepa:
            return
        while self.keepa.observations:
            item = self.keepa.observations.popleft()
            self.db.execute(
                """INSERT INTO token_ledger(observed_at,endpoint,priority,tokens_left,tokens_spent,refill_rate,refill_in_ms)
                   VALUES (?,?,?,?,?,?,?)""",
                tuple(item.get(key) for key in
                      ("observed_at", "endpoint", "priority", "tokensLeft", "tokensConsumed", "refillRate", "refillIn")),
            )

    def _blocked(self, source_id, now):
        row = self.db.execute("SELECT paused_until FROM sources WHERE source_id=?", (source_id,)).fetchone()
        return bool(row and row[0] and row[0] > now)

    def _schedule_sources(self, now):
        for source_id in self.collectors:
            source = self.db.execute("SELECT * FROM sources WHERE source_id=?", (source_id,)).fetchone()
            interval = self.settings.sources[source_id].interval_s
            if source_id == "keepa":
                stats = self.db.execute(
                    "SELECT coalesce(sum(tokens_spent),0) FROM token_ledger WHERE observed_at>=?", (now - 1800,)
                ).fetchone()
                spare = self.keepa.budget.snapshot()["refillRate"] - stats[0] / 30
                interval = max(180, min(900, round(interval * 7 / max(1, spare))))
            if source["health"] == "degraded":
                interval *= 4
            for kind, period in (("sweep", interval), ("canary", 1800)):
                last = int(get_state(self.db, f"last:{kind}:{source_id}", "0"))
                if last + period <= now and not self._blocked(source_id, now):
                    # A scheduled run must never push forward a job's retry backoff.
                    self.db.execute(
                        "INSERT OR IGNORE INTO pipeline_jobs(kind,ref,due_at) VALUES (?,?,?)", (kind, source_id, now)
                    )

    def _run_start(self, source_id, kind):
        return self.db.execute(
            "INSERT INTO collector_runs(source_id,job,started_at) VALUES (?,?,?)", (source_id, kind, now_s())
        ).lastrowid

    def _run_ok(self, run, source_id, kind, count, requests, fields=None, tokens=0):
        now = now_s()
        self.db.execute(
            """UPDATE collector_runs SET finished_at=?,http_requests=?,items_parsed=?,field_fill_json=?,
               tokens_spent=?,outcome='ok' WHERE run_id=?""",
            (now, requests, count, dump(fields) if fields else None, tokens, run),
        )
        self.db.execute(
            "UPDATE sources SET health='ok',reason=NULL,fail_streak=0,last_success_at=?,paused_until=NULL WHERE source_id=?",
            (now, source_id),
        )
        set_state(self.db, f"last:{kind}:{source_id}", now)

    def _fail_source(self, source_id, error, now, *, pause=False):
        row = self.db.execute(
            "SELECT fail_streak,health FROM sources WHERE source_id=?", (source_id,)
        ).fetchone()
        streak = row["fail_streak"] + 1
        degraded = pause or streak >= 3
        reason = str(error)[:350]
        pause_until = now + 21600 if pause else None
        self.db.execute(
            "UPDATE sources SET health=?,fail_streak=?,reason=?,paused_until=coalesce(?,paused_until) WHERE source_id=?",
            ("degraded" if degraded else "failed", streak, reason, pause_until, source_id),
        )
        if degraded:
            health_alert(self.db, source_id, reason, now)

    def _job_failed(self, job, source_id, error, stage="fetch", run=None):
        now = now_s()
        error_class = error.error_class if isinstance(error, SourceError) else type(error).__name__
        attempts = job["attempts"] + 1
        pause = error_class in {"bot_challenge", "robots_denied"}
        with transaction(self.db):
            if run:
                self.db.execute("UPDATE collector_runs SET outcome='failed',finished_at=? WHERE run_id=?", (now, run))
            if source_id and stage == "fetch":
                self._fail_source(source_id, error, now, pause=pause)
                if getattr(error, "retry_after", None):
                    self.db.execute(
                        "UPDATE sources SET paused_until=max(coalesce(paused_until,0),?) WHERE source_id=?",
                        (now + round(error.retry_after), source_id),
                    )
            max_attempts, base, cap = RETRY.get(error_class, (1, 0, 0))
            if attempts < max_attempts:
                delay = min(cap, base * 2 ** (attempts - 1)) * uniform(0.5, 1.5)
                delay = max(delay, getattr(error, "retry_after", None) or 0)
                self.db.execute("UPDATE pipeline_jobs SET attempts=?,due_at=? WHERE kind=? AND ref=?",
                                (attempts, now + max(1, round(delay)), job["kind"], job["ref"]))
            else:
                self._delete_job(job)
                dead_letter(self.db, stage, source_id, job["ref"], error_class, error,
                            {"kind": job["kind"], "payload": json.loads(job["payload_json"])}, attempts)
                if source_id:
                    set_state(self.db, f"last:{job['kind']}:{source_id}", now)

    def _delete_job(self, job):
        self.db.execute("DELETE FROM pipeline_jobs WHERE kind=? AND ref=?", (job["kind"], job["ref"]))

    def _job(self, kind):
        return self.db.execute(
            "SELECT * FROM pipeline_jobs WHERE kind=? AND due_at<=? ORDER BY due_at,ref LIMIT 1",
            (kind, now_s()),
        ).fetchone()

    def _observe_sweep(self, job, source_id, events, run, requests, tokens):
        with transaction(self.db):
            for event in events:
                store_raw(self.db, event)
            # A zero-event complete catalog (for example, no active auction events) still
            # produces a durable sweep checkpoint. The parser handles it after the items.
            store_raw(self.db, RawEvent(source_id, {
                "_sweep": run, "requests": requests, "tokens": tokens, "started_at": job["due_at"],
                "complete": getattr(self.collectors[source_id], "last_discovery_complete", False),
            }))
            set_state(self.db, f"last:sweep:{source_id}", now_s())
            self._delete_job(job)

    def _end_sweep(self, row, payload):
        source = row["source_id"]
        run = payload["_sweep"]
        start = self.db.execute("SELECT started_at FROM collector_runs WHERE run_id=?", (run,)).fetchone()[0]
        parsed = self.db.execute(
            """SELECT count(*) AS n,count(nullif(title_raw,'')) AS titles,count(current_price_cents) AS prices,
                 coalesce(sum(sale_format='auction'),0) AS auctions,
                 coalesce(sum(sale_format='auction' AND auction_end_at IS NOT NULL),0) AS ends
               FROM listings_and_lots WHERE source_id=? AND last_seen_at>=?""",
            (source, start),
        ).fetchone()
        errors = self.db.execute(
            "SELECT count(*) FROM dead_letters WHERE source_id=? AND stage='parse' AND created_at>=?",
            (source, start),
        ).fetchone()[0]
        prior = self.db.execute(
            """SELECT items_parsed FROM collector_runs WHERE source_id=? AND job='sweep' AND outcome='ok'
               AND started_at>=? ORDER BY items_parsed""",
            (source, start - 7 * 86400),
        ).fetchall()
        median = prior[len(prior) // 2][0] if len(prior) >= 3 else 0
        fields = {"title": parsed["titles"] / max(parsed["n"], 1), "price": parsed["prices"] / max(parsed["n"], 1)}
        if parsed["auctions"]:
            fields["end_at"] = parsed["ends"] / parsed["auctions"]
        degraded = errors or (median and parsed["n"] < 0.30 * median)
        if degraded:
            reason = f"{errors} parse errors; {parsed['n']} items parsed (seven-day median {median})"
            self._fail_source(source, reason, row["fetched_at"])
            self.db.execute(
                """UPDATE collector_runs SET finished_at=?,items_parsed=?,http_requests=?,field_fill_json=?,
                   tokens_spent=?,outcome='degraded' WHERE run_id=?""",
                (row["fetched_at"], parsed["n"], payload["requests"], dump(fields), payload["tokens"], run),
            )
        else:
            self._run_ok(run, source, "sweep", parsed["n"], payload["requests"], fields, payload["tokens"])
        if payload["complete"] and not errors:
            self.db.execute(
                """UPDATE listings_and_lots SET missed_sweeps=missed_sweeps+1
                   WHERE source_id=? AND status IN ('active','closing') AND last_seen_at<?""",
                (source, start),
            )
            for listing in self.db.execute(
                """SELECT listing_id FROM listings_and_lots WHERE source_id=? AND missed_sweeps>=2
                   AND status IN ('active','closing')""",
                (source,),
            ):
                enqueue(self.db, "refresh", listing[0], row["fetched_at"])
                enqueue(self.db, "score", listing[0], row["fetched_at"])

    def _parse_events(self):
        for row in self.db.execute(
            "SELECT * FROM raw_events WHERE processed_at IS NULL ORDER BY event_id LIMIT 50"
        ).fetchall():
            payload = json.loads(row["payload_json"])
            try:
                with transaction(self.db):
                    if "_sweep" in payload:
                        self._end_sweep(row, payload)
                    else:
                        event = RawEvent(row["source_id"], payload, row["fetched_at"])
                        for listing in parse(event):
                            store_listing(self.db, listing, event.fetched_at, self.watchlist)
                    self.db.execute("UPDATE raw_events SET processed_at=? WHERE event_id=?", (now_s(), row["event_id"]))
            except Exception as exc:
                LOG.warning("Source parser failed (%s, event %s, %s)", row["source_id"], row["event_id"], type(exc).__name__)
                with transaction(self.db):
                    dead_letter(self.db, "parse", row["source_id"], row["event_id"],
                                getattr(exc, "error_class", type(exc).__name__), exc,
                                {"event": payload, "fetched_at": row["fetched_at"]})
                    self.db.execute("UPDATE raw_events SET processed_at=?,attempts=attempts+1 WHERE event_id=?",
                                    (now_s(), row["event_id"]))

    def _score_queue(self):
        jobs = self.db.execute(
            "SELECT * FROM pipeline_jobs WHERE kind='score' AND due_at<=? ORDER BY due_at LIMIT 100", (now_s(),)
        ).fetchall()
        for job in jobs:
            try:
                with transaction(self.db):
                    rescore(self.db, int(job["ref"]), self.watchlist)
                    self._delete_job(job)
            except Exception as exc:
                LOG.warning("Scoring failed (%s, %s)", job["ref"], type(exc).__name__)
                self._job_failed(job, None, exc, "score")

    def _due_refreshes(self, now):
        rows = self.db.execute(
            """SELECT l.listing_id,l.source_id,l.next_poll_at,s.qualified,
                      row_number() OVER (PARTITION BY l.source_id ORDER BY l.next_poll_at,l.auction_end_at) AS lane
               FROM listings_and_lots l LEFT JOIN listing_scores s USING(listing_id)
               WHERE l.status IN ('active','closing') AND l.next_poll_at<=?""",
            (now,),
        )
        for row in rows:
            if row["lane"] <= 10 and row["source_id"] in self.collectors:
                self.db.execute(
                    "INSERT OR IGNORE INTO pipeline_jobs(kind,ref,due_at) VALUES ('refresh',?,?)",
                    (str(row["listing_id"]), now),
                )

    async def _source_jobs(self, source_id):
        adapter = self.collectors[source_id]
        consecutive_refreshes = 0
        while True:
            now = now_s()
            if self._blocked(source_id, now):
                await asyncio.sleep(5)
                continue
            refresh = self.db.execute(
                """SELECT j.* FROM pipeline_jobs j JOIN listings_and_lots l ON CAST(l.listing_id AS TEXT)=j.ref
                   WHERE j.kind='refresh' AND j.due_at<=? AND l.source_id=? ORDER BY j.due_at LIMIT 1""",
                (now, source_id),
            ).fetchone()
            scheduled = self.db.execute(
                """SELECT * FROM pipeline_jobs WHERE kind IN ('sweep','canary') AND ref=? AND due_at<=?
                   ORDER BY due_at,kind LIMIT 1""",
                (source_id, now),
            ).fetchone()
            job = scheduled if scheduled and consecutive_refreshes >= 4 else refresh or scheduled
            if not job:
                await asyncio.sleep(1)
                continue
            kind = job["kind"]
            consecutive_refreshes = consecutive_refreshes + 1 if kind == "refresh" else 0
            run = None if kind == "refresh" else self._run_start(source_id, kind)
            request_count = adapter.request_count
            token_before = getattr(adapter, "tokens_spent", 0)
            try:
                if kind == "refresh":
                    listing = dict(self.db.execute(
                        "SELECT * FROM listings_and_lots WHERE listing_id=?", (job["ref"],)
                    ).fetchone())
                    events = await adapter.refresh({**listing, "event_id": listing["event_external_id"]})
                    with transaction(self.db):
                        for event in events:
                            store_raw(self.db, event)
                        self.db.execute("UPDATE listings_and_lots SET next_poll_at=? WHERE listing_id=?",
                                        (now_s() + 600, listing["listing_id"]))
                        self._delete_job(job)
                elif kind == "canary":
                    detail = await adapter.canary()
                    with transaction(self.db):
                        self._run_ok(run, source_id, kind, 1, adapter.request_count - request_count)
                        set_state(self.db, f"canary:{source_id}", detail)
                        self._delete_job(job)
                else:
                    events = await adapter.discover()
                    tokens = getattr(adapter, "tokens_spent", 0) - token_before
                    self._observe_sweep(job, source_id, events, run, adapter.request_count - request_count, tokens)
            except Exception as exc:
                LOG.warning("Source job failed (%s, %s, %s)", source_id, kind, getattr(exc, "error_class", type(exc).__name__))
                self._job_failed(job, source_id, exc, run=run)
                if kind == "refresh" and RETRY.get(getattr(exc, "error_class", ""), (1,))[0] <= job["attempts"] + 1:
                    self.db.execute("UPDATE listings_and_lots SET next_poll_at=? WHERE listing_id=?",
                                    (now_s() + 900, job["ref"]))

    def _keepa_product(self, product, category, *, gtin=None, sku=None):
        title = product.get("title") or product["asin"]
        item = {"title": title, "brand": product.get("brand") or product.get("manufacturer"),
                "mpn": product.get("model"), "gtin": gtin, "sku": sku}
        identity = extract_identity(item)
        return upsert_product(self.db, product["asin"], title, category, identity, product_baseline(product))

    async def _identity(self, job):
        row = self.db.execute("SELECT * FROM listings_and_lots WHERE listing_id=?", (job["ref"],)).fetchone()
        if not row or row["status"] not in {"active", "closing"}:
            return
        fallback = self.db.execute(
            "SELECT * FROM canonical_products WHERE product_id=?", (row["product_id"],)
        ).fetchone()
        if fallback and (fallback["asin"] or fallback["baseline_source"] != "bestbuy"):
            return
        listing = dict(row)
        config = self.watchlist.categories.get(listing["category"])
        identity = extract_identity(listing, config.include_brands if config else ())
        if identity["bulk"] or identity["is_accessory"]:
            return
        amazon = self.collectors.get("amazon")
        if not self.keepa and amazon:
            product = None
            if identity["asin"] or identity["gtin"]:
                product = await amazon.history(asin=identity["asin"], gtin=identity["gtin"])
            with transaction(self.db):
                if product and ASIN.fullmatch(str(product.get("asin", ""))):
                    canonical = extract_identity({
                        "title": product.get("title", ""), "brand": product.get("brand"),
                        "mpn": product.get("model_number"), "gtin": product.get("upc"),
                    })
                    if identity["asin"] == product["asin"] or (
                        identity["gtin"] and identity["gtin"] == canonical["gtin"]
                    ):
                        store_retail_baseline(self.db, product["asin"], product.get("title"), listing["category"],
                                              canonical, retail_baseline(product, now_s()))
                        resolve_listing_match(self.db, listing["listing_id"], self.watchlist, lookup=False)
                        enqueue(self.db, "score", listing["listing_id"])
                set_state(self.db, f"identity:{listing['listing_id']}", now_s())
            return
        product = None
        found_by_gtin = False
        if identity["asin"]:
            product = await self.keepa.product(asin=identity["asin"], kind="identity")
        if not product and identity["gtin"]:
            product = await self.keepa.product(code=identity["gtin"], kind="identity")
            found_by_gtin = bool(product)
        if not product and identity["brand"] and identity["model_tokens"]:
            candidates = await self.keepa.search_product(identity["brand"], identity["model_tokens"][0])
            if len(candidates) == 1:
                product = await self.keepa.product(asin=candidates[0]["asin"], kind="identity")
        with transaction(self.db):
            if product and product.get("title"):
                if fallback and found_by_gtin:
                    current = self.db.execute(
                        "SELECT product_id FROM canonical_products WHERE asin=?", (product["asin"],)
                    ).fetchone()
                    if current:
                        self.db.execute("UPDATE product_identifiers SET product_id=? WHERE product_id=?",
                                        (current[0], fallback["product_id"]))
                        self.db.execute("UPDATE listings_and_lots SET product_id=? WHERE product_id=?",
                                        (current[0], fallback["product_id"]))
                    else:
                        self.db.execute("UPDATE canonical_products SET asin=? WHERE product_id=?",
                                        (product["asin"], fallback["product_id"]))
                product_id = self._keepa_product(product, listing["category"],
                                                 gtin=identity["gtin"] if found_by_gtin else None,
                                                 sku=identity["sku"] if found_by_gtin else None)
                if product_id:
                    enqueue_product_scores(self.db, product_id)
                if not fallback:
                    resolve_listing_match(self.db, listing["listing_id"], self.watchlist, lookup=False)
                enqueue(self.db, "score", listing["listing_id"])
            set_state(self.db, f"identity:{listing['listing_id']}", now_s())

    async def _baseline(self, job):
        item = self.db.execute("SELECT * FROM canonical_products WHERE product_id=?", (job["ref"],)).fetchone()
        if not item or not item["asin"]:
            return
        cooldown = int(get_state(self.db, f"baseline_checked:{item['product_id']}", "0"))
        if cooldown >= now_s() - 21600:
            return
        amazon = self.collectors.get("amazon")
        if not self.keepa and amazon:
            product = await amazon.history(asin=item["asin"])
            with transaction(self.db):
                if product and product.get("asin") == item["asin"]:
                    store_retail_baseline(self.db, item["asin"], item["title"], item["category"], {},
                                          retail_baseline(product, now_s()))
                set_state(self.db, f"baseline_checked:{item['product_id']}", now_s())
            return
        product = await self.keepa.product(asin=item["asin"])
        with transaction(self.db):
            if product:
                self._keepa_product(product, item["category"])
            set_state(self.db, f"baseline_checked:{item['product_id']}", now_s())

    async def _verify(self, job):
        row = self.db.execute("SELECT * FROM listings_and_lots WHERE listing_id=?", (job["ref"],)).fetchone()
        if not row or row["status"] not in {"active", "closing"} or not row["asin"]:
            return
        listing = dict(row)
        checked = int(get_state(self.db, f"verify:{listing['listing_id']}", "0"))
        if checked >= now_s() - 900:
            return
        product = await self.keepa.product(asin=listing["asin"], kind="verify", live=True)
        if not product:
            set_state(self.db, f"verify:{listing['listing_id']}", now_s())
            return
        with transaction(self.db):
            self._keepa_product(product, listing["category"])
            precheck = current_deal_price(product, listing["external_id"])
            if precheck is None:
                # A missing condition series can be incomplete. No alert until an offer is confirmed.
                if listing["external_id"].partition(":")[2] in {"warehouse_like_new", "warehouse_very_good"}:
                    precheck = listing["current_price_cents"]
                else:
                    set_state(self.db, f"verify:{listing['listing_id']}", now_s())
                    return
            _, verdict = listing_verdict(self.db, {**listing, "current_price_cents": precheck}, self.watchlist, now_s())
            if not verdict["qualified"]:
                set_state(self.db, f"verify:{listing['listing_id']}", now_s())
                return
        events = await self.keepa.refresh(listing)
        with transaction(self.db):
            for event in events:
                store_raw(self.db, event)
            set_state(self.db, f"verify:{listing['listing_id']}", now_s())

    async def _seed(self, job):
        category = self.watchlist.categories.get(job["ref"])
        if not category:
            return
        nodes = [int(row[0]) for row in self.db.execute(
            "SELECT node_id FROM category_nodes WHERE category=?", (job["ref"],)
        )]
        if not nodes:
            return
        asins = await self.keepa.seed_products(nodes, category.include_brands, limit=100)
        with transaction(self.db):
            for asin in asins:
                enqueue(self.db, "seed_product", asin, payload={"category": job["ref"]})

    async def _seed_product(self, job):
        product = await self.keepa.product(asin=job["ref"])
        if product:
            with transaction(self.db):
                self._keepa_product(product, json.loads(job["payload_json"]).get("category", ""))

    async def _keepa_jobs(self, kinds):
        while True:
            provider = "keepa" if self.keepa else "amazon"
            available = kinds if self.keepa else tuple(kind for kind in kinds if kind in {"identity", "baseline"})
            if not available or provider not in self.collectors or self._blocked(provider, now_s()):
                await asyncio.sleep(5)
                continue
            job = next((candidate for kind in available if (candidate := self._job(kind))), None)
            if not job:
                await asyncio.sleep(2)
                continue
            fn = {"verify": self._verify, "identity": self._identity, "baseline": self._baseline,
                  "seed": self._seed, "seed_product": self._seed_product}[job["kind"]]
            try:
                await fn(job)
            except Exception as exc:
                LOG.warning("Keepa %s failed (%s)", job["kind"], getattr(exc, "error_class", type(exc).__name__))
                self._job_failed(job, provider, exc, "match" if job["kind"] == "identity" else "fetch")
            else:
                self._delete_job(job)

    def _maintenance(self):
        now = now_s()
        retain(self.db, now)
        name = datetime.fromtimestamp(now, LOCAL_ZONE).strftime("%Y-%m-%d")
        target = self.settings.backup_dir / f"dealhunter-{name}.db"
        if not target.exists():
            backup(self.db, target)
        set_state(self.db, "last_backup", now)

    def _seed_catalog(self):
        with transaction(self.db):
            for category in self.watchlist.categories:
                enqueue(self.db, "seed", category)

    def _refit_risk(self):
        with transaction(self.db):
            for row in self.db.execute(
                """SELECT l.source_id,l.condition_grade,count(*) n,
                          sum(p.outcome IN ('defective','returned')) failures
                   FROM purchases p JOIN listings_and_lots l USING(listing_id)
                   WHERE p.outcome <> 'unknown' GROUP BY l.source_id,l.condition_grade HAVING count(*)>=5"""
            ):
                # A small beta prior avoids treating a short flawless run as zero risk.
                from .scoring import NEUTRAL, RISK_PRIORS

                profiles = RISK_PRIORS.get(row["source_id"], {})
                prior = profiles.get(row["condition_grade"], profiles.get("default", NEUTRAL))
                estimate = (float(prior.p_defect) * 10 + row["failures"]) / (10 + row["n"])
                set_state(self.db, f"risk:{row['source_id']}:{row['condition_grade']}", dump({"p_defect": estimate}))
            self.db.execute(
                """INSERT INTO pipeline_jobs(kind,ref,due_at)
                   SELECT 'score',CAST(listing_id AS TEXT),unixepoch() FROM listings_and_lots
                   WHERE status IN ('active','closing') ON CONFLICT(kind,ref) DO NOTHING"""
            )

    async def _reload_sources(self, tasks):
        previous = self.settings.sources
        self.settings.sources = resolve_sources(self.watchlist)
        if previous == self.settings.sources or self.settings.demo:
            return
        refreshed = make_collectors(self.settings)
        for source_id in previous:
            old = self.collectors.get(source_id)
            adapter = refreshed.get(source_id)
            if old and adapter and previous[source_id] == self.settings.sources[source_id]:
                await adapter.aclose()
                continue
            if old:
                task = self.source_tasks.pop(source_id)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await old.aclose()
                self.collectors.pop(source_id)
            if adapter:
                self.collectors[source_id] = adapter
                self.source_tasks[source_id] = tasks.create_task(self._source_jobs(source_id))
        with transaction(self.db):
            self._mark_unconfigured()
        self._wire_keepa()

    async def _data_plane(self, tasks):
        last_config = 0
        blocked_config = None
        while True:
            now = now_s()
            if now - last_config >= 5:
                last_config = now
                try:
                    watchlist = read_watchlist(self.settings.rules_path)
                except ValueError as exc:
                    if str(exc) != blocked_config:
                        LOG.warning("Watchlist reload failed")
                        blocked_config = str(exc)
                else:
                    blocked_config = None
                    if watchlist != self.watchlist:
                        with transaction(self.db):
                            sync_config(self.db, watchlist)
                        self.watchlist = watchlist
                        await self._reload_sources(tasks)
            with transaction(self.db):
                set_state(self.db, "worker_heartbeat", now)
                self._schedule_sources(now)
                self._due_refreshes(now)
                self._flush_tokens()
            self._parse_events()
            self._score_queue()
            await asyncio.sleep(1)

    async def _dispatch(self, dispatcher):
        while True:
            await dispatcher.tick(self.db, now_s())
            await asyncio.sleep(2)

    async def _scheduled_maintenance(self):
        self._maintenance()

    async def _scheduled_seed(self):
        if self.keepa:
            self._seed_catalog()

    async def _scheduled_refit(self):
        self._refit_risk()

    async def run(self):
        self.scheduler.add_job(self._scheduled_maintenance, "cron", hour=3, minute=15)
        self.scheduler.add_job(self._scheduled_seed, "cron", day_of_week="sun", hour=4)
        self.scheduler.add_job(self._scheduled_refit, "cron", day=1, hour=4, minute=30)
        self.scheduler.start()
        try:
            async with httpx.AsyncClient(timeout=15) as http, asyncio.TaskGroup() as tasks:
                tasks.create_task(self._data_plane(tasks))
                tasks.create_task(self._dispatch(Dispatcher(self.settings, http)))
                for source_id in self.collectors:
                    self.source_tasks[source_id] = tasks.create_task(self._source_jobs(source_id))
                tasks.create_task(self._keepa_jobs(("verify",)))
                tasks.create_task(self._keepa_jobs(("identity",)))
                tasks.create_task(self._keepa_jobs(("baseline", "seed", "seed_product")))
        finally:
            self.scheduler.shutdown(wait=False)
            for adapter in self.collectors.values():
                await adapter.aclose()
            self.db.close()
