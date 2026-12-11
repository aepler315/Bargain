import asyncio
import json
import logging
from pathlib import Path
import sqlite3
from time import time

import typer

from .config import load_settings, read_watchlist, read_watchlist_text
from .db import backup, connect, get_state, initialize, transaction
from .service import listing_verdict, replay as replay_dead, rules_dry_run, rules_validate, sync_config


app = typer.Typer(help="Spokane clearance and liquidation tracker", no_args_is_help=True)
db_app = typer.Typer(no_args_is_help=True)
rules_app = typer.Typer(no_args_is_help=True)
category_app = typer.Typer(no_args_is_help=True)
app.add_typer(db_app, name="db")
app.add_typer(rules_app, name="rules")
app.add_typer(category_app, name="categories")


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
