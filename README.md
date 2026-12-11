# Spokane Deal Hunter

Track Spokane liquidation auctions, Amazon Resale, Walmart markdowns, and Best Buy open-box deals from one dashboard. A Python worker collects listings and scores them against market prices. The FastAPI app shows cost breakdowns, auction ceilings, product match reviews, watchlist rules, collector health, alerts, and purchase reconciliation. Both services share a SQLite database.

## Run the sample on Windows

```powershell
uv sync --python 3.12
$env:DH_DEMO = "1"
uv run uvicorn dealhunter.web:app --host 127.0.0.1 --port 8765
```

Open [the sample dashboard](http://127.0.0.1:8765/deals). The sample database is generated automatically at `data/demo.db`. The sample represents fictional prices and offers and makes no collector or notification requests.

## Run on a home server

The Render configuration serves a public, read-only sample on the free tier. Sample data is regenerated when the instance restarts. The home-server setup below runs the persistent database and collector worker.

Copy `.env.example` to `.env`. Set `LOGIMU_API_KEY` for Amazon and Walmart, and `BESTBUY_KEY` for Best Buy. `DH_PASSWORD` sets the dashboard password with `dealhunter` as the username. Compose publishes the dashboard on localhost by default. For remote access, put it behind a private HTTPS or Tailscale endpoint and set a dashboard password.

```sh
mkdir -p config data
cp watchlist.yaml config/watchlist.yaml
docker compose up -d --build
docker compose logs -f worker
```

Open [the dashboard](http://127.0.0.1:8080/deals). The Rules page saves to `config/watchlist.yaml` and queues open listings for rescoring. In native mode, the default is `watchlist.yaml` in the working directory. Use `DH_RULES` and `DH_DB` to select other paths when running the app and worker directly.

- Set `NTFY_URL` to the full topic URL. To use the Compose ntfy service, set a topic such as `http://ntfy/spokane-<private-topic>` and run `docker compose --profile notifications up -d --build`. Enter the host's ntfy address and the same topic on your phone. Configure `DISCORD_WEBHOOK` for fallback.
- For the blueprint's shadow run, set `DH_SHADOW=1` and `SHADOW_NTFY_URL` to your muted topic. The alert history includes queued and delivered attempts.
- Enable the actual CPU sentence model with `DH_INSTALL_EMBEDDINGS=1` and `DH_EMBEDDING_MODEL=BAAI/bge-small-en-v1.5` before building. For a native install, use `uv sync --extra embeddings` and set `DH_EMBEDDING_MODEL`. The default uses local title vectors and RapidFuzz with no model download.
- The original Keepa adapter is optional. To use an existing subscription, enable `sources.keepa`, set `KEEPA_KEY`, and run `docker compose exec worker dh categories resolve` to cache category nodes.

## Amazon and Walmart data

Logimu Solo is $19/month for 25,000 credits. The worker reserves up to 600 credits per rolling day and 20,000 per rolling 31 days across both retailers, including lookups for exact local product identifiers. It conservatively counts every attempted request against the cap. This limit applies to this SQLite database, so give each deployment a separate key and account for any other use of the same plan. [Pricing](https://www.logimu.com/pricing-plans/) · [API reference](https://api.logimu.com/docs/reference)

Amazon combines Today's Deals and rotating watchlist searches with live used, refurbished, and new offers. For valuation it uses medians of observed daily new-condition Buy Box prices in the 90- and 180-day windows when enough data exists. Walmart searches for markdown candidates, then checks current price and stock at a store within 15 miles of `sources.walmart.postal_code`. Retailer strikethrough prices help discover candidates. Alerts use observed history or an exact match to a separately priced product. Store-specific verification depends on the provider's experimental ZIP lookup. Confirm pickup availability on the listing before traveling.

### Monitor permitted Walmart product URLs

The Walmart source also supports direct checks of a fixed list of product links, with no data-provider key. In the active watchlist add a `product_pages` block to the existing `sources.walmart` block. This selects the URL monitor for Walmart. Amazon can keep using Logimu.

```yaml
sources:
  walmart:
    enabled: true
    product_pages:
      main_store_id: "2539"
      nearby_store_ids: ["5883"]
      products:
        - https://www.walmart.com/ip/123456789
      cache_hours: 12
      poll_pages: true
```

Replace the placeholders with the authorized product URLs and the store number shown for your preferred Walmart pickup store. The example uses Walmart's Broadway and Sprague Spokane Valley stores. The worker can't see the preferred store in your Walmart account. The store numbers on Walmart's **Change store** list can be used to configure nearby stores. If the permission applies to one marketplace seller, add an item-to-seller mapping such as `seller_ids: {"123456789": "seller-id"}` and use the plain product URL. [Broadway store](https://www.walmart.com/store/2539-spokane-valley-wa) · [Sprague store](https://www.walmart.com/store/5883-spokane-valley-wa)

The worker checks one due product by default every five minutes, reuses each result for 12 hours, spaces requests at least one minute apart, and pauses on a block or rate limit. Use `dh walmart scrape URL` for a single configured link or `dh walmart history` to inspect the timestamp, source URL, store, title, price, pickup availability, and fetch outcome. A product page must explicitly identify the store. Pickup availability can be recorded with an empty price if Walmart does not show a price for that store.

Ordinary product page requests were redirected to a block page in our live check. Walmart's public product URL has no verified way to select an exact pickup store. For an account's preferred store or a nearby store, open the product in your regular browser, select the store using Walmart's pickup controls, reload the product, then save it as HTML. Import the saved page locally. Repeat for each store you want to observe.

```sh
uv run dh walmart import-page product.html --url https://www.walmart.com/ip/123456789 --store 2539
uv run dh walmart history --limit 10
```

Set `poll_pages: false` if you only want to import saved pages. The importer makes no retailer requests, stores normalized observations and discards the HTML. It rejects any store or item outside the configured scope. It takes the file modification time as the capture timestamp unless you pass `--observed-at` in UTC.

## BuyWander Spokane

Selecting Spokane on the public site redirects to sign-in. The adapter uses an owner-approved HTTPS feed. Set `BUYWANDER_FEED_URL` and an optional `BUYWANDER_FEED_TOKEN`, then set `sources.buywander.enabled: true` in the active watchlist. The feed should be scoped to Spokane or Spokane Valley. A matching `location` name on each listing is supported. Set `BUYWANDER_DETAIL_URL` to an approved same-origin endpoint if the feed supports looking up a single listing by `id`. [BuyWander Spokane](https://spokane.buywander.com/)

```json
{
  "listings": [
    {
      "id": "12345",
      "title": "Samsung 990 PRO 2TB NVMe SSD",
      "url": "https://buywander.com/auctions",
      "location": "Spokane Valley",
      "sale_format": "auction",
      "status": "active",
      "condition": "open_box",
      "price_cents": 3000,
      "end_at": "2026-12-18T21:00:00Z",
      "premium_bps": 1500,
      "bid_increment_cents": 100
    }
  ]
}
```

An optional same-origin `next` link provides pagination. The detail route may return a single `listing` object or the same `listings` envelope. Use a current `end_at` after each extension and the actual per-lot `premium_bps` if available. The default 15% BuyWander premium is an estimate from the blueprint. Verify connectivity with `docker compose exec worker dh canary buywander` or inspect the approved catalog shape with `docker compose exec worker dh discover buywander`.

## Maintenance

Run these commands with `docker compose exec worker` in front of `dh` on the home server, or with `uv run` in a native checkout.

| Command | Purpose |
| --- | --- |
| `dh db init` | Initialize SQLite and load the active watchlist |
| `dh rules validate` and `dh rules dry-run` | Check YAML and show current matches |
| `dh score LISTING_ID --explain` | Show the score, costs, thresholds, and bid ceiling |
| `dh match LISTING_ID` | Show identity evidence and alternate products |
| `dh tokens` | View the latest Keepa balance and 24-hour spending |
| `dh canary SOURCE` | Make a read-only source connectivity and parser check |
| `dh replay DEAD_ID` | Requeue a failed fetch, parse, score, or delivery |
| `dh db backup PATH` | Write and integrity-check a SQLite snapshot |
| `dh db restore SNAPSHOT NEW_PATH` | Create and verify a database from a snapshot |

Nightly snapshots go to `data/backups/`. Test a restore to a new path before switching the worker and app to it. Collector health, token spending, and replay controls are available in the dashboard and `/api/health`.

## Verification

```sh
uv run --locked pytest -q
uv run --locked ruff check dealhunter tests
docker compose config --quiet
```

The tests exercise the blueprint's three worked examples, identifier and variant vetoes, source payload fixtures, the browser routes, and the durable worker pipeline. Live acceptance uses your credentials, actual Spokane feed, and muted topic. The blueprint defines the 72-hour run and sampled-match criteria. Alert keys deduplicate queue entries. ntfy updates retried messages under the same sequence ID. If a delivery succeeds remotely and the worker stops before recording it, a Discord retry can produce a second message.
