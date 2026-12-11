from hashlib import sha256
import json
from time import time

import httpx

from .db import get_state, set_state, transaction
from .service import ACTIVE, dead_letter, dump, enqueue


def money(cents):
    return "—" if cents is None else f"${cents / 100:,.2f}"


def next_observation(listing, verdict, rule, now):
    if listing["status"] not in ACTIVE:
        return None
    if listing["source_id"] in {"amazon", "walmart"} and verdict["qualified"]:
        return now + (3600 if listing["source_id"] == "amazon" else 14400)
    end_at = listing["auction_end_at"]
    if listing["sale_format"] == "falling_price":
        step, interval, ceiling = listing["fall_step_cents"], listing["fall_interval_s"], verdict.get("max_bid_cents")
        if step and interval and ceiling is not None and listing["current_price_cents"] > ceiling:
            distance = listing["current_price_cents"] - ceiling
            crossing = listing["last_seen_at"] + ((distance + step - 1) // step) * interval
            # Forecasts only schedule observations. They never trigger a price alert.
            upcoming = crossing - 60 if now + 5 < crossing - 60 else crossing
            return min(now + 600, max(now + 5, upcoming))
        if ceiling is not None and not step and now - listing["first_seen_at"] < 1800:
            return now + 60
        return now + 600
    if not end_at or listing["sale_format"] != "auction":
        return None
    remaining = end_at - now
    if remaining <= 0:
        ceiling = verdict.get("max_bid_cents")
        return now + (15 if ceiling is not None and listing["current_price_cents"] <= ceiling else 300)
    if not verdict["qualified"]:
        return now + max(3600, min(remaining // 2, 21600)) if remaining > 3600 else end_at + 5
    lanes = ((300, 20), (900, 60), (3600, 300), (21600, 900), (86400, 3600))
    candidates = [now + min(interval, max(5, remaining - 5)) for limit, interval in lanes if remaining <= limit]
    candidates.extend(end_at - offset * 60 for offset in rule["closing_soon"]["offsets_min"] if remaining > offset * 60)
    return min(candidates, default=None)


def _save_alert(db, key, kind, listing, verdict, rule_id, payload, now, final=False, status="queued"):
    cursor = db.execute(
        """INSERT INTO sent_alerts(dedup_key,alert_type,listing_id,product_id,rule_id,price_cents,landed_cents,
             adjusted_cents,baseline_cents,discount_bps,max_bid_cents,channel,delivery_status,sent_at,
             payload_json,next_attempt_at,final_offset)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,'ntfy',?,?,?,?,?)
           ON CONFLICT(dedup_key) DO UPDATE SET product_id=excluded.product_id,rule_id=excluded.rule_id,
             price_cents=excluded.price_cents,landed_cents=excluded.landed_cents,adjusted_cents=excluded.adjusted_cents,
             baseline_cents=excluded.baseline_cents,discount_bps=excluded.discount_bps,max_bid_cents=excluded.max_bid_cents,
             channel=excluded.channel,delivery_status=excluded.delivery_status,sent_at=excluded.sent_at,
             payload_json=excluded.payload_json,next_attempt_at=excluded.next_attempt_at,final_offset=excluded.final_offset,
             attempts=0,digest_at=NULL,error_detail=NULL WHERE sent_alerts.delivery_status='suppressed'""",
        (key, kind, listing["listing_id"], listing["product_id"], rule_id, listing["current_price_cents"],
         verdict["landed_cents"], verdict["adjusted_cents"], verdict["baseline_cents"], verdict["discount_bps"],
         verdict["max_bid_cents"], status, now, dump(payload), now, int(final)),
    )
    return bool(cursor.rowcount)


def _payload(db, listing, verdict, title):
    siblings = []
    if listing["product_id"]:
        siblings = list(db.execute(
            """SELECT l.title_raw,l.url,l.source_id,s.adjusted_cents FROM listings_and_lots l
               JOIN listing_scores s USING(listing_id) WHERE l.product_id=? AND l.listing_id<>?
               AND l.status IN ('active','closing') AND l.missed_sweeps<2 AND s.adjusted_cents<?
               ORDER BY s.adjusted_cents LIMIT 3""",
            (listing["product_id"], listing["listing_id"], verdict["adjusted_cents"]),
        ))
    parts = [
        listing["title_raw"], f"Landed {money(verdict['landed_cents'])} · Adjusted {money(verdict['adjusted_cents'])}",
        f"{verdict['discount_bps']/100:.1f}% off · Saves {money(verdict['savings_cents'])}",
    ]
    if verdict.get("max_bid_cents") is not None and listing["sale_format"] == "auction":
        ceiling = verdict["max_bid_cents"]
        parts.append(f"Max bid {money(ceiling)} · Headroom {money(ceiling - listing['current_price_cents'])}")
    if listing["verified_at"]:
        parts.append(f"Offer checked {max(0, int(time()) - listing['verified_at']) // 60} min ago")
    if listing["relist_of"]:
        previous = db.execute(
            "SELECT current_price_cents FROM listings_and_lots WHERE listing_id=?", (listing["relist_of"],)
        ).fetchone()
        if previous:
            parts.append(f"Relisted · Earlier observed price {money(previous[0])}")
    parts.extend(verdict.get("tags", []))
    store = json.loads(listing["attrs_json"]).get("store_name")
    if store:
        parts.append(f"Walmart price checked at {store}")
    parts.extend(f"Cheaper on {s['source_id']}: {money(s['adjusted_cents'])} adjusted · {s['url']}" for s in siblings)
    return {
        "title": title, "message": "\n".join(parts), "url": listing["url"], "score": verdict["score"],
        "listing_id": listing["listing_id"], "condition": listing["condition_grade"],
    }


def evaluate_alerts(db, listing, rule, verdict, rule_id, now):
    if verdict.get("baseline_cents") is None or listing["status"] not in ACTIVE:
        return
    source_external = f"{listing['source_id']}:{listing['external_id']}"
    previous = db.execute(
        """SELECT * FROM sent_alerts WHERE listing_id=? AND alert_type IN ('new_deal','price_drop')
           AND delivery_status IN ('sent','queued') ORDER BY alert_id DESC LIMIT 1""",
        (listing["listing_id"],),
    ).fetchone()
    relist = None
    if listing["relist_of"]:
        relist = db.execute(
            """SELECT landed_cents FROM sent_alerts WHERE listing_id=? AND delivery_status IN ('sent','queued')
               AND landed_cents IS NOT NULL ORDER BY alert_id DESC LIMIT 1""",
            (listing["relist_of"],),
        ).fetchone()
    sibling = None
    if listing["product_id"]:
        sibling = db.execute(
            """SELECT min(adjusted_cents) FROM sent_alerts WHERE product_id=? AND listing_id<>?
               AND sent_at>=? AND delivery_status IN ('sent','queued')""",
            (listing["product_id"], listing["listing_id"], now - 6 * 3600),
        ).fetchone()[0]
    sibling_ok = sibling is None or verdict["adjusted_cents"] * 100 <= sibling * 95
    if sibling_ok:
        if not previous and (not relist or verdict["landed_cents"] * 100 <= relist[0] * 90):
            title = "New deal"
            _save_alert(db, f"new:{source_external}", "new_deal", listing, verdict, rule_id,
                        _payload(db, listing, verdict, title), now)
        elif previous and verdict["landed_cents"] <= previous["landed_cents"] - max(
            500, (previous["landed_cents"] + 19) // 20
        ):
            bucket = verdict["landed_cents"] // 100
            _save_alert(db, f"drop:{source_external}:{bucket}", "price_drop", listing, verdict, rule_id,
                        _payload(db, listing, verdict, "Price drop"), now)

    if listing["sale_format"] != "auction":
        return
    end_at = listing["auction_end_at"]
    if not end_at or end_at <= now or now - listing["last_seen_at"] > 90:
        return
    options = rule["closing_soon"]
    offsets = options["offsets_min"]
    eligible = [offset for offset in offsets if end_at - listing["last_seen_at"] <= offset * 60]
    if not eligible:
        return
    offset = min(eligible)
    final = offset == min(offsets)
    increment = verdict.get("bid_increment_cents") or 100
    if options["require_below_max_bid"] and (
        verdict["max_bid_cents"] is None or listing["current_price_cents"] + increment > verdict["max_bid_cents"]
    ):
        return
    key_prefix = f"close:{source_external}:T-{offset}:"
    same_offset = db.execute(
        """SELECT 1 FROM sent_alerts WHERE listing_id=? AND alert_type='closing_soon' AND
           delivery_status IN ('sent','queued') AND substr(dedup_key,1,?)=?""",
        (listing["listing_id"], len(key_prefix), key_prefix),
    ).fetchone()
    if same_offset and (not final or not options["refire_final_on_extension"]):
        return
    if listing["end_extended_count"] and not final:
        return
    payload = _payload(db, listing, verdict, f"Closing in {max(1, (end_at - now + 59) // 60)} min")
    payload["end_at"] = end_at
    _save_alert(db, f"{key_prefix}{end_at}", "closing_soon", listing, verdict, rule_id, payload, now, final)


def health_alert(db, source, reason, now):
    from datetime import UTC, datetime

    key = f"health:{source}:{datetime.fromtimestamp(now, UTC):%Y%m%d}"
    db.execute(
        """INSERT INTO sent_alerts(dedup_key,alert_type,channel,payload_json,sent_at,next_attempt_at)
           VALUES (?,'parser_health','ntfy',?,?,?) ON CONFLICT(dedup_key) DO NOTHING""",
        (key, dump({"title": f"Source needs attention · {source}", "message": reason}), now, now),
    )


class Dispatcher:
    def __init__(self, settings, http: httpx.AsyncClient):
        self.db_path = settings.db_path
        self.http = http
        ntfy = settings.shadow_ntfy_url if settings.shadow else settings.ntfy_url
        self.channels = []
        if ntfy and not settings.demo:
            self.channels.append(("ntfy", ntfy))
        if settings.discord_webhook and not settings.shadow and not settings.demo:
            self.channels.append(("discord", settings.discord_webhook))
        self.token = settings.ntfy_token

    async def _send(self, channel, url, payload, final=False):
        if channel == "ntfy":
            headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
            # ntfy accepts JSON publications at the server root, with the topic in the body.
            base, topic = url.rstrip("/").rsplit("/", 1)
            data = {
                "topic": topic, "title": payload["title"], "message": payload["message"],
                "priority": 5 if final else 3,
            }
            if payload.get("url"):
                data["click"] = payload["url"]
                data["actions"] = [{"action": "view", "label": "Open listing", "url": payload["url"]}]
            if payload.get("sequence_id"):
                data["sequence_id"] = payload["sequence_id"]
            response = await self.http.post(base, json=data, headers=headers)
        else:
            message = f"**{payload['title']}**\n{payload['message']}"
            if payload.get("url"):
                message += f"\n{payload['url']}"
            response = await self.http.post(url, json={"content": message[:2000], "allowed_mentions": {"parse": []}})
        response.raise_for_status()

    @staticmethod
    def _take_token(db, channel, now):
        state = json.loads(get_state(db, f"alert_bucket:{channel}", "[4,0]"))
        tokens = min(4, state[0] + max(0, now - state[1]) / 300)
        if tokens < 1:
            return False
        set_state(db, f"alert_bucket:{channel}", dump([tokens - 1, now]))
        return True

    async def tick(self, db, now):
        if not self.channels:
            return
        ready = db.execute(
            """SELECT * FROM sent_alerts WHERE delivery_status='queued' AND next_attempt_at<=?
               AND digest_at IS NULL ORDER BY final_offset DESC,alert_id LIMIT 25""",
            (now,),
        ).fetchall()
        for row in ready:
            payload = json.loads(row["payload_json"])
            sendable = self._sendable(db, row, payload, now)
            if sendable is None:
                continue
            if not sendable:
                with transaction(db):
                    db.execute("UPDATE sent_alerts SET delivery_status='suppressed' WHERE alert_id=?", (row["alert_id"],))
                continue
            await self._deliver(db, [row], payload, now, final=bool(row["final_offset"]))
        digest_rows = db.execute(
            """SELECT * FROM sent_alerts WHERE delivery_status='queued' AND digest_at<=? AND next_attempt_at<=?
               ORDER BY json_extract(payload_json,'$.score') DESC LIMIT 10""",
            (now, now),
        ).fetchall()
        digest = []
        for row in digest_rows:
            payload = json.loads(row["payload_json"])
            sendable = self._sendable(db, row, payload, now)
            if sendable is None:
                continue
            if sendable:
                digest.append((row, payload))
            else:
                with transaction(db):
                    db.execute("UPDATE sent_alerts SET delivery_status='suppressed' WHERE alert_id=?", (row["alert_id"],))
        if digest:
            next_digest = int(get_state(db, "next_alert_digest", "0"))
            if now >= next_digest:
                lines = []
                for row, payload in digest:
                    parts = payload["message"].splitlines()
                    summary = f"{parts[0]} · {money(row['landed_cents'])}" if row["landed_cents"] is not None else payload["title"]
                    lines.append(f"{summary}\n{payload['url']}" if payload.get("url") else summary)
                with transaction(db):
                    set_state(db, "next_alert_digest", now + 1800)
                await self._deliver(db, [row for row, _ in digest], {"title": "Deal digest", "message": "\n\n".join(lines)},
                                    now, digest=True)

    @staticmethod
    def _sendable(db, row, payload, now):
        if not row["listing_id"]:
            return True
        listing = db.execute(
            """SELECT l.status,l.auction_end_at,l.source_id,l.verified_at,l.current_price_cents,l.missed_sweeps,s.qualified
               FROM listings_and_lots l LEFT JOIN listing_scores s USING(listing_id) WHERE l.listing_id=?""",
            (row["listing_id"],),
        ).fetchone()
        if not listing or not listing["qualified"] or listing["status"] not in ACTIVE or listing["missed_sweeps"] >= 2:
            return False
        if listing["current_price_cents"] > row["price_cents"]:
            return False
        if listing["auction_end_at"] and listing["auction_end_at"] <= now:
            return False
        if listing["source_id"] == "keepa" and (listing["verified_at"] or 0) < now - 900:
            if row["sent_at"] < now - 7200:
                return False
            with transaction(db):
                enqueue(db, "verify", row["listing_id"], now)
                db.execute("UPDATE sent_alerts SET next_attempt_at=? WHERE alert_id=?", (now + 30, row["alert_id"]))
            return None
        if listing["source_id"] in {"amazon", "walmart"} and (listing["verified_at"] or 0) < now - 5400:
            if row["sent_at"] < now - 21600:
                return False
            with transaction(db):
                enqueue(db, "refresh", row["listing_id"], now)
                db.execute("UPDATE sent_alerts SET next_attempt_at=? WHERE alert_id=?", (now + 60, row["alert_id"]))
            return None
        return not payload.get("end_at") or payload["end_at"] == listing["auction_end_at"]

    async def _deliver(self, db, rows, payload, now, *, final=False, digest=False):
        start = min(rows[0]["attempts"] // 3, len(self.channels) - 1)
        channel, url = self.channels[start]
        if not final and not digest:
            with transaction(db):
                if not self._take_token(db, channel, now):
                    db.execute("UPDATE sent_alerts SET digest_at=? WHERE alert_id=?",
                               ((now // 1800 + 1) * 1800, rows[0]["alert_id"]))
                    return
        try:
            sequence = f"closing-{rows[0]['listing_id']}" if final else ":".join(row["dedup_key"] for row in rows)
            payload = {**payload, "sequence_id": sha256(sequence.encode()).hexdigest()[:24]}
            await self._send(channel, url, payload, final)
        except (httpx.HTTPError, ValueError) as error:
            with transaction(db):
                for row in rows:
                    attempts = row["attempts"] + 1
                    failed = attempts >= 3 * len(self.channels)
                    db.execute(
                        """UPDATE sent_alerts SET attempts=?,delivery_status=?,next_attempt_at=?,channel=?,error_detail=?
                           WHERE alert_id=?""",
                        (attempts, "failed" if failed else "queued", now + 5 * 2 ** (attempts % 3),
                         channel, type(error).__name__, row["alert_id"]),
                    )
                    if failed:
                        dead_letter(db, "alert", None, row["alert_id"], type(error).__name__,
                                    f"{channel} delivery failed", attempts=attempts)
        else:
            with transaction(db):
                db.executemany(
                    "UPDATE sent_alerts SET delivery_status='sent',channel=?,sent_at=?,error_detail=NULL WHERE alert_id=?",
                    [(channel, now, row["alert_id"]) for row in rows],
                )
