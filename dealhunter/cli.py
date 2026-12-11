import asyncio
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
import sqlite3
from time import time

import typer

from .config import load_settings, read_watchlist, read_watchlist_text
from .db import backup, connect, get_state, initialize, transaction
from .service import listing_verdict, replay as replay_dead, rules_dry_run, rules_validate, store_raw, sync_config


app = typer.Typer(help="Spokane clearance and liquidation tracker", no_args_is_help=True)
db_app = typer.Typer(no_args_is_help=True)
rules_app = typer.Typer(no_args_is_help=True)
category_app = typer.Typer(no_args_is_help=True)
walmart_app = typer.Typer(no_args_is_help=True, help="Check configured Walmart product pages and view store observations.")
app.add_typer(db_app, name="db")
app.add_typer(rules_app, name="rules")
app.add_typer(category_app, name="categories")
app.add_typer(walmart_app, name="walmart")


def _out(value):
    typer.echo(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def _fail(message):
    typer.echo(str(message), err=True)
    raise typer.Exit(1)


def _settings():
    try:
        return load_settings()
    except (OSError, ValueError) as exc:
        _fail(exc)


def _walmart_config(settings):
    source = settings.sources.get("walmart")
    if not source or not source.enabled or source.product_pages is None:
        _fail("Enable sources.walmart and configure product_pages in the active watchlist")
    return source


@walmart_app.command("scrape")
def walmart_scrape(url: str = typer.Argument(help="A Walmart product URL from the configured list.")):
    """Check one configured public Walmart URL, reusing a fresh cached result."""
    from .sources.common import SourceError
    from .sources.walmart_pages import MIN_REQUEST_SECONDS, WalmartPageCollector, observation_event

    settings = _settings()
    config = _walmart_config(settings)
    initialize(settings.db_path)

    async def check():
        source = WalmartPageCollector(config, settings, min_interval_s=max(MIN_REQUEST_SECONDS, config.min_interval_s),
                                      user_agent=settings.user_agent)
        try:
            return await source.probe(url)
        finally:
            await source.aclose()

    try:
        result = asyncio.run(check())
    except (SourceError, ValueError) as exc:
        _fail(exc)
    if not result["cached"]:
        with connect(settings.db_path) as db, transaction(db):
            sync_config(db, read_watchlist(settings.rules_path))
            event = observation_event(result["observations"], config.product_pages.main_store_id, db)
            if event:
                store_raw(db, event)
    _out(result)


@walmart_app.command("import-page")
def walmart_import(
    html_file: Path = typer.Argument(exists=True, dir_okay=False, readable=True),
    url: str = typer.Option(..., "--url", help="The configured product URL that was saved."),
    store: str = typer.Option(..., "--store", help="The configured pickup store number selected on the page."),
    observed_at: datetime | None = typer.Option(None, "--observed-at", help="UTC capture time. Defaults to file modified time."),
):
    """Extract price and stock from a saved Walmart product page, without contacting Walmart."""
    from .sources.common import SourceError
    from .sources.walmart_pages import (
        IMPORT_SOURCE, MAX_PAGE_BYTES, allowed_stores, observation_event, product_url, record_page,
    )

    settings = _settings()
    config = _walmart_config(settings).product_pages
    try:
        url, item_id = product_url(url)
        if url not in config.products:
            _fail("Walmart URL is outside the configured product list")
        if store not in allowed_stores(config):
            _fail("Store is outside the configured Walmart store list")
        details = html_file.stat()
        if details.st_size > MAX_PAGE_BYTES:
            _fail("Walmart HTML exceeds the page size limit")
        stamp = int(
            (observed_at if observed_at.tzinfo else observed_at.replace(tzinfo=UTC)).timestamp()
            if observed_at is not None else details.st_mtime
        )
        if stamp <= 0 or stamp > int(time()) + 60:
            _fail("Use a valid capture time in UTC")
        html = html_file.read_text(encoding="utf-8-sig")
        initialize(settings.db_path)
        with connect(settings.db_path) as db:
            observations = record_page(
                db, url, IMPORT_SOURCE, html, {store}, stamp, expected_seller_id=config.seller_ids.get(item_id)
            )
            with transaction(db):
                sync_config(db, read_watchlist(settings.rules_path))
                event = observation_event(observations, config.main_store_id, db)
                if event:
                    store_raw(db, event)
    except (OSError, SourceError, ValueError) as exc:
        _fail(exc)
    _out({"url": url, "selected_store": store, "fetched_at": stamp,
          "outcome": "observed" if observations else "store_not_confirmed", "observations": observations})


@walmart_app.command("history")
def walmart_history(url: str | None = None, limit: int = typer.Option(25, min=1, max=500)):
    """Show the timestamps, sources, and results of Walmart page checks."""
    from .sources.walmart_pages import product_url

    settings = _settings()
    initialize(settings.db_path)
    try:
        canonical = product_url(url)[0] if url else None
    except ValueError as exc:
        _fail(exc)
    with connect(settings.db_path) as db:
        records = db.execute(
            """SELECT * FROM walmart_page_fetches WHERE (? IS NULL OR source_url=?)
               ORDER BY fetched_at DESC,fetch_id DESC LIMIT ?""", (canonical, canonical, limit)
        )
        results = []
        for row in records:
            result = dict(row)
            result["timestamp_utc"] = datetime.fromtimestamp(row["fetched_at"], UTC).isoformat()
            result["observations"] = json.loads(result.pop("observations_json"))
            results.append(result)
    _out(results)


@db_app.command("init")
def db_init():
    settings = _settings()
    initialize(settings.db_path)
    with connect(settings.db_path) as db, transaction(db):
        sync_config(db, read_watchlist(settings.rules_path))
    typer.echo(f"Database ready at {settings.db_path}")


@db_app.command("backup")
def db_backup(destination: Path):
    settings = _settings()
    if not settings.db_path.is_file():
        _fail(f"Database missing: {settings.db_path}")
    try:
        with connect(settings.db_path) as db:
            backup(db, destination)
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        _fail(exc)
    typer.echo(f"Verified backup at {destination}")


@db_app.command("restore")
def db_restore(snapshot: Path, destination: Path):
    if not snapshot.is_file() or destination.exists():
        _fail("Specify an existing snapshot and a new destination file")
    try:
        with connect(snapshot) as db:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                _fail("Snapshot failed SQLite integrity check")
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='watchlist_rules'").fetchone():
                _fail("Snapshot is missing the Deal Hunter schema")
            backup(db, destination)
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        _fail(exc)
    typer.echo(f"Verified restored database at {destination}")


@rules_app.command("validate")
def validate(file: Path | None = None):
    try:
        # Allow validating a replacement even when the active watchlist is invalid.
        if file is not None:
            config = rules_validate(file.read_text(encoding="utf-8-sig"))
        else:
            config = read_watchlist(_settings().rules_path)
    except (OSError, ValueError) as exc:
        _fail(exc)
    typer.echo(f"Valid watchlist: {len(config.categories)} categories")


@rules_app.command("dry-run")
def dry_run(file: Path | None = None):
    settings = _settings()
    initialize(settings.db_path)
    try:
        text = file.read_text(encoding="utf-8-sig") if file else read_watchlist_text(settings.rules_path)
        with connect(settings.db_path) as db:
            rows = rules_dry_run(db, text, settings)
    except (OSError, ValueError) as exc:
        _fail(exc)
    _out([{key: row[key] for key in ("listing_id", "title_raw", "rule_key", "discount_bps", "landed_cents")} for row in rows])


@app.command("score")
def explain_score(listing_id: int, explain: bool = typer.Option(False, "--explain")):
    settings = _settings()
    initialize(settings.db_path)
    with connect(settings.db_path) as db:
        row = db.execute("SELECT * FROM listings_and_lots WHERE listing_id=?", (listing_id,)).fetchone()
        if not row:
            _fail("Listing was not found")
        rule, verdict = listing_verdict(db, dict(row), read_watchlist(settings.rules_path), int(time()))
    if explain:
        _out({"rule": rule, "verdict": verdict})
    else:
        _out({key: verdict[key] for key in ("qualified", "reason", "discount_bps", "landed_cents", "max_bid_cents")})


@app.command("match")
def explain_match(listing_id: int):
    from .matching import match

    settings = _settings()
    initialize(settings.db_path)
    with connect(settings.db_path) as db:
        row = db.execute("SELECT * FROM listings_and_lots WHERE listing_id=?", (listing_id,)).fetchone()
        if not row:
            _fail("Listing was not found")
        filters = read_watchlist(settings.rules_path).categories.get(row["category"])
        _out({
            "stored": {key: row[key] for key in ("product_id", "match_method", "match_confidence")},
            "analysis": match(db, dict(row), filters.include_brands if filters else ()),
        })


@app.command("tokens")
def tokens():
    settings = _settings()
    initialize(settings.db_path)
    with connect(settings.db_path) as db:
        refresh = db.execute("SELECT * FROM token_ledger ORDER BY ledger_id DESC LIMIT 1").fetchone()
        spend = db.execute(
            """SELECT priority,sum(tokens_spent) FROM token_ledger
               WHERE observed_at>=unixepoch()-86400 GROUP BY priority ORDER BY priority"""
        )
        _out({"latest": dict(refresh) if refresh else None, "spent_24h": dict(spend)})


@app.command("replay")
def replay(dead_id: int):
    settings = _settings()
    initialize(settings.db_path)
    with connect(settings.db_path) as db:
        try:
            replay_dead(db, dead_id)
        except ValueError as exc:
            _fail(exc)
    typer.echo(f"Dead letter {dead_id} queued for replay")


@category_app.command("resolve")
def resolve_categories(only: str | None = typer.Option(None, "--category")):
    """Search Keepa category nodes and cache the returned IDs."""
    from .sources import SourceError, make_collectors

    settings = _settings()
    config = read_watchlist(settings.rules_path)
    if only and only not in config.categories:
        _fail(f"Unknown watchlist category {only}")
    collector = make_collectors(settings).get("keepa")
    if not collector:
        _fail("Enable Keepa and configure KEEPA_KEY")
    initialize(settings.db_path)

    async def resolve():
        try:
            with connect(settings.db_path) as db:
                for key, category in config.categories.items():
                    if only and key != only:
                        continue
                    for term in category.keepa_categories:
                        matches = await collector.resolve_category(term)
                        for item in matches:
                            node = item.get("catId")
                            if node is None:
                                continue
                            name = item.get("name")
                            db.execute("INSERT OR REPLACE INTO category_nodes(category,term,node_id,node_name) VALUES (?,?,?,?)",
                                       (key, term, str(node), name))
                            typer.echo(f"{key}\t{term}\t{node}\t{name or ''}")
        finally:
            await collector.aclose()

    try:
        asyncio.run(resolve())
    except SourceError as exc:
        _fail(exc)


@app.command("canary")
def canary(source: str):
    from .sources import SourceError, make_collectors

    settings = _settings()
    initialize(settings.db_path)
    adapters = make_collectors(settings)
    adapter = adapters.get(source)

    async def check():
        try:
            return await adapter.canary() if adapter else None
        finally:
            for collector in adapters.values():
                await collector.aclose()

    try:
        detail = asyncio.run(check())
    except SourceError as exc:
        _fail(f"{exc.error_class}: {exc}")
    if detail is None:
        _fail(f"Source {source} is disabled or missing configuration")
    typer.echo(detail)


@app.command("discover")
def discover(source: str):
    """Inspect the approved BuyWander catalog without printing feed rows or credentials."""
    from .sources import SourceError, make_collectors, parse

    if source != "buywander":
        _fail("Catalog discovery supports the approved BuyWander feed")
    adapters = make_collectors(_settings())

    async def inspect():
        try:
            adapter = adapters.get(source)
            if not adapter:
                _fail("Enable BuyWander and set BUYWANDER_FEED_URL to the approved Spokane feed")
            events = await adapter.discover()
            rows = [row for event in events for row in event.payload["listings"] if isinstance(row, dict)]
            listings = [listing for event in events for listing in parse(event)]
            return {
                "pages": len(events), "complete": adapter.last_discovery_complete,
                "feed_fields": sorted({key for row in rows for key in row if key not in {"token", "auth", "secret"}}),
                "spokane_listings": len(listings),
                "with_premium": sum(listing.premium_bps is not None for listing in listings),
                "with_end_time": sum(listing.end_at is not None for listing in listings),
            }
        finally:
            for adapter in adapters.values():
                await adapter.aclose()

    try:
        _out(asyncio.run(inspect()))
    except SourceError as exc:
        _fail(f"{exc.error_class}: {exc}")


@app.command("worker")
def run_worker():
    from .demo import seed_demo
    from .worker import Worker

    settings = _settings()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if settings.demo:
        seed_demo(settings)
    try:
        asyncio.run(Worker(settings).run())
    except KeyboardInterrupt:
        pass


@app.command("healthcheck")
def healthcheck():
    settings = _settings()
    if not settings.db_path.is_file():
        _fail("Database missing")
    with connect(settings.db_path) as db:
        heartbeat = int(get_state(db, "worker_heartbeat", "0"))
    if int(time()) - heartbeat > 120:
        _fail("Worker heartbeat is stale")
    typer.echo("Worker is running")


@app.command("demo")
def demo():
    from .demo import seed_demo

    settings = _settings()
    if not settings.demo:
        settings = settings.model_copy(update={"demo": True, "db_path": Path("data/demo.db")})
    try:
        created = seed_demo(settings)
    except ValueError as exc:
        _fail(exc)
    typer.echo(f"Sample database {'created' if created else 'ready'} at {settings.db_path}")
