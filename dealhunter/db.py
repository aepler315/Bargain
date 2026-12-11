from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path
import sqlite3
from time import time


class Connection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def connect(path: str | Path) -> Connection:
    db = sqlite3.connect(path, timeout=5, isolation_level=None, factory=Connection)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=5000")
    db.execute("PRAGMA synchronous=NORMAL")
    return db


@contextmanager
def transaction(db: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
    except BaseException:
        db.rollback()
        raise
    else:
        db.commit()


def initialize(path: str | Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    schema = files("dealhunter").joinpath("schema.sql").read_text(encoding="utf-8-sig")
    with connect(path) as db:
        db.executescript(schema)
        with transaction(db):
            columns = {row["name"] for row in db.execute("PRAGMA table_info(listings_and_lots)")}
            if "premium_observed" not in columns:
                db.execute(
                    """ALTER TABLE listings_and_lots ADD COLUMN premium_observed
                       INTEGER NOT NULL DEFAULT 0 CHECK (premium_observed IN (0,1))"""
                )


def set_state(db: sqlite3.Connection, key: str, value: object) -> None:
    db.execute(
        "INSERT INTO worker_state(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


def get_state(db: sqlite3.Connection, key: str, default=None):
    row = db.execute("SELECT value FROM worker_state WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def retain(db: sqlite3.Connection, now: int | None = None) -> tuple[int, int]:
    now = int(time()) if now is None else now
    with transaction(db):
        raw = db.execute(
            "DELETE FROM raw_events WHERE processed_at < ?", (now - 14 * 86400,)
        ).rowcount
        snapshots = db.execute(
            """WITH extremes AS MATERIALIZED (
                 SELECT p.listing_id, min(observed_at) AS first, max(observed_at) AS last
                 FROM price_snapshots p JOIN listings_and_lots l USING(listing_id)
                 WHERE l.status IN ('ended','sold','withdrawn') AND l.last_seen_at < ?
                 GROUP BY p.listing_id HAVING count(*)>2
               )
               DELETE FROM price_snapshots AS p
               WHERE EXISTS (SELECT 1 FROM extremes e WHERE e.listing_id=p.listing_id
                 AND p.observed_at NOT IN (e.first,e.last)) RETURNING listing_id""",
            (now - 180 * 86400,),
        )
        return raw, sum(1 for _ in snapshots)


def backup(db: sqlite3.Connection, destination: Path) -> None:
    destination = destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    db.execute("VACUUM INTO ?", (str(destination),))
    with connect(destination) as copy:
        if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("Backup failed its SQLite integrity check")
