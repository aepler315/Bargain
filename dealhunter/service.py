from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from time import time
from urllib.parse import urlsplit

from .config import SOURCE_META, Settings, Thresholds, Watchlist, parse_watchlist, resolve_sources
from .db import get_state, set_state, transaction
from .matching import extract_identity, match, normalize_brand
from .models import Listing, RawEvent
from .scoring import applies_to_rule, score


ACTIVE = ("active", "closing")
BASELINE_FIELDS = (
    "baseline_90d_cents", "baseline_180d_cents", "avg_30d_cents", "current_new_cents",
    "baseline_source", "baseline_confidence", "baseline_updated_at",
)


def dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, default=str)


def enqueue(db, kind, ref, due_at=None, payload=None):
    db.execute(
        """INSERT INTO pipeline_jobs(kind,ref,due_at,payload_json) VALUES (?,?,?,?)
           ON CONFLICT(kind,ref) DO UPDATE SET due_at=min(due_at,excluded.due_at)""",
        (kind, str(ref), int(time()) if due_at is None else due_at, dump(payload or {})),
    )


def store_raw(db, event: RawEvent):
    db.execute(
        "INSERT INTO raw_events(source_id,payload_json,fetched_at) VALUES (?,?,?)",
        (event.source_id, dump(event.payload), event.fetched_at),
    )


def dead_letter(db, stage, source, ref, error_class, detail, payload=None, attempts=1):
    db.execute(
        """INSERT INTO dead_letters(stage,source_id,ref,error_class,error_detail,payload_json,attempts)
           VALUES (?,?,?,?,?,?,?)""",
        (stage, source, str(ref), error_class, str(detail)[:1000], dump(payload) if payload is not None else None, attempts),
    )


def rules_validate(text: str) -> Watchlist:
    return parse_watchlist(text)


def compiled_rules(watchlist: Watchlist, source_id: str | None = None):
    source = watchlist.sources.get(source_id)
    threshold_keys = set(Thresholds.model_fields)
    defaults = watchlist.defaults.model_dump(exclude={"global_exclude_keywords"})
    for category_key, category in watchlist.categories.items():
        source_override = source.model_dump(include=threshold_keys, exclude_unset=True) if source else {}
        category_override = category.model_dump(exclude={"rules", "keepa_categories"}, exclude_unset=True)
        parent = {
            **defaults,
            **source_override,
            **category_override,
            "closing_soon": {
                **defaults["closing_soon"],
                **source_override.get("closing_soon", {}),
                **category_override.get("closing_soon", {}),
            },
        }
        parent.setdefault("enabled", True)
        parent["rule_key"] = parent["category"] = category_key
        if source and "min_discount" in source.model_fields_set:
            parent["min_discount"] = max(parent["min_discount"], source.min_discount)
        children = []
        for child in category.rules:
            override = child.model_dump(exclude={"key"}, exclude_unset=True)
            if "attr_constraints" in override:
                override["attr_constraints"] = {
                    **parent.get("attr_constraints", {}), **override["attr_constraints"],
                }
            if "closing_soon" in override:
                override["closing_soon"] = {**parent["closing_soon"], **override["closing_soon"]}
            merged = {**parent, **override, "rule_key": child.key}
            if source and "min_discount" in source.model_fields_set:
                merged["min_discount"] = max(merged["min_discount"], source.min_discount)
            children.append(merged)
        yield parent, children


def sync_config(db, watchlist: Watchlist):
    config_hash = sha256(dump(watchlist.model_dump(exclude_unset=True)).encode()).hexdigest()
    if get_state(db, "watchlist_hash") == config_hash:
        return False
    for source_id, source in resolve_sources(watchlist).items():
        label, access, _, _, _ = SOURCE_META[source_id]
        db.execute(
            """INSERT INTO sources(source_id,display_name,access_type,buyers_premium_bps,tax_rate_bps,
                                     fixed_fee_cents,enabled,tos_ack)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(source_id) DO UPDATE SET buyers_premium_bps=excluded.buyers_premium_bps,
                 tax_rate_bps=excluded.tax_rate_bps, fixed_fee_cents=excluded.fixed_fee_cents,
                 enabled=excluded.enabled,tos_ack=excluded.tos_ack""",
            (source_id, label, access, round(source.buyers_premium * 10000), round(source.tax_rate * 10000),
             round(source.fixed_fee_usd * 100), int(source.enabled), int(source.tos_ack)),
        )
        db.execute("UPDATE listings_and_lots SET buyers_premium_bps=? WHERE source_id=? AND premium_observed=0",
                   (round(source.buyers_premium * 10000), source_id))
    db.execute("UPDATE watchlist_rules SET enabled=0")
    for parent, children in compiled_rules(watchlist):
        parent_id = None
        for rule in (parent, *children):
            rule_json = dump(rule)
            row = db.execute(
                """INSERT INTO watchlist_rules(rule_key,category,parent_rule_id,enabled,data_json,config_hash,
                     include_keywords,exclude_keywords,include_brands,exclude_brands,exclude_models,attr_constraints,
                     allowed_conditions,min_baseline_cents,min_discount_bps,min_savings_cents,min_match_confidence,
                     allow_unmatched,baseline_method,closing_offsets_min)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(rule_key) DO UPDATE SET category=excluded.category, parent_rule_id=excluded.parent_rule_id,
                     enabled=excluded.enabled, data_json=excluded.data_json, config_hash=excluded.config_hash,
                     include_keywords=excluded.include_keywords,exclude_keywords=excluded.exclude_keywords,
                     include_brands=excluded.include_brands,exclude_brands=excluded.exclude_brands,
                     exclude_models=excluded.exclude_models,attr_constraints=excluded.attr_constraints,
                     allowed_conditions=excluded.allowed_conditions,min_baseline_cents=excluded.min_baseline_cents,
                     min_discount_bps=excluded.min_discount_bps,min_savings_cents=excluded.min_savings_cents,
                     min_match_confidence=excluded.min_match_confidence,allow_unmatched=excluded.allow_unmatched,
                     baseline_method=excluded.baseline_method,closing_offsets_min=excluded.closing_offsets_min,
                     updated_at=unixepoch() RETURNING rule_id""",
                (rule["rule_key"], rule["category"], parent_id, int(rule["enabled"]), rule_json,
                 sha256(rule_json.encode()).hexdigest(),
                 *(dump(rule.get(key, [])) for key in (
                     "include_keywords", "exclude_keywords", "include_brands", "exclude_brands", "exclude_models"
                 )), dump(rule.get("attr_constraints", {})), dump(rule["allowed_conditions"]),
                 round(rule["min_baseline_usd"] * 100), round(rule["min_discount"] * 10000),
                 round(rule["min_savings_usd"] * 100), rule["min_match_confidence"], int(rule["allow_unmatched"]),
                 rule["baseline_method"], dump(rule["closing_soon"]["offsets_min"])),
            ).fetchone()
            if parent_id is None:
                parent_id = row[0]
    db.execute(
        """INSERT INTO pipeline_jobs(kind,ref,due_at)
           SELECT 'score',CAST(listing_id AS TEXT),unixepoch() FROM listings_and_lots WHERE status IN ('active','closing')
           ON CONFLICT(kind,ref) DO UPDATE SET due_at=min(due_at,excluded.due_at)"""
    )
    set_state(db, "watchlist_hash", config_hash)
    return True


def _catalog_category(db, watchlist, item):
    if item.category in watchlist.categories:
        return item.category
    ids = {str(item.category)} | {str(node) for node in item.attrs.get("category_ids", [])}
    if ids - {""}:
        for row in db.execute("SELECT node_id,category FROM category_nodes"):
            if row["node_id"] in ids:
                return row["category"]
    for parent, _ in compiled_rules(watchlist, item.source_id):
        lookup = dict(parent, include_brands=[], allowed_conditions=[], attr_constraints={})
        listing = {"title_raw": item.title, "description_raw": item.description, "brand": item.brand,
                   "condition_grade": item.condition}
        if applies_to_rule(listing, None, lookup, global_exclude_keywords=watchlist.defaults.global_exclude_keywords):
            return parent["category"]
    return ""


def _brand_names(watchlist, category):
    selected = watchlist.categories.get(category)
    if selected:
        return selected.include_brands
    return tuple({brand for config in watchlist.categories.values() for brand in config.include_brands})


def upsert_product(db, asin, title, category, identity, baseline):
    if not asin or not re.fullmatch(r"[A-Z0-9]{10}", asin):
        return None
    columns = ("asin", "title", "category", "brand", "brand_norm", "mpn", "mpn_norm", "attrs_json", "is_accessory")
    fields = dict(asin=asin, title=title, category=category, brand=identity.get("brand"),
                  brand_norm=identity.get("brand_norm"), mpn=identity.get("mpn"), mpn_norm=identity.get("mpn_norm"),
                  attrs_json=dump(identity.get("attrs", {})), is_accessory=int(identity.get("is_accessory", False)))
    fields.update({key: baseline[key] for key in BASELINE_FIELDS if baseline.get(key) is not None})
    all_columns = (*columns, *(key for key in BASELINE_FIELDS if key in fields))
    updates = [f"{key}=excluded.{key}" for key in BASELINE_FIELDS if key in fields]
    updates += [
        "title=coalesce(nullif(excluded.title,''),title)",
        "category=coalesce(nullif(excluded.category,''),category)",
        "brand=coalesce(excluded.brand,brand)", "brand_norm=coalesce(excluded.brand_norm,brand_norm)",
        "mpn=coalesce(excluded.mpn,mpn)", "mpn_norm=coalesce(excluded.mpn_norm,mpn_norm)",
        "attrs_json=CASE WHEN excluded.attrs_json='{}' THEN attrs_json ELSE excluded.attrs_json END",
        "is_accessory=max(is_accessory,excluded.is_accessory)", "updated_at=unixepoch()",
    ]
    row = db.execute(
        f"""INSERT INTO canonical_products({','.join(all_columns)}) VALUES ({','.join('?' for _ in all_columns)})
            ON CONFLICT(asin) DO UPDATE SET {','.join(updates)} RETURNING product_id""",
        tuple(fields[key] for key in all_columns),
    ).fetchone()
    product_id = row[0]
    for key, identifier in (("gtin14", identity.get("gtin")), ("bestbuy_sku", identity.get("sku"))):
        if identifier:
            db.execute(
                "INSERT OR IGNORE INTO product_identifiers(id_type,id_value,product_id) VALUES (?,?,?)",
                (key, identifier, product_id),
            )
    if fields.get("baseline_updated_at"):
        enqueue_product_scores(db, product_id)
    return product_id


def enqueue_product_scores(db, product_id):
    for row in db.execute(
        "SELECT listing_id FROM listings_and_lots WHERE product_id=? AND status IN ('active','closing')", (product_id,)
    ):
        enqueue(db, "score", row[0])


def store_retail_baseline(db, asin, title, category, identity, evidence):
    if not evidence or not title:
        return None
    existing = db.execute("SELECT product_id FROM canonical_products WHERE asin=?", (asin,)).fetchone()
    product_id = existing[0] if existing else upsert_product(db, asin, title, category, identity, {})
    if product_id is not None:
        db.execute(
            """INSERT INTO retail_baselines(product_id,evidence_json) VALUES (?,?)
               ON CONFLICT(product_id) DO UPDATE SET evidence_json=excluded.evidence_json""",
            (product_id, dump(evidence)),
        )
        enqueue_product_scores(db, product_id)
    return product_id


def _bestbuy_baseline(db, item, identity, category):
    if not item.current_new_cents or not identity["gtin"] or identity["is_accessory"] or identity["bulk"]:
        return None
    existing = db.execute(
        """SELECT p.product_id,p.asin FROM product_identifiers i JOIN canonical_products p USING(product_id)
           WHERE i.id_type='gtin14' AND i.id_value=?""", (identity["gtin"],)
    ).fetchone()
    if existing:
        if not existing["asin"]:
            db.execute(
                """UPDATE canonical_products SET current_new_cents=?,baseline_updated_at=?,updated_at=unixepoch()
                   WHERE product_id=?""", (item.current_new_cents, item.baseline_updated_at, existing["product_id"])
            )
            enqueue_product_scores(db, existing["product_id"])
        return existing["product_id"]
    product_id = db.execute(
        """INSERT INTO canonical_products(title,category,brand,brand_norm,mpn,mpn_norm,attrs_json,
             current_new_cents,baseline_source,baseline_confidence,baseline_updated_at)
           VALUES (?,?,?,?,?,?,?,?,'bestbuy',0.85,?)""",
        (item.title, category, identity["brand"], identity["brand_norm"], identity["mpn"], identity["mpn_norm"],
         dump(identity["attrs"]), item.current_new_cents, item.baseline_updated_at),
    ).lastrowid
    db.execute("INSERT INTO product_identifiers(id_type,id_value,product_id) VALUES ('gtin14',?,?)",
               (identity["gtin"], product_id))
    if identity["sku"]:
        db.execute("INSERT OR IGNORE INTO product_identifiers(id_type,id_value,product_id) VALUES ('bestbuy_sku',?,?)",
                   (identity["sku"], product_id))
    return product_id


def _safe_url(url):
    parts = urlsplit(url)
    return parts.scheme in {"http", "https"} and bool(parts.hostname) and not parts.username and not parts.password


def store_listing(db, item: Listing, observed_at: int, watchlist: Watchlist):
    source_info = resolve_sources(watchlist)[item.source_id]
    existing = db.execute(
        "SELECT * FROM listings_and_lots WHERE source_id=? AND external_id=?", (item.source_id, item.external_id)
    ).fetchone()
    if existing and observed_at < existing["last_seen_at"]:
        return existing["listing_id"]
    if not _safe_url(item.url) or not item.title.strip() or not item.external_id:
        raise ValueError("Listing is missing a valid ID, title or HTTP URL")
    if item.sale_format == "auction" and item.end_at is None:
        raise ValueError("Auction is missing its end time")
    raw = asdict(item)
    category = _catalog_category(db, watchlist, item)
    raw["category"] = category
    identity = extract_identity(raw, _brand_names(watchlist, category))
    premium = item.premium_bps if item.premium_bps is not None else round(source_info.buyers_premium * 10000)
    observed_premium = item.premium_bps is not None
    if not observed_premium and existing and existing["premium_observed"]:
        premium = existing["buyers_premium_bps"]
        observed_premium = True
    fingerprint = sha256(
        (identity["normalized_title"] + "|" + (urlsplit(item.image_url).path if item.image_url else "")).encode()
    ).hexdigest()
    relist_of = None
    if not existing:
        earlier = db.execute(
            """SELECT listing_id FROM listings_and_lots WHERE source_id=? AND content_fingerprint=?
               AND status IN ('ended','sold','withdrawn') AND last_seen_at>=? ORDER BY last_seen_at DESC LIMIT 1""",
            (item.source_id, fingerprint, observed_at - 45 * 86400),
        ).fetchone()
        relist_of = earlier[0] if earlier else None
    extensions = existing["end_extended_count"] if existing else 0
    if existing and existing["auction_end_at"] and item.end_at and item.end_at > existing["auction_end_at"]:
        extensions += 1
        if item.event_id:
            db.execute(
                """UPDATE listings_and_lots SET next_poll_at=?
                   WHERE source_id=? AND event_external_id=? AND listing_id<>?
                     AND status IN ('active','closing') AND next_poll_at IS NOT NULL""",
                (observed_at, item.source_id, item.event_id, existing["listing_id"]),
            )
    facts = dict(
        source_id=item.source_id, external_id=item.external_id, url=item.url, title_raw=item.title,
        description_raw=item.description, sale_format=item.sale_format, condition_grade=item.condition,
        category=category, brand=identity.get("brand"), mpn=identity.get("mpn"), asin=identity.get("asin"),
        gtin=identity.get("gtin"), sku=identity.get("sku"), attrs_json=dump(identity.get("attrs", {})),
        quantity=identity.get("quantity", 1), current_price_cents=item.price_cents, bid_count=item.bid_count,
        buyers_premium_bps=premium, premium_observed=int(observed_premium),
        claimed_retail_cents=item.claimed_retail_cents, auction_end_at=item.end_at,
        status=item.status, image_url=item.image_url if item.image_url and _safe_url(item.image_url) else None,
        event_external_id=item.event_id, shipping_cents=item.shipping_cents, bid_increment_cents=item.bid_increment_cents,
        fall_step_cents=item.fall_step_cents, fall_interval_s=item.fall_interval_s, content_fingerprint=fingerprint,
        end_extended_count=extensions, last_seen_at=observed_at, missed_sweeps=0,
    )
    if existing:
        for key in ("description_raw", "brand", "mpn", "asin", "gtin", "sku", "image_url", "event_external_id",
                    "shipping_cents", "bid_increment_cents", "fall_step_cents", "fall_interval_s", "claimed_retail_cents"):
            facts[key] = facts[key] if facts[key] not in (None, "") else existing[key]
        facts["attrs_json"] = dump({**json.loads(existing["attrs_json"]), **identity.get("attrs", {})})
        facts["category"] = category or existing["category"]
        facts["verified_at"] = item.verified_at or (
            existing["verified_at"] if item.price_cents == existing["current_price_cents"] else None
        )
        listing_id = existing["listing_id"]
        db.execute(
            f"UPDATE listings_and_lots SET {','.join(f'{key}=?' for key in facts)} WHERE listing_id=?",
            (*facts.values(), listing_id),
        )
    else:
        facts.update(first_seen_at=observed_at, relist_of=relist_of, verified_at=item.verified_at)
        listing_id = db.execute(
            f"INSERT INTO listings_and_lots({','.join(facts)}) VALUES ({','.join('?' for _ in facts)})",
            tuple(facts.values()),
        ).lastrowid
    if not existing or (item.price_cents, item.bid_count, item.end_at) != (
        existing["current_price_cents"], existing["bid_count"], existing["auction_end_at"]
    ):
        db.execute(
            """INSERT INTO price_snapshots(listing_id,observed_at,price_cents,bid_count,end_at) VALUES (?,?,?,?,?)
               ON CONFLICT(listing_id,observed_at) DO UPDATE SET price_cents=excluded.price_cents,
                 bid_count=excluded.bid_count,end_at=excluded.end_at,landed_cents=NULL""",
            (listing_id, observed_at, item.price_cents, item.bid_count, item.end_at),
        )
    if item.asin and item.source_id == "keepa":
        product = db.execute("SELECT 1 FROM canonical_products WHERE asin=?", (item.asin,)).fetchone()
        if not product or item.baseline_updated_at:
            upsert_product(db, item.asin, item.title, category, identity, raw)
    if item.asin and item.source_id == "amazon":
        store_retail_baseline(db, item.asin, item.title, category, identity, item.attrs.get("retail_evidence"))
    if item.source_id == "bestbuy" and item.baseline_source == "bestbuy":
        _bestbuy_baseline(db, item, identity, category)
    product_id = resolve_listing_match(db, listing_id, watchlist)
    if product_id and identity["gtin"] and not db.execute(
        "SELECT asin FROM canonical_products WHERE product_id=?", (product_id,)
    ).fetchone()[0]:
        cooldown = int(get_state(db, f"identity:{listing_id}", "0"))
        if cooldown < int(time()) - 7 * 86400:
            enqueue(db, "identity", listing_id)
    enqueue(db, "score", listing_id)
    return listing_id


def resolve_listing_match(db, listing_id, watchlist, *, lookup=True):
    row = db.execute("SELECT * FROM listings_and_lots WHERE listing_id=?", (listing_id,)).fetchone()
    if not row or row["product_id"]:
        return row["product_id"] if row else None
    review = db.execute("SELECT state FROM match_reviews WHERE listing_id=?", (listing_id,)).fetchone()
    if review and review["state"] != "pending":
        return None
    result = match(db, dict(row), _brand_names(watchlist, row["category"]))
    if result["product_id"]:
        db.execute(
            "UPDATE listings_and_lots SET product_id=?,match_method=?,match_confidence=? WHERE listing_id=?",
            (result["product_id"], result["match_method"], result["match_confidence"], listing_id),
        )
        db.execute("DELETE FROM match_reviews WHERE listing_id=? AND state='pending'", (listing_id,))
        return result["product_id"]
    if result["candidates"]:
        db.execute(
            """INSERT INTO match_reviews(listing_id,candidates_json) VALUES (?,?)
               ON CONFLICT(listing_id) DO UPDATE SET candidates_json=excluded.candidates_json,updated_at=unixepoch()""",
            (listing_id, dump(result["candidates"])),
        )
    identity = result["identity"]
    if lookup and not (identity["bulk"] or identity["is_accessory"]) and (
        identity["asin"] or identity["gtin"] or (identity["brand"] and identity["model_tokens"])
    ):
        cooldown = get_state(db, f"identity:{listing_id}")
        if not cooldown or int(cooldown) < int(time()) - 7 * 86400:
            enqueue(db, "identity", listing_id)
    return None


def _same_product_comps(db, listing, now):
    if not listing.get("brand") or not listing["category"]:
        return []
    attrs = json.loads(listing["attrs_json"])
    peers = db.execute(
        """SELECT attrs_json,baseline_90d_cents,baseline_180d_cents,current_new_cents
           FROM canonical_products WHERE category=? AND brand_norm=? AND is_accessory=0
           AND baseline_90d_cents>0 AND baseline_180d_cents>0 AND baseline_updated_at>=? LIMIT 100""",
        (listing["category"], normalize_brand(listing["brand"]), now - 21 * 86400),
    )
    return [
        min(value for value in (row["baseline_90d_cents"], row["baseline_180d_cents"], row["current_new_cents"])
            if value and value > 0)
        for row in peers if any(json.loads(row["attrs_json"]).get(key) == value for key, value in attrs.items())
        and not any(key in attrs and attrs[key] != value for key, value in json.loads(row["attrs_json"]).items())
    ]


def _select_rule(db, listing, product, watchlist):
    global_exclude = watchlist.defaults.global_exclude_keywords
    for parent, children in compiled_rules(watchlist, listing["source_id"]):
        if not parent["enabled"]:
            continue
        category_match = parent["category"] in (listing["category"], (product or {}).get("category"))
        category_filter = {**parent, "allowed_conditions": [], "attr_constraints": {}}
        if not applies_to_rule(listing, product, category_filter,
                               global_exclude_keywords=global_exclude, category_match=category_match):
            continue
        for child in sorted(children, key=lambda rule: max(map(len, rule.get("include_keywords", [""]) or [""])), reverse=True):
            if child["enabled"] and applies_to_rule(listing, product, child, global_exclude_keywords=global_exclude):
                return child
        if applies_to_rule(listing, product, parent, global_exclude_keywords=global_exclude, category_match=category_match):
            return parent
    return None


def listing_verdict(db, listing, watchlist, now):
    product_row = db.execute(
        "SELECT * FROM canonical_products WHERE product_id=?", (listing["product_id"],)
    ).fetchone()
    product = dict(product_row) if product_row else None
    if product:
        row = db.execute("SELECT evidence_json FROM retail_baselines WHERE product_id=?", (product["product_id"],)).fetchone()
        if row and (listing["source_id"] != "keepa" and (
            product.get("baseline_source") != "keepa" or (product.get("baseline_updated_at") or 0) < now - 7 * 86400
        )):
            evidence = json.loads(row[0])
            if listing["source_id"] == "amazon" and listing["condition_grade"] == "new":
                evidence.pop("current_new_cents", None)
            if evidence.get("baseline_updated_at", 0) >= now - 21 * 86400:
                product = {**product, **dict.fromkeys(BASELINE_FIELDS), **evidence}
    if listing["source_id"] == "walmart" and not (product or {}).get("baseline_source"):
        observed = json.loads(listing["attrs_json"]).get("retail_evidence")
        if observed:
            product = {**(product or {}), **observed}
            listing = {**listing, "match_confidence": listing["match_confidence"] or 1.0}
    source = resolve_sources(watchlist)[listing["source_id"]].model_dump()
    source["source_id"] = listing["source_id"]
    if not listing.get("premium_observed"):
        listing = {**listing, "buyers_premium_bps": None}
    configured = watchlist.sources.get(listing["source_id"])
    if not configured or "min_discount" not in configured.model_fields_set:
        source.pop("min_discount", None)
    source["risk_override"] = _risk_override(db, listing)
    rule = _select_rule(db, listing, product, watchlist)
    comps = _same_product_comps(db, listing, now) if not product else []
    verdict = score(listing, product, rule or watchlist.defaults.model_dump(), source, now, comps)
    if not rule:
        verdict.update(qualified=False, reason="No watchlist rule applies")
    if not source["enabled"]:
        verdict.update(qualified=False, reason="Source disabled")
    if listing["status"] not in ACTIVE or listing["missed_sweeps"] >= 2:
        verdict.update(qualified=False, reason="Listing is no longer confirmed active")
    return rule, verdict


def _risk_override(db, listing):
    value = get_state(db, f"risk:{listing['source_id']}:{listing['condition_grade']}")
    return json.loads(value) if value else None


def rescore(db, listing_id, watchlist, now=None):
    from .alerts import evaluate_alerts, next_observation

    now = int(time()) if now is None else now
    row = db.execute("SELECT * FROM listings_and_lots WHERE listing_id=?", (listing_id,)).fetchone()
    if not row:
        return None
    listing = dict(row)
    rule, verdict = listing_verdict(db, listing, watchlist, now)
    rule_id = None
    if rule:
        rule_row = db.execute("SELECT rule_id FROM watchlist_rules WHERE rule_key=?", (rule["rule_key"],)).fetchone()
        rule_id = rule_row[0] if rule_row else None
    fields = ("qualified", "reason", "landed_cents", "adjusted_cents", "baseline_cents", "effective_baseline_cents",
              "discount_bps", "savings_cents", "max_bid_cents", "score")
    db.execute(
        f"""INSERT INTO listing_scores(listing_id,rule_id,{','.join(fields)},scored_at,details_json)
            VALUES ({','.join('?' for _ in range(len(fields) + 4))})
            ON CONFLICT(listing_id) DO UPDATE SET rule_id=excluded.rule_id,
              {','.join(f'{key}=excluded.{key}' for key in fields)},scored_at=excluded.scored_at,
              details_json=excluded.details_json""",
        (listing_id, rule_id, *(verdict.get(key) for key in fields), now, dump(verdict)),
    )
    db.execute(
        """UPDATE price_snapshots SET landed_cents=? WHERE listing_id=? AND observed_at=(
           SELECT max(observed_at) FROM price_snapshots WHERE listing_id=?)""",
        (verdict.get("landed_cents"), listing_id, listing_id),
    )
    next_poll = next_observation(listing, verdict, rule, now)
    db.execute("UPDATE listings_and_lots SET next_poll_at=? WHERE listing_id=?", (next_poll, listing_id))
    if listing["product_id"] and verdict.get("needs_baseline_refresh"):
        enqueue(db, "baseline", listing["product_id"])
    if listing["source_id"] == "keepa" and (not listing["verified_at"] or listing["verified_at"] < now - 900):
        checked = int(get_state(db, f"verify:{listing_id}", "0"))
        if rule and listing["status"] in ACTIVE and checked < now - 900 and (
            verdict["qualified"] or not verdict.get("baseline_cents")
        ):
            enqueue(db, "verify", listing_id)
    elif rule and verdict["qualified"]:
        evaluate_alerts(db, listing, rule, verdict, rule_id, now)
    return verdict


def rules_dry_run(db, text: str, settings: Settings):
    watchlist = rules_validate(text)
    now = int(time())
    results = []
    for row in db.execute("SELECT * FROM listings_and_lots WHERE status IN ('active','closing')"):
        listing = dict(row)
        rule, verdict = listing_verdict(db, listing, watchlist, now)
        if rule and verdict["qualified"]:
            results.append({**verdict, **listing, "rule_key": rule["rule_key"]})
    return sorted(results, key=lambda row: row["score"], reverse=True)


def rules_save(db, text: str, settings: Settings):
    watchlist = rules_validate(text)
    results = rules_dry_run(db, text, settings)
    path = Path(settings.rules_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temporary:
        temporary.write(text.rstrip() + "\n")
        staging = Path(temporary.name)
    try:
        with transaction(db):
            sync_config(db, watchlist)
            os.replace(staging, path)
    finally:
        staging.unlink(missing_ok=True)
    return results


def review_match(db, listing_id, product_id):
    with transaction(db):
        if not db.execute("SELECT 1 FROM listings_and_lots WHERE listing_id=?", (listing_id,)).fetchone():
            raise ValueError("Listing was not found")
        if product_id is not None and not db.execute(
            "SELECT 1 FROM canonical_products WHERE product_id=?", (product_id,)
        ).fetchone():
            raise ValueError("Product was not found")
        db.execute(
            "UPDATE listings_and_lots SET product_id=?,match_method=?,match_confidence=? WHERE listing_id=?",
            (product_id, "manual" if product_id else None, 1 if product_id else None, listing_id),
        )
        db.execute(
            """INSERT INTO match_reviews(listing_id,candidates_json,state) VALUES (?,'[]',?)
               ON CONFLICT(listing_id) DO UPDATE SET state=excluded.state,updated_at=unixepoch()""",
            (listing_id, "confirmed" if product_id else "rejected"),
        )
        enqueue(db, "score", listing_id)


def replay(db, dead_id):
    with transaction(db):
        row = db.execute("SELECT * FROM dead_letters WHERE dead_id=? AND resolved_at IS NULL", (dead_id,)).fetchone()
        if not row:
            raise ValueError("Open dead letter was not found")
        payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
        stage = row["stage"]
        if stage == "parse":
            store_raw(db, RawEvent(row["source_id"], payload["event"], payload["fetched_at"]))
        elif stage == "alert":
            db.execute(
                "UPDATE sent_alerts SET delivery_status='queued',attempts=0,next_attempt_at=0 WHERE alert_id=?",
                (row["ref"],),
            )
        else:
            enqueue(db, payload.get("kind", {"fetch": "sweep", "match": "identity"}.get(stage, stage)), row["ref"],
                    payload=payload.get("payload"))
        db.execute("UPDATE dead_letters SET resolved_at=unixepoch() WHERE dead_id=?", (dead_id,))


def record_purchase(db, listing_id, invoice_cents, outcome, notes=""):
    if type(invoice_cents) is not int or invoice_cents < 0 or outcome not in {"working", "defective", "returned", "unknown"}:
        raise ValueError("Supply a nonnegative invoice total and a valid purchase outcome")
    row = db.execute("SELECT landed_cents FROM listing_scores WHERE listing_id=?", (listing_id,)).fetchone()
    if not row or row[0] is None:
        raise ValueError("Score the listing before recording a purchase")
    with transaction(db):
        return db.execute(
            "INSERT INTO purchases(listing_id,invoice_cents,expected_cents,outcome,notes) VALUES (?,?,?,?,?)",
            (listing_id, invoice_cents, row[0], outcome, notes[:3000]),
        ).lastrowid
