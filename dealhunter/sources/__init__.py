from __future__ import annotations

from urllib.parse import urlsplit

from dealhunter.models import Listing, RawEvent

from .bestbuy import BestBuyCollector, parse_bestbuy
from .buywander import BuyWanderCollector, parse_buywander
from .common import SourceError
from .keepa import KeepaCollector, parse_keepa
from .local import BargainCollector, VoltageCollector, parse_bargain, parse_voltage
from .logimu import LogimuCollector, parse_logimu
from .walmart_pages import MIN_REQUEST_SECONDS, WalmartPageCollector


PARSERS = {
    "amazon": parse_logimu,
    "walmart": parse_logimu,
    "keepa": parse_keepa,
    "bestbuy": parse_bestbuy,
    "voltage": parse_voltage,
    "bargain_reboot": parse_bargain,
    "buywander": parse_buywander,
}


def parse(event: RawEvent) -> list[Listing]:
    try:
        parser = PARSERS[event.source_id]
    except KeyError:
        raise SourceError("parse_error", f"Unknown source: {event.source_id}") from None
    return parser(event)


def _category_ids(settings, source_id, source):
    result = getattr(source, "category_ids", ()) or getattr(settings, f"{source_id}_category_ids", ()) or ()
    return result.split(",") if isinstance(result, str) else result


def _base_url(value, default):
    return str(value) if value else default


def _secret(value):
    return value.get_secret_value() if hasattr(value, "get_secret_value") else value


def make_collectors(settings):
    result = {}
    for source_id, cfg in settings.sources.items():
        if not cfg.enabled:
            continue
        options = {
            "min_interval_s": cfg.min_interval_s,
            "user_agent": getattr(settings, "user_agent", "SpokaneDealHunter/0.1"),
        }
        if source_id == "keepa" and (key := _secret(settings.keepa_api_key)):
            result[source_id] = KeepaCollector(
                key, category_ids=_category_ids(settings, source_id, cfg), **options,
            )
        elif source_id == "walmart" and cfg.product_pages is not None:
            if cfg.product_pages.poll_pages:
                options["min_interval_s"] = max(MIN_REQUEST_SECONDS, cfg.min_interval_s)
                result[source_id] = WalmartPageCollector(cfg, settings, **options)
        elif source_id in {"amazon", "walmart"} and getattr(settings, "logimu_api_key", ""):
            result[source_id] = LogimuCollector(source_id, cfg, settings, **options)
        elif source_id == "bestbuy" and (key := _secret(settings.bestbuy_api_key)):
            options["min_interval_s"] = max(0.5, cfg.min_interval_s)
            result[source_id] = BestBuyCollector(
                key, category_ids=_category_ids(settings, source_id, cfg), **options,
            )
        elif source_id == "voltage":
            url = _base_url(cfg.url, "https://voltagebids.com/Events")
            if urlsplit(url).path in ("", "/"):
                url = url.rstrip("/") + "/Events"
            result[source_id] = VoltageCollector(url, **options)
        elif source_id == "bargain_reboot":
            url = _base_url(cfg.url, "https://www.bargainreboot.com/")
            result[source_id] = BargainCollector(url, **options)
        elif source_id == "buywander" and settings.buywander_feed_url:
            options["min_interval_s"] = max(3.0, cfg.min_interval_s)
            result[source_id] = BuyWanderCollector(
                str(settings.buywander_feed_url),
                feed_token=_secret(settings.buywander_feed_token),
                detail_url=getattr(settings, "buywander_detail_url", None), **options,
            )
    return result


__all__ = ["SourceError", "make_collectors", "parse"]
