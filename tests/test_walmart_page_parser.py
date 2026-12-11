import json

import pytest

from dealhunter.sources.common import SourceError
from dealhunter.sources.walmart_product_page import parse_product_page


def html(product):
    data = {"props": {"pageProps": {"initialData": {"data": {"product": product}}}}}
    return f'<html><script nonce="example" id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></html>'


@pytest.fixture
def product():
    return {
        "id": "VARIANT_1",
        "displayVariantProductId": "VARIANT_1",
        "usItemId": "123456789",
        "name": "Electric Appliance",
        "brand": "Example",
        "sellerId": "SELLER1",
        "catalogSellerId": 1234,
        "sellerDisplayName": "Example Store",
        "offerId": "OFFER1",
        "selectedOfferId": "OFFER1",
        "priceInfo": {"currentPrice": {"price": 159.99, "currencyUnit": "USD"}},
        "availabilityStatus": "IN_STOCK",
        "fulfillmentOptions": [
            {"type": "SHIPPING", "selected": False, "availabilityStatus": "IN_STOCK"},
            {"type": "PICKUP", "selected": True, "availabilityStatus": "OUT_OF_STOCK"},
        ],
        "location": {"storeIds": ["2539"], "pickupLocation": {"storeId": "2539"}, "intent": "PICKUP"},
    }


def test_selected_store_uses_pickup_status_not_shipping_status(product):
    record, = parse_product_page(html(product), "123456789", {"2539", "5883"})
    assert record["store_id"] == "2539"
    assert record["price_cents"] == 15999
    assert record["title"] == "Electric Appliance"
    assert record["availability"] == "unavailable"
    assert record["store_proof"] == "selected_pickup"
    assert record["seller_id"] == "SELLER1"


def test_shipping_price_is_never_used_as_a_pickup_price(product):
    product["location"]["intent"] = "SHIPPING"
    product["fulfillmentOptions"][0]["selected"] = True
    product["fulfillmentOptions"][1].update(selected=False, availabilityStatus="IN_STOCK")
    assert parse_product_page(html(product), "123456789", {"2539"}) == []

    product["fulfillmentOptions"][1]["storeId"] = "2539"
    record, = parse_product_page(html(product), "123456789", {"2539"})
    assert record["availability"] == "available"
    assert record["price_cents"] is None


def test_preferred_pickup_intent_does_not_override_unselected_pickup(product):
    product["fulfillmentOptions"][1].update(selected=False, storeId="2539")
    record, = parse_product_page(html(product), "123456789", {"2539"})
    assert record["availability"] == "unavailable"
    assert record["price_cents"] is None


def test_each_store_requires_its_own_explicit_price(product):
    product["location"]["intent"] = "SHIPPING"
    product["fulfillmentOptions"] = [
        {"type": "PICKUP", "storeId": 2539, "availabilityStatus": "IN_STOCK",
         "currentPrice": {"price": 169.99, "currencyUnit": "USD"}},
        {"type": "PICKUP", "storeId": 5883, "availabilityStatus": "IN_STOCK",
         "currentPrice": {"price": 149.99, "currencyUnit": "USD"}},
        {"type": "PICKUP", "storeId": 4394, "availabilityStatus": "IN_STOCK",
         "speedDetails": {"fulfillmentPrice": 0}},
    ]
    records = parse_product_page(html(product), "123456789", {"2539", "5883", "4394"})
    assert {record["store_id"]: record["price_cents"] for record in records} == {
        "2539": 16999, "5883": 14999, "4394": None,
    }
    assert all(record["availability"] == "available" for record in records)


def test_store_context_conflict_exits_without_sighting(product):
    product["location"]["pickupLocation"]["storeId"] = "5883"
    assert parse_product_page(html(product), "123456789", {"2539", "5883"}) == []


def test_unscoped_pickup_row_cannot_override_a_different_pickup_detail_store(product):
    product["pickupOption"] = {"storeId": "5883", "availabilityStatus": "IN_STOCK"}
    assert parse_product_page(html(product), "123456789", {"2539", "5883"}) == []


def test_explicit_and_selected_availability_conflict_exits_without_sighting(product):
    product["fulfillmentOptions"].append({
        "type": "PICKUP", "storeId": "2539", "availabilityStatus": "IN_STOCK",
        "currentPrice": {"price": 155.99, "currencyUnit": "USD"},
    })
    assert parse_product_page(html(product), "123456789", {"2539"}) == []


def test_unrelated_store_and_mismatched_seller_are_not_watched(product):
    assert parse_product_page(html(product), "123456789", {"5883"}) == []
    assert parse_product_page(html(product), "123456789", {"2539"}, seller_id="OTHER") == []
    assert parse_product_page(html(product), "123456789", {"2539"}, seller_id="1234")


@pytest.mark.parametrize("change", [{"usItemId": "999"}, {"displayVariantProductId": "OTHER"},
                                    {"selectedOfferId": "OTHER"}])
def test_product_or_offer_identity_conflicts_are_rejected(product, change):
    product.update(change)
    with pytest.raises(SourceError, match="identity") as failure:
        parse_product_page(html(product), "123456789", {"2539"})
    assert failure.value.error_class == "parse_error"


def test_unknown_pickup_status_and_missing_store_price_remain_unknown(product):
    product["fulfillmentOptions"][1]["availabilityStatus"] = "NEW_ENUM"
    record, = parse_product_page(html(product), "123456789", {"2539"})
    assert record["availability"] == "unknown"
    product["priceInfo"]["currentPrice"]["currencyUnit"] = "CAD"
    assert parse_product_page(html(product), "123456789", {"2539"}) == []


def test_robot_page_and_missing_details_are_classified():
    for markup, expected in [("<title>Robot or human?</title>", "bot_challenge"),
                             ('<script id="__NEXT_DATA__">{bad json}</script>', "parse_error"),
                             ("<h1>Generic seller page</h1>", "parse_error")]:
        with pytest.raises(SourceError) as failure:
            parse_product_page(markup, "123456789", {"2539"})
        assert failure.value.error_class == expected
