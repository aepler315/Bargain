"""Extract store-scoped pickup observations from Walmart product HTML."""

import json
import re

from selectolax.lexbor import LexborHTMLParser

from .common import SourceError, condition, integer, money, safe_url


PICKUP_TYPES = {"PICKUP", "IN_STORE_PICKUP"}
AVAILABLE = {"AVAILABLE", "IN_STOCK", "LIMITED_STOCK", "LOW_STOCK"}
UNAVAILABLE = {"NOT_AVAILABLE", "OUT_OF_STOCK", "UNAVAILABLE"}
USD_DISPLAY = re.compile(r"\$(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]{2})?")


def _object(value):
    return value if isinstance(value, dict) else {}


def _text(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def _store_id(value):
    number = integer(value)
    return str(number) if number is not None and number > 0 else None


def _price(fields):
    current = _object(_object(fields.get("priceInfo")).get("currentPrice") or fields.get("currentPrice"))
    currency = current.get("currencyUnit") or current.get("currencyCode")
    formatted = _text(current.get("priceString"))
    if currency != "USD" and (currency or not formatted or not USD_DISPLAY.fullmatch(formatted)):
        return None
    amount = money(current.get("price") if current.get("price") is not None else formatted)
    return amount if amount and amount > 0 else None


def _product(html):
    document = LexborHTMLParser(html)
    title = document.css_first("title")
    if title and re.search(r"robot or human|access denied|just a moment|security check", title.text(), re.I):
        raise SourceError("bot_challenge", "Walmart returned an access challenge")
    scripts = document.css("script#__NEXT_DATA__")
    if len(scripts) != 1:
        raise SourceError("parse_error", "Walmart product page has no unique embedded product data")
    try:
        parsed = json.loads(scripts[0].text())
        product = parsed["props"]["pageProps"]["initialData"]["data"]["product"]
    except (ValueError, KeyError, TypeError):
        raise SourceError("parse_error", "Walmart product data is missing or malformed") from None
    if not isinstance(product, dict):
        raise SourceError("parse_error", "Walmart product record is missing")
    return product


def _selected_store(location):
    store = _store_id(_object(location.get("pickupLocation")).get("storeId"))
    ids = location.get("storeIds")
    normal = {_store_id(value) for value in ids} if isinstance(ids, list) else set()
    if normal:
        if len(normal) != 1 or None in normal or (store and store not in normal):
            return None
        return next(iter(normal))
    return store


def _availability(value):
    value = _object(value).get("value") if isinstance(value, dict) else value
    if isinstance(value, str):
        if value in AVAILABLE:
            return "available"
        if value in UNAVAILABLE:
            return "unavailable"
    return "unknown"


def _merge_observations(current, new):
    if not current:
        return new
    known = {current["availability"], new["availability"]} - {"unknown"}
    if len(known) > 1:
        return None
    strength = {"pickup_option": 2, "selected_pickup": 1, "pickup_availability": 0}
    first = strength[current["store_proof"]]
    second = strength[new["store_proof"]]
    if first == second and current["price_cents"] != new["price_cents"]:
        return None
    preferred = new if second > first else current
    return {**preferred, "availability": next(iter(known), "unknown"),
            "store_name": preferred["store_name"] or current["store_name"] or new["store_name"]}


def parse_product_page(html: str, item_id: str, allowed_store_ids: set[str], *,
                       seller_id: str | None = None) -> list[dict]:
    """Return one observation per store with identity, price, and pickup evidence."""
    product = _product(html)
    if str(product.get("usItemId")) != str(item_id):
        raise SourceError("parse_error", "Walmart product identity differs from the requested URL")
    for key, selected in (("id", "displayVariantProductId"), ("offerId", "selectedOfferId")):
        if product.get(key) and product.get(selected) and product[key] != product[selected]:
            raise SourceError("parse_error", "Walmart variant or offer identity is inconsistent")
    title = _text(product.get("name"))
    if not title:
        raise SourceError("parse_error", "Walmart product title is missing")
    seller = _text(product.get("sellerDisplayName")) or _text(product.get("sellerName"))
    observed_seller = _text(product.get("sellerId"))
    catalog_seller = product.get("catalogSellerId")
    seller_ids = {observed_seller, str(catalog_seller) if catalog_seller is not None else None}
    if seller_id is not None and str(seller_id) not in seller_ids:
        return []

    location = _object(product.get("location"))
    selected_store = _selected_store(location)
    rows = product.get("fulfillmentOptions")
    options = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    pickup_options = [option for option in options if _text(option.get("type")) in PICKUP_TYPES]
    pickup_detail = _object(product.get("pickupOption"))
    detail_store = _store_id(pickup_detail.get("storeId"))
    if not pickup_options and pickup_detail:
        pickup_options = [pickup_detail]
    other_selected = any(_text(option.get("type")) not in PICKUP_TYPES and option.get("selected") is True
                         for option in options)
    pickup_intent = _text(location.get("intent"))
    default_price = _price(product)
    image = _object(product.get("imageInfo")).get("thumbnailUrl") or product.get("image")
    metadata = {
        "item_id": str(item_id), "title": title, "seller": seller,
        "seller_id": observed_seller or (str(catalog_seller) if catalog_seller is not None else None),
        "offer_id": _text(product.get("offerId")), "image_url": safe_url(image),
        "gtin": _text(product.get("gtin")) or _text(product.get("upc")), "brand": _text(product.get("brand")),
        "mpn": _text(product.get("manufacturerProductId")) or _text(product.get("model")),
        "condition": condition(product.get("conditionType") or product.get("gradingLabel")),
    }

    observations = {}
    conflicts = set()
    for option in pickup_options:
        if option.get("offerId") and option.get("offerId") != product.get("offerId"):
            continue
        explicit_store = _store_id(option.get("storeId"))
        own_price = _price(option)
        store = explicit_store or selected_store
        if store not in allowed_store_ids:
            continue
        if not explicit_store and detail_store and detail_store != store:
            continue
        applicable = (store == selected_store and not other_selected and option.get("selected") is not False and (
            pickup_intent in PICKUP_TYPES or (not pickup_intent and option.get("selected") is True)
        ))
        state = _availability(option.get("availabilityStatus"))
        store_name = _text(option.get("storeName")) or _text(option.get("locationText"))
        if detail_store == store:
            detail_state = _availability(pickup_detail.get("availabilityStatus"))
            if state == "unknown":
                state = detail_state
            elif detail_state != "unknown" and detail_state != state:
                conflicts.add(store)
            store_name = store_name or _text(pickup_detail.get("storeName"))
        if explicit_store and own_price:
            proof, price = "pickup_option", own_price
        elif applicable and default_price:
            proof, price = "selected_pickup", default_price
        elif (explicit_store or applicable) and state != "unknown":
            proof, price = "pickup_availability", None
        else:
            continue
        observation = {**metadata, "store_id": store, "store_name": store_name, "price_cents": price,
                       "availability": state, "store_proof": proof}
        merged = _merge_observations(observations.get(store), observation)
        if merged is None:
            conflicts.add(store)
        else:
            observations[store] = merged
    return [row for store, row in observations.items() if store not in conflicts]
