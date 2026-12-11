import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from dealhunter.cli import app
from dealhunter.config import Settings, SourceSettings, WalmartPageSettings
from dealhunter.db import connect, initialize
from dealhunter.sources.common import SourceError
from dealhunter.sources.walmart_pages import WalmartPageCollector, product_url


URL = "https://www.walmart.com/ip/123456789"
OTHER_URL = "https://www.walmart.com/ip/123456788"


def product_html():
    product = {
        "usItemId": "123456789", "name": "Sample countertop appliance", "conditionType": "NEW",
        "location": {"intent": "PICKUP", "storeIds": ["2539"]},
        "priceInfo": {"currentPrice": {"price": 84.99, "currencyUnit": "USD"}},
        "fulfillmentOptions": [{"type": "PICKUP", "selected": True, "availabilityStatus": "IN_STOCK"}],
    }
    data = {"props": {"pageProps": {"initialData": {"data": {"product": product}}}}}
    return '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(data) + "</script>"


def test_url_scope_and_normalization():
    assert product_url("https://walmart.com/ip/Appliance/123456789?tracking=discard")[0] == URL
    for value in (
        "https://www.walmart.com.example/ip/123456789", "http://www.walmart.com/ip/123456789",
        "https://u:p@www.walmart.com/ip/123456789", "https://www.walmart.com/browse/123456789",
        "https://www.walmart.com/ip/123456789?selectedSellerId=123",
    ):
        with pytest.raises(ValueError):
            product_url(value)


def test_cached_result_keeps_original_store_timestamp(tmp_path):
    settings = Settings(db_path=tmp_path / "db.sqlite")
    initialize(settings.db_path)
    config = SourceSettings(product_pages=WalmartPageSettings(
        main_store_id="2539", nearby_store_ids=["5883"], products=[URL, OTHER_URL]
    ))
    paths = []

    def responder(request):
        paths.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /")
        return httpx.Response(200, text=product_html())

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as client:
            collector = WalmartPageCollector(config, settings, min_interval_s=0, user_agent="Test", client=client)
            observed = await collector.probe(URL)
            cached = await collector.probe(URL)
            other = await collector.probe(OTHER_URL)
            assert observed["observations"] == cached["observations"]
            assert cached["cached"] and cached["fetched_at"] == observed["fetched_at"]
            assert other["outcome"] == "request_spacing"
            assert observed["observations"][0]["price_cents"] == 8499
            assert observed["observations"][0]["store_id"] == "2539"

    asyncio.run(run())
    assert paths == ["/robots.txt", "/ip/123456789"]
    with connect(settings.db_path) as db:
        assert db.execute("SELECT count(*) FROM walmart_page_fetches").fetchone()[0] == 1


def test_block_redirect_is_logged_and_stops_next_product(tmp_path):
    settings = Settings(db_path=tmp_path / "db.sqlite")
    initialize(settings.db_path)
    config = SourceSettings(product_pages=WalmartPageSettings(main_store_id="2539", products=[URL, OTHER_URL]))
    paths = []

    def responder(request):
        paths.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /")
        return httpx.Response(307, headers={"Location": "/blocked"})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(responder)) as client:
            collector = WalmartPageCollector(config, settings, min_interval_s=0, user_agent="Test", client=client)
            with pytest.raises(SourceError) as blocked:
                await collector.probe(URL)
            assert blocked.value.error_class == "bot_challenge"
            with pytest.raises(SourceError, match="paused"):
                await collector.probe(OTHER_URL)

    asyncio.run(run())
    assert paths == ["/robots.txt", "/ip/123456789"]
    with connect(settings.db_path) as db:
        row = db.execute("SELECT * FROM walmart_page_fetches").fetchone()
        assert row["outcome"] == "bot_challenge" and row["http_status"] == 307
        assert row["retry_at"] > row["fetched_at"]


def test_cli_import_validates_store_and_preserves_observation_source(tmp_path, monkeypatch):
    settings_path = tmp_path / "rules.yaml"
    settings_path.write_text(f"""
version: 1
categories:
  tools: {{}}
sources:
  walmart:
    enabled: true
    product_pages:
      main_store_id: "2539"
      nearby_store_ids: ["5883"]
      products: [{URL!r}]
      poll_pages: false
""", encoding="utf-8")
    db_path = tmp_path / "price.db"
    monkeypatch.setenv("DH_RULES", str(settings_path))
    monkeypatch.setenv("DH_DB", str(db_path))
    html_file = tmp_path / "page.html"
    html_file.write_text(product_html(), encoding="utf-8")
    runner = CliRunner()
    base = ["walmart", "import-page", str(html_file), "--url", URL, "--store"]
    wrong = runner.invoke(app, [*base, "5883"])
    assert wrong.exit_code == 0, wrong.output
    assert json.loads(wrong.output)["observations"] == []
    correct = runner.invoke(app, [*base, "2539"])
    assert correct.exit_code == 0, correct.output
    observed, = json.loads(correct.output)["observations"]
    assert observed["observed_at"] == int(html_file.stat().st_mtime)
    assert observed["source"] == "walmart_saved_page"
    assert observed["title"] == "Sample countertop appliance"
    with connect(db_path) as db:
        raw = json.loads(db.execute("SELECT payload_json FROM raw_events").fetchone()[0])
        assert raw["listings"][0]["external_id"] == "123456789:store:2539"
    history = runner.invoke(app, ["walmart", "history", "--url", URL])
    assert history.exit_code == 0, history.output
    assert len(json.loads(history.output)) == 2
    from dealhunter.web import create_app

    with TestClient(create_app(Settings(db_path=db_path, rules_path=settings_path))) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert "Sample countertop appliance" in health.text
        assert "$84.99" in health.text
