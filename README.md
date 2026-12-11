# Spokane Deal Hunter

Track Spokane liquidation auctions, Amazon Resale, and Best Buy open-box deals from one dashboard. A Python worker collects listings and scores them against market prices. The FastAPI app shows cost breakdowns, auction ceilings, product match reviews, watchlist rules, collector health, alerts, and purchase reconciliation. Both services share a SQLite database.

## Run the sample on Windows

```powershell
uv sync --python 3.12
$env:DH_DEMO = "1"
uv run uvicorn dealhunter.web:app --host 127.0.0.1 --port 8765
```

Open [the sample dashboard](http://127.0.0.1:8765/deals). The sample database is generated automatically at `data/demo.db`. The sample represents fictional prices and offers and makes no collector or notification requests.

## Run on a home server

The Render configuration serves a public, read-only sample on the free tier. Sample data is regenerated when the instance restarts. The home-server setup below runs the persistent database and collector worker.

Copy `.env.example` to `.env`. Set `KEEPA_KEY` and `BESTBUY_KEY` for their official APIs. `DH_PASSWORD` sets the dashboard password with `dealhunter` as the username. Compose publishes the dashboard on localhost by default. For remote access, put it behind a private HTTPS or Tailscale endpoint and set a dashboard password.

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
- Run `docker compose exec worker dh categories resolve` to cache Keepa category nodes. Set `KEEPA_CATEGORY_IDS` to reviewed Keepa root IDs if you want to restrict discovery. The six watchlist categories and their nested rules are in the YAML.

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
