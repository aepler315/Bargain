PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS sources (
  source_id          TEXT PRIMARY KEY,              -- 'keepa', 'bestbuy', 'buywander', 'bargain_reboot', 'voltage'
  display_name       TEXT NOT NULL,
  access_type        TEXT NOT NULL CHECK (access_type IN ('official_api','unofficial_json','html','browser')),
  buyers_premium_bps INTEGER NOT NULL DEFAULT 0 CHECK (buyers_premium_bps BETWEEN 0 AND 5000),
  tax_rate_bps       INTEGER NOT NULL DEFAULT 910  CHECK (tax_rate_bps BETWEEN 0 AND 2000),
  fixed_fee_cents    INTEGER NOT NULL DEFAULT 0,
  enabled            INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
  tos_ack            INTEGER NOT NULL DEFAULT 0 CHECK (tos_ack IN (0,1)),
  health TEXT NOT NULL DEFAULT 'idle',
  fail_streak INTEGER NOT NULL DEFAULT 0,
  paused_until INTEGER,
  reason TEXT,
  last_success_at INTEGER
) STRICT;

CREATE TABLE IF NOT EXISTS canonical_products (
  product_id          INTEGER PRIMARY KEY,
  asin                TEXT UNIQUE CHECK (asin IS NULL OR length(asin) = 10),
  brand               TEXT,
  brand_norm          TEXT,
  mpn                 TEXT,
  mpn_norm            TEXT,                          -- uppercase, no spaces or hyphens
  title               TEXT NOT NULL,
  category            TEXT NOT NULL,                 -- watchlist category key, e.g. 'ssd'
  attrs_json          TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(attrs_json)),
  is_accessory        INTEGER NOT NULL DEFAULT 0 CHECK (is_accessory IN (0,1)),
  baseline_90d_cents  INTEGER CHECK (baseline_90d_cents  IS NULL OR baseline_90d_cents  > 0),
  baseline_180d_cents INTEGER CHECK (baseline_180d_cents IS NULL OR baseline_180d_cents > 0),
  avg_30d_cents       INTEGER CHECK (avg_30d_cents       IS NULL OR avg_30d_cents       > 0),
  current_new_cents   INTEGER,
  baseline_source     TEXT CHECK (baseline_source IN ('keepa','bestbuy','comps','claimed_retail')),
  baseline_confidence REAL NOT NULL DEFAULT 0 CHECK (baseline_confidence BETWEEN 0 AND 1),
  baseline_updated_at INTEGER,                       -- unix seconds, UTC
  created_at          INTEGER NOT NULL DEFAULT (unixepoch()),
  updated_at          INTEGER NOT NULL DEFAULT (unixepoch())
) STRICT;
CREATE INDEX IF NOT EXISTS idx_products_brand_mpn ON canonical_products (brand_norm, mpn_norm);
CREATE INDEX IF NOT EXISTS idx_products_category  ON canonical_products (category);
CREATE INDEX IF NOT EXISTS idx_products_stale     ON canonical_products (baseline_updated_at);

CREATE TABLE IF NOT EXISTS product_identifiers (                   -- one product, many UPC/EAN/SKU values
  id_type    TEXT NOT NULL CHECK (id_type IN ('upc','ean','gtin14','bestbuy_sku','mpn')),
  id_value   TEXT NOT NULL,
  product_id INTEGER NOT NULL REFERENCES canonical_products (product_id) ON DELETE CASCADE,
  PRIMARY KEY (id_type, id_value)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_identifiers_product ON product_identifiers (product_id);

CREATE VIRTUAL TABLE IF NOT EXISTS product_fts USING fts5 (
  title, brand, mpn, content = 'canonical_products', content_rowid = 'product_id'
);

CREATE TABLE IF NOT EXISTS listings_and_lots (
  listing_id          INTEGER PRIMARY KEY,
  source_id           TEXT NOT NULL REFERENCES sources (source_id),
  external_id         TEXT NOT NULL,                 -- ASIN+condition, Best Buy SKU+condition, lot/listing id
  url                 TEXT NOT NULL,
  title_raw           TEXT NOT NULL,
  description_raw     TEXT,
  sale_format         TEXT NOT NULL CHECK (sale_format IN ('fixed','auction','falling_price')),
  condition_grade     TEXT NOT NULL CHECK (condition_grade IN
                        ('new','open_box','refurbished','like_new','very_good','good','acceptable','untested','unknown')),
  product_id          INTEGER REFERENCES canonical_products (product_id) ON DELETE SET NULL,
  match_method        TEXT CHECK (match_method IN ('asin','gtin','brand_mpn','fuzzy','manual')),
  match_confidence    REAL CHECK (match_confidence IS NULL OR match_confidence BETWEEN 0 AND 1),
  quantity            INTEGER NOT NULL DEFAULT 1 CHECK (quantity >= 1),
  current_price_cents INTEGER NOT NULL CHECK (current_price_cents >= 0),
  bid_count           INTEGER,
  buyers_premium_bps  INTEGER NOT NULL DEFAULT 0 CHECK (buyers_premium_bps BETWEEN 0 AND 5000),
  premium_observed INTEGER NOT NULL DEFAULT 0 CHECK (premium_observed IN (0,1)),
  claimed_retail_cents INTEGER,
  fall_step_cents     INTEGER,                       -- falling_price only
  fall_interval_s     INTEGER,
  auction_end_at      INTEGER,                       -- unix seconds, UTC; NULL for fixed price
  end_extended_count  INTEGER NOT NULL DEFAULT 0,
  status              TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','closing','ended','sold','withdrawn')),
  category TEXT NOT NULL DEFAULT '',
  brand TEXT,
  mpn TEXT,
  asin TEXT,
  gtin TEXT,
  sku TEXT,
  attrs_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(attrs_json)),
  image_url TEXT,
  event_external_id TEXT,
  verified_at INTEGER,
  shipping_cents INTEGER,
  bid_increment_cents INTEGER,
  missed_sweeps INTEGER NOT NULL DEFAULT 0,
  content_fingerprint TEXT,                          -- sha1 of normalized title + image hash, for relist detection
  relist_of           INTEGER REFERENCES listings_and_lots (listing_id) ON DELETE SET NULL,
  first_seen_at       INTEGER NOT NULL DEFAULT (unixepoch()),
  last_seen_at        INTEGER NOT NULL DEFAULT (unixepoch()),
  next_poll_at        INTEGER,
  UNIQUE (source_id, external_id),
  CHECK (sale_format <> 'auction' OR auction_end_at IS NOT NULL)
) STRICT;
CREATE INDEX IF NOT EXISTS idx_listings_poll        ON listings_and_lots (next_poll_at) WHERE status IN ('active','closing');
CREATE INDEX IF NOT EXISTS idx_listings_end         ON listings_and_lots (auction_end_at) WHERE status IN ('active','closing');
CREATE INDEX IF NOT EXISTS idx_listings_product     ON listings_and_lots (product_id, status);
CREATE INDEX IF NOT EXISTS idx_listings_fingerprint ON listings_and_lots (source_id, content_fingerprint);

CREATE TABLE IF NOT EXISTS price_snapshots (
  listing_id   INTEGER NOT NULL REFERENCES listings_and_lots (listing_id) ON DELETE CASCADE,
  observed_at  INTEGER NOT NULL,
  price_cents  INTEGER NOT NULL CHECK (price_cents >= 0),
  bid_count    INTEGER,
  end_at       INTEGER,                              -- end time as seen in this observation
  landed_cents INTEGER,
  PRIMARY KEY (listing_id, observed_at)
) STRICT, WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS watchlist_rules (
  rule_id             INTEGER PRIMARY KEY,
  rule_key            TEXT NOT NULL UNIQUE,          -- 'ssd', 'tools/milwaukee-m18'
  category            TEXT NOT NULL,
  parent_rule_id      INTEGER REFERENCES watchlist_rules (rule_id) ON DELETE CASCADE,
  include_keywords    TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(include_keywords)),
  exclude_keywords    TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(exclude_keywords)),
  include_brands      TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(include_brands)),
  exclude_brands      TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(exclude_brands)),
  exclude_models      TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(exclude_models)),   -- regex list
  attr_constraints    TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(attr_constraints)),
  allowed_conditions  TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(allowed_conditions)),
  min_baseline_cents  INTEGER NOT NULL DEFAULT 7500 CHECK (min_baseline_cents >= 0),
  min_discount_bps    INTEGER NOT NULL DEFAULT 5000 CHECK (min_discount_bps BETWEEN 0 AND 10000),
  min_savings_cents   INTEGER NOT NULL DEFAULT 4000 CHECK (min_savings_cents >= 0),
  min_match_confidence REAL NOT NULL DEFAULT 0.86 CHECK (min_match_confidence BETWEEN 0 AND 1),
  allow_unmatched     INTEGER NOT NULL DEFAULT 0 CHECK (allow_unmatched IN (0,1)),
  baseline_method     TEXT NOT NULL DEFAULT 'min_median_90_180'
                        CHECK (baseline_method IN ('min_median_90_180','median_90','avg30')),
  closing_offsets_min TEXT NOT NULL DEFAULT '[30,5]' CHECK (json_valid(closing_offsets_min)),
  enabled             INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
  data_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(data_json)),
  config_hash         TEXT NOT NULL,                 -- hash of the YAML block this row was loaded from
  updated_at          INTEGER NOT NULL DEFAULT (unixepoch())
) STRICT;
CREATE INDEX IF NOT EXISTS idx_rules_category ON watchlist_rules (category) WHERE enabled = 1;

CREATE TABLE IF NOT EXISTS sent_alerts (
  alert_id        INTEGER PRIMARY KEY,
  dedup_key       TEXT NOT NULL UNIQUE,              -- formats in section 1.4
  alert_type      TEXT NOT NULL CHECK (alert_type IN ('new_deal','price_drop','closing_soon','parser_health')),
  listing_id      INTEGER REFERENCES listings_and_lots (listing_id) ON DELETE CASCADE,
  product_id      INTEGER REFERENCES canonical_products (product_id) ON DELETE SET NULL,
  rule_id         INTEGER REFERENCES watchlist_rules (rule_id) ON DELETE SET NULL,
  price_cents     INTEGER,
  landed_cents    INTEGER,                           -- landed cost at alert time
  adjusted_cents  INTEGER,
  baseline_cents  INTEGER,
  discount_bps    INTEGER,
  max_bid_cents   INTEGER,
  channel         TEXT NOT NULL CHECK (channel IN ('ntfy','discord','telegram')),
  delivery_status TEXT NOT NULL DEFAULT 'queued' CHECK (delivery_status IN ('queued','sent','failed','suppressed')),
  sent_at         INTEGER NOT NULL DEFAULT (unixepoch()),
  payload_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(payload_json)),
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at INTEGER NOT NULL DEFAULT 0,
  digest_at INTEGER,
  error_detail TEXT,
  final_offset INTEGER NOT NULL DEFAULT 0,
  CHECK (alert_type = 'parser_health'
         OR (listing_id IS NOT NULL AND price_cents IS NOT NULL AND landed_cents IS NOT NULL
             AND baseline_cents IS NOT NULL AND discount_bps IS NOT NULL))
) STRICT;
CREATE INDEX IF NOT EXISTS idx_alerts_listing ON sent_alerts (listing_id, alert_type, sent_at DESC);
CREATE INDEX IF NOT EXISTS idx_alerts_product ON sent_alerts (product_id, sent_at DESC);

CREATE TABLE IF NOT EXISTS raw_events (                            -- ingestion outbox; pipeline claims rows in order
  event_id     INTEGER PRIMARY KEY,
  source_id    TEXT NOT NULL REFERENCES sources (source_id),
  fetched_at   INTEGER NOT NULL DEFAULT (unixepoch()),
  payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
  processed_at INTEGER,
  attempts     INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX IF NOT EXISTS idx_raw_pending ON raw_events (event_id) WHERE processed_at IS NULL;

CREATE TABLE IF NOT EXISTS dead_letters (
  dead_id      INTEGER PRIMARY KEY,
  stage        TEXT NOT NULL CHECK (stage IN ('fetch','parse','match','score','alert')),
  source_id    TEXT REFERENCES sources (source_id),
  ref          TEXT,                                 -- URL, event_id or listing_id
  error_class  TEXT NOT NULL,
  error_detail TEXT,
  payload_json TEXT,
  attempts     INTEGER NOT NULL,
  created_at   INTEGER NOT NULL DEFAULT (unixepoch()),
  resolved_at  INTEGER
) STRICT;
CREATE INDEX IF NOT EXISTS idx_dead_open ON dead_letters (stage, created_at) WHERE resolved_at IS NULL;

CREATE TABLE IF NOT EXISTS collector_runs (                        -- parser health and canary history
  run_id        INTEGER PRIMARY KEY,
  source_id     TEXT NOT NULL REFERENCES sources (source_id),
  job           TEXT NOT NULL,
  started_at    INTEGER NOT NULL,
  finished_at   INTEGER,
  http_requests INTEGER NOT NULL DEFAULT 0,
  items_parsed  INTEGER NOT NULL DEFAULT 0,
  field_fill_json TEXT CHECK (field_fill_json IS NULL OR json_valid(field_fill_json)),
  tokens_spent  INTEGER NOT NULL DEFAULT 0,
  outcome       TEXT NOT NULL DEFAULT 'running' CHECK (outcome IN ('running','ok','degraded','failed'))
) STRICT;
CREATE INDEX IF NOT EXISTS idx_runs_source ON collector_runs (source_id, started_at DESC);

CREATE TRIGGER IF NOT EXISTS products_ai AFTER INSERT ON canonical_products BEGIN
  INSERT INTO product_fts(rowid,title,brand,mpn) VALUES (new.product_id,new.title,new.brand,new.mpn);
END;
CREATE TRIGGER IF NOT EXISTS products_ad AFTER DELETE ON canonical_products BEGIN
  INSERT INTO product_fts(product_fts,rowid,title,brand,mpn)
    VALUES ('delete',old.product_id,old.title,old.brand,old.mpn);
END;
CREATE TRIGGER IF NOT EXISTS products_au AFTER UPDATE OF title,brand,mpn ON canonical_products BEGIN
  INSERT INTO product_fts(product_fts,rowid,title,brand,mpn)
    VALUES ('delete',old.product_id,old.title,old.brand,old.mpn);
  INSERT INTO product_fts(rowid,title,brand,mpn) VALUES (new.product_id,new.title,new.brand,new.mpn);
END;

CREATE TABLE IF NOT EXISTS product_embeddings (
  product_id INTEGER PRIMARY KEY REFERENCES canonical_products(product_id) ON DELETE CASCADE,
  model TEXT NOT NULL,
  title TEXT NOT NULL,
  embedding BLOB NOT NULL
) STRICT;
CREATE TABLE IF NOT EXISTS listing_scores (
  listing_id INTEGER PRIMARY KEY REFERENCES listings_and_lots(listing_id) ON DELETE CASCADE,
  rule_id INTEGER REFERENCES watchlist_rules(rule_id) ON DELETE SET NULL,
  qualified INTEGER NOT NULL DEFAULT 0 CHECK (qualified IN (0,1)),
  reason TEXT,
  landed_cents INTEGER,
  adjusted_cents INTEGER,
  baseline_cents INTEGER,
  effective_baseline_cents INTEGER,
  discount_bps INTEGER,
  savings_cents INTEGER,
  max_bid_cents INTEGER,
  score REAL NOT NULL DEFAULT 0,
  scored_at INTEGER NOT NULL,
  details_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(details_json))
) STRICT;
CREATE INDEX IF NOT EXISTS idx_scores_deals ON listing_scores(qualified,score DESC);
CREATE TABLE IF NOT EXISTS match_reviews (
  listing_id INTEGER PRIMARY KEY REFERENCES listings_and_lots(listing_id) ON DELETE CASCADE,
  candidates_json TEXT NOT NULL CHECK (json_valid(candidates_json)),
  state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','confirmed','rejected')),
  updated_at INTEGER NOT NULL DEFAULT (unixepoch())
) STRICT;
CREATE TABLE IF NOT EXISTS pipeline_jobs (
  kind TEXT NOT NULL,
  ref TEXT NOT NULL,
  due_at INTEGER NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  payload_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(payload_json)),
  PRIMARY KEY (kind,ref)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_jobs_due ON pipeline_jobs(kind,due_at);
CREATE TABLE IF NOT EXISTS token_ledger (
  ledger_id INTEGER PRIMARY KEY,
  observed_at INTEGER NOT NULL,
  endpoint TEXT NOT NULL,
  priority TEXT NOT NULL,
  tokens_left INTEGER,
  tokens_spent INTEGER NOT NULL DEFAULT 0,
  refill_rate INTEGER,
  refill_in_ms INTEGER
) STRICT;
CREATE INDEX IF NOT EXISTS idx_tokens_observed ON token_ledger(observed_at DESC);
CREATE TABLE IF NOT EXISTS retail_baselines (
  product_id INTEGER PRIMARY KEY REFERENCES canonical_products(product_id) ON DELETE CASCADE,
  evidence_json TEXT NOT NULL CHECK (json_valid(evidence_json))
) STRICT;
CREATE TABLE IF NOT EXISTS retail_credit_reservations (
  reserved_at INTEGER PRIMARY KEY,
  credits INTEGER NOT NULL CHECK (credits > 0)
) STRICT;
CREATE TABLE IF NOT EXISTS walmart_page_fetches (
  fetch_id INTEGER PRIMARY KEY,
  fetched_at INTEGER NOT NULL,
  item_id TEXT NOT NULL,
  source_url TEXT NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('walmart_product_page','walmart_saved_page')),
  outcome TEXT NOT NULL,
  http_status INTEGER,
  retry_at INTEGER,
  observations_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(observations_json))
) STRICT;
CREATE INDEX IF NOT EXISTS idx_walmart_fetch_url ON walmart_page_fetches(source_url,source,fetched_at DESC);
CREATE INDEX IF NOT EXISTS idx_walmart_fetch_time ON walmart_page_fetches(source,fetched_at DESC);
CREATE TABLE IF NOT EXISTS category_nodes (
  category TEXT NOT NULL,
  term TEXT NOT NULL,
  node_id TEXT NOT NULL,
  node_name TEXT,
  PRIMARY KEY (category,node_id)
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS worker_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
) STRICT, WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS purchases (
  purchase_id INTEGER PRIMARY KEY,
  listing_id INTEGER NOT NULL REFERENCES listings_and_lots(listing_id),
  invoice_cents INTEGER NOT NULL CHECK (invoice_cents >= 0),
  expected_cents INTEGER NOT NULL CHECK (expected_cents >= 0),
  outcome TEXT NOT NULL CHECK (outcome IN ('working','defective','returned','unknown')),
  notes TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL DEFAULT (unixepoch()),
  variance_bps INTEGER AS (
    CASE WHEN expected_cents > 0 THEN CAST(ROUND(10000.0 * (invoice_cents-expected_cents)/expected_cents) AS INTEGER) END
  ) VIRTUAL
) STRICT;
