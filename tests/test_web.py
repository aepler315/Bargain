import json
import re
from time import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

WATCHLIST = "version: 1\ncategories:\n  ssd:\n    include_keywords: [ssd]\n"


def client_for(tmp_path, password="", read_only=False):
    from dealhunter.web import create_app

    rules_path = tmp_path / "watchlist.yaml"
    rules_path.write_text(WATCHLIST, encoding="utf-8")
    settings = SimpleNamespace(
        db_path=tmp_path / "dealhunter.db",
        rules_path=rules_path,
        dashboard_password=password,
        demo=False,
        read_only=read_only,
    )
    return TestClient(create_app(settings))


def test_read_only_deployment_blocks_mutations(tmp_path):
    with client_for(tmp_path, read_only=True) as client:
        assert client.get("/deals").status_code == 200
        for route in ("/rules", "/purchases", "/review/1", "/health/replay/1"):
            assert client.post(route).status_code == 405


def test_dashboard_routes_and_htmx_fragment(tmp_path):
    with client_for(tmp_path) as client:
        assert client.get("/", follow_redirects=False).headers["location"] == "/deals"
        for path in ("deals", "auctions", "review", "rules", "health", "alerts", "purchases"):
            response = client.get(f"/{path}")
            assert response.status_code == 200, response.text
            assert '<main id="main-content">' in response.text

        fragment = client.get("/deals?q=nvme", headers={"HX-Request": "true"})
        assert fragment.status_code == 200
        assert 'id="deal-results"' in fragment.text
        assert "<!doctype html>" not in fragment.text
        assert "HX-Request" in fragment.headers["Vary"]


def test_dashboard_basic_auth_and_csrf(tmp_path):
    with client_for(tmp_path, password="secret") as client:
        assert client.get("/api/health").status_code == 401
        assert client.get("/api/health", auth=("dealhunter", "no")).status_code == 401
        auth = ("dealhunter", "secret")
        response = client.get("/api/health", auth=auth)
        assert response.status_code == 200
        assert "sources" in response.json()

        assert client.post("/rules", data={"yaml": "["}, auth=auth).status_code == 403
        form = client.get("/rules", auth=auth)
        csrf_token = re.search(r'name="csrf" value="([a-f0-9]+)"', form.text)[1]
        payload = {"csrf": csrf_token, "yaml": "[", "action": "validate"}
        response = client.post("/rules", data=payload, auth=auth)
        assert response.status_code == 422
        assert "Rules need attention" in response.text
        assert (tmp_path / "watchlist.yaml").read_text(encoding="utf-8") == WATCHLIST

        response = client.post(
            "/rules", data=payload, auth=auth, headers={"Origin": "https://example.org"}
        )
        assert response.status_code == 403


def seed_deals(db_path):
    from dealhunter.db import connect

    now = int(time())
    with connect(db_path) as conn:
        rule_id = conn.execute("SELECT rule_id FROM watchlist_rules WHERE rule_key='ssd'").fetchone()[0]
        product_id = conn.execute("""
            INSERT INTO canonical_products(title,category,baseline_90d_cents,baseline_180d_cents,
              baseline_source,baseline_confidence,baseline_updated_at)
            VALUES ('Samsung SSD 2TB','ssd',18500,19900,'keepa',1,?) RETURNING product_id
        """, (now,)).fetchone()[0]
        ids = []
        for source, title, price, landed, sale, url in (
            ('bargain_reboot', 'Samsung SSD 2TB <s>', 4200, 4582, 'fixed', 'https://example.com/offer'),
            ('voltage', 'Samsung SSD 2TB auction', 5000, 5886, 'auction', 'javascript:alert(1)'),
        ):
            end = now + 600 if sale == 'auction' else None
            listing_id = conn.execute("""
                INSERT INTO listings_and_lots(source_id,external_id,url,title_raw,sale_format,
                  condition_grade,product_id,current_price_cents,category,auction_end_at,match_confidence)
                VALUES (?,'example',?,?,?,'like_new',?,?,'ssd',?,1) RETURNING listing_id
            """, (source, url, title, sale, product_id, price, end)).fetchone()[0]
            conn.execute("""
                INSERT INTO listing_scores(listing_id,rule_id,qualified,landed_cents,adjusted_cents,
                  baseline_cents,effective_baseline_cents,discount_bps,savings_cents,max_bid_cents,score,scored_at,details_json)
                VALUES (?,?,1,?,?,18500,18500,6450,11933,6000,3.4,?,?)
            """, (listing_id, rule_id, landed, landed + 700, now, json.dumps({
                "cost_breakdown": {"tax_cents": landed - price},
            })))
            ids.append(listing_id)
    return ids


def test_deals_group_alternatives_and_filter_results(tmp_path):
    with client_for(tmp_path) as client:
        seed_deals(client.app.state.settings.db_path)
        deals = client.get("/deals")
        assert deals.status_code == 200
        assert "Samsung SSD 2TB &lt;s&gt;" in deals.text
        assert "1 more offer" in deals.text
        assert "Samsung SSD 2TB auction" not in deals.text
        assert "$3.82 tax" in deals.text
        filtered = client.get("/deals?source=voltage", headers={"HX-Request": "true"})
        assert "Samsung SSD 2TB auction" in filtered.text
        assert "javascript:alert(1)" not in filtered.text

        auctions = client.get("/auctions")
        assert auctions.status_code == 200
        assert "Samsung SSD 2TB auction" in auctions.text
        assert "$10.00 headroom" in auctions.text


def test_purchase_form_compares_invoice_with_stored_cost(tmp_path):
    with client_for(tmp_path) as client:
        listing_id, _ = seed_deals(client.app.state.settings.db_path)
        page = client.get(f"/purchases?listing={listing_id}")
        assert f'value="{listing_id}" selected' in page.text
        csrf_token = re.search(r'name="csrf" value="([a-f0-9]+)"', page.text)[1]
        recorded = client.post("/purchases", data={
            "csrf": csrf_token, "listing_id": listing_id, "invoice": "46.50", "outcome": "working",
        })
        assert recorded.status_code == 200
        assert "$45.82" in recorded.text
        assert "$46.50" in recorded.text
        assert "Over 1% difference" in recorded.text
