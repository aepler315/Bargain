from dataclasses import dataclass, field
from time import time
from typing import Any


@dataclass(slots=True)
class RawEvent:
    source_id: str
    payload: dict[str, Any]
    fetched_at: int = field(default_factory=lambda: int(time()))


@dataclass(slots=True)
class Listing:
    source_id: str
    external_id: str
    url: str
    title: str
    price_cents: int
    description: str = ""
    sale_format: str = "fixed"
    condition: str = "unknown"
    category: str = ""
    asin: str | None = None
    gtin: str | None = None
    sku: str | None = None
    brand: str | None = None
    mpn: str | None = None
    attrs: dict = field(default_factory=dict)
    bid_count: int | None = None
    premium_bps: int | None = None
    claimed_retail_cents: int | None = None
    end_at: int | None = None
    status: str = "active"
    image_url: str | None = None
    event_id: str | None = None
    fall_step_cents: int | None = None
    fall_interval_s: int | None = None
    baseline_90d_cents: int | None = None
    baseline_180d_cents: int | None = None
    avg_30d_cents: int | None = None
    current_new_cents: int | None = None
    baseline_source: str | None = None
    baseline_confidence: float | None = None
    baseline_updated_at: int | None = None
    verified_at: int | None = None
    shipping_cents: int | None = None
    bid_increment_cents: int | None = None
