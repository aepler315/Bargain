from importlib.resources import files
import os
from pathlib import Path
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
import yaml


SourceId = Literal["keepa", "amazon", "walmart", "bestbuy", "buywander", "bargain_reboot", "voltage"]
Condition = Literal[
    "new", "open_box", "refurbished", "like_new", "very_good", "good", "acceptable", "untested", "unknown"
]
Rate = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
Amount = Annotated[float, Field(ge=0, allow_inf_nan=False)]

SOURCE_META = {
    "keepa": ("Amazon · Keepa", "official_api", "https://api.keepa.com", 300, 0.5),
    "amazon": ("Amazon", "official_api", "https://api.logimu.com", 1800, 1.0),
    "walmart": ("Walmart", "official_api", "https://api.logimu.com", 14400, 1.0),
    "bestbuy": ("Best Buy", "official_api", "https://api.bestbuy.com", 900, 0.5),
    "buywander": ("BuyWander", "unofficial_json", "", 900, 3.0),
    "bargain_reboot": ("Bargain Reboot", "html", "https://www.bargainreboot.com", 600, 2.0),
    "voltage": ("Voltage Bids", "html", "https://voltagebids.com", 900, 2.0),
}


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Closing(StrictModel):
    offsets_min: list[Annotated[int, Field(ge=1, le=1440)]] = Field(
        default_factory=lambda: [30, 5], min_length=1
    )
    require_below_max_bid: bool = True
    refire_final_on_extension: bool = True

    @field_validator("offsets_min")
    @classmethod
    def distinct_descending(cls, offsets):
        return sorted(set(offsets), reverse=True)


class Thresholds(StrictModel):
    min_baseline_usd: Amount = 75
    min_discount: Rate = 0.50
    min_savings_usd: Amount = 40
    min_match_confidence: Rate = 0.86
    allow_unmatched: bool = False
    baseline_method: Literal["min_median_90_180", "median_90", "avg30"] = "min_median_90_180"
    allowed_conditions: list[Condition] = Field(
        default_factory=lambda: ["new", "open_box", "refurbished", "like_new", "very_good"]
    )
    closing_soon: Closing = Field(default_factory=Closing)


class Defaults(Thresholds):
    global_exclude_keywords: list[str] = Field(default_factory=list)


class Range(StrictModel):
    min: float | None = None
    max: float | None = None

    @model_validator(mode="after")
    def validate_bounds(self):
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("attribute minimum must be at or below its maximum")
        return self


class Selectors(Thresholds):
    include_keywords: list[str] = Field(default_factory=list)
    exclude_keywords: list[str] = Field(default_factory=list)
    include_brands: list[str] = Field(default_factory=list)
    exclude_brands: list[str] = Field(default_factory=list)
    exclude_models: list[str] = Field(default_factory=list)
    attr_constraints: dict[str, Range | list[str | int | float]] = Field(default_factory=dict)
    enabled: bool = True

    @field_validator("exclude_models")
    @classmethod
    def valid_patterns(cls, values):
        for value in values:
            try:
                re.compile(value)
            except re.error as exc:
                raise ValueError(f"invalid model expression {value!r}: {exc}") from exc
        return values


class Subrule(Selectors):
    key: str = Field(pattern=r"^[a-z0-9_-]+/[a-z0-9_-]+$")


class Category(Selectors):
    keepa_categories: list[str] = Field(default_factory=list)
    rules: list[Subrule] = Field(default_factory=list)


class Risk(StrictModel):
    p_defect: Rate
    recovery: Rate
    value_factor: Annotated[float, Field(gt=0, le=1, allow_inf_nan=False)]
    hassle_cents: Annotated[int, Field(ge=0)] = 0


StoreNumber = Annotated[str, Field(pattern=r"^[0-9]{1,8}$")]


class WalmartPageSettings(StrictModel):
    main_store_id: StoreNumber
    nearby_store_ids: list[StoreNumber] = Field(default_factory=list, max_length=20)
    products: list[str] = Field(min_length=1, max_length=200)
    cache_hours: Annotated[int, Field(ge=4, le=168)] = 12
    seller_ids: dict[str, str] = Field(default_factory=dict)
    poll_pages: bool = True

    @field_validator("products")
    @classmethod
    def valid_product_urls(cls, values):
        from .sources.walmart_pages import product_url

        return list(dict.fromkeys(product_url(value)[0] for value in values))

    @model_validator(mode="after")
    def validate_sellers(self):
        configured = {url.rsplit("/", 1)[-1] for url in self.products}
        if not self.seller_ids.keys() <= configured or any(
            not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value) for value in self.seller_ids.values()
        ):
            raise ValueError("seller_ids must map configured Walmart item IDs to seller identifiers")
        return self


class SourceSettings(Thresholds):
    enabled: bool = False
    tos_ack: bool = False
    tax_rate: Annotated[float, Field(ge=0, le=0.20)] = 0.091
    buyers_premium: Annotated[float, Field(ge=0, le=0.50)] = 0.0
    fee_taxable: bool = True
    fixed_fee_usd: Amount = 0
    delivery_fee_usd: Amount = 0
    free_delivery_over_usd: Amount | None = None
    shipping_usd: Amount = 0
    pickup_miles_round_trip: Amount = 0
    mileage_rate_usd: Amount = 0.70
    items_per_trip: Annotated[int, Field(ge=1)] = 1
    bid_increment_cents: Annotated[int, Field(ge=1)] = 100
    risk: dict[str, Risk] = Field(default_factory=dict)
    interval_s: Annotated[int, Field(ge=30)] = 900
    min_interval_s: Annotated[float, Field(ge=0.2)] = 0.5
    url: str = ""
    postal_code: str = "99216"
    search_terms: list[str] = Field(default_factory=list)
    offer_checks: Annotated[int, Field(ge=1, le=25)] = 6
    product_pages: WalmartPageSettings | None = None


class Watchlist(StrictModel):
    version: Literal[1]
    defaults: Defaults = Field(default_factory=Defaults)
    sources: dict[SourceId, SourceSettings] = Field(default_factory=dict)
    categories: dict[str, Category] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_rules(self):
        if any(config.product_pages is not None for source, config in self.sources.items() if source != "walmart"):
            raise ValueError("product_pages is only valid for the Walmart source")
        for key, category in self.categories.items():
            if not re.fullmatch(r"[a-z0-9_-]+", key):
                raise ValueError(f"invalid category key {key!r}")
            keys = [rule.key for rule in category.rules]
            if len(set(keys)) != len(keys) or any(not item.startswith(key + "/") for item in keys):
                raise ValueError(f"{key}: nested rule keys must be unique and begin with {key}/")
        return self


class Settings(BaseModel):
    db_path: Path = Path("data/dealhunter.db")
    rules_path: Path = Path("watchlist.yaml")
    backup_dir: Path = Path("data/backups")
    dashboard_password: str = Field(default="", repr=False)
    demo: bool = False
    read_only: bool = False
    shadow: bool = False
    keepa_api_key: str = Field(default="", repr=False)
    logimu_api_key: str = Field(default="", repr=False)
    logimu_credit_limit: Annotated[int, Field(ge=1, le=25000)] = 20000
    bestbuy_api_key: str = Field(default="", repr=False)
    buywander_feed_url: str = ""
    buywander_feed_token: str = Field(default="", repr=False)
    buywander_detail_url: str = ""
    ntfy_url: str = Field(default="", repr=False)
    ntfy_token: str = Field(default="", repr=False)
    discord_webhook: str = Field(default="", repr=False)
    shadow_ntfy_url: str = Field(default="", repr=False)
    user_agent: str = "SpokaneDealHunter/0.1"
    keepa_category_ids: list[int] = Field(default_factory=list)
    bestbuy_category_ids: list[str] = Field(default_factory=list)
    sources: dict[str, SourceSettings] = Field(default_factory=dict)


def read_watchlist_text(path: Path) -> str:
    if path.exists():
        return path.read_text(encoding="utf-8-sig")
    packaged = files("dealhunter").joinpath("default-watchlist.yaml")
    if packaged.is_file():
        return packaged.read_text(encoding="utf-8-sig")
    return Path(__file__).resolve().parent.parent.joinpath("watchlist.yaml").read_text(encoding="utf-8-sig")


def parse_watchlist(text: str) -> Watchlist:
    if len(text.encode()) > 256_000:
        raise ValueError("Watchlist exceeds 256 KB")
    try:
        return Watchlist.model_validate(yaml.safe_load(text))
    except yaml.YAMLError as exc:
        raise ValueError(str(exc)) from exc


def read_watchlist(path: Path) -> Watchlist:
    return parse_watchlist(read_watchlist_text(path))


def resolve_sources(watchlist: Watchlist) -> dict[str, SourceSettings]:
    sources = {}
    for source_id, (_, _, url, interval, minimum) in SOURCE_META.items():
        rule = watchlist.sources.get(source_id, SourceSettings())
        if rule.product_pages is not None:
            interval, minimum = 300, 60
        sources[source_id] = SourceSettings.model_validate(
            {"url": url, "interval_s": interval, "min_interval_s": minimum, **rule.model_dump(exclude_unset=True)}
        )
    return sources


def load_settings() -> Settings:
    env = os.environ
    demo = env.get("DH_DEMO", "").casefold() in {"1", "yes", "true"}
    rules_path = Path(env.get("DH_RULES", "watchlist.yaml"))
    return Settings(
        db_path=Path(env.get("DH_DB", "data/demo.db" if demo else "data/dealhunter.db")),
        rules_path=rules_path,
        backup_dir=Path(env.get("DH_BACKUPS", "data/demo-backups" if demo else "data/backups")),
        dashboard_password=env.get("DH_PASSWORD", ""),
        demo=demo,
        read_only=env.get("DH_READ_ONLY", "").casefold() in {"1", "yes", "true"},
        shadow=env.get("DH_SHADOW", "").casefold() in {"1", "yes", "true"},
        keepa_api_key=env.get("KEEPA_KEY", ""),
        logimu_api_key=env.get("LOGIMU_API_KEY", ""),
        logimu_credit_limit=env.get("LOGIMU_CREDIT_LIMIT", "20000"),
        bestbuy_api_key=env.get("BESTBUY_KEY", ""),
        buywander_feed_url=env.get("BUYWANDER_FEED_URL", ""),
        buywander_feed_token=env.get("BUYWANDER_FEED_TOKEN", ""),
        buywander_detail_url=env.get("BUYWANDER_DETAIL_URL", ""),
        ntfy_url=env.get("NTFY_URL", ""),
        ntfy_token=env.get("NTFY_TOKEN", ""),
        discord_webhook=env.get("DISCORD_WEBHOOK", ""),
        shadow_ntfy_url=env.get("SHADOW_NTFY_URL", ""),
        user_agent=env.get("DH_USER_AGENT", "SpokaneDealHunter/0.1"),
        keepa_category_ids=[int(item) for item in env.get("KEEPA_CATEGORY_IDS", "").split(",") if item.strip()],
        bestbuy_category_ids=[item.strip() for item in env.get("BESTBUY_CATEGORY_IDS", "").split(",") if item.strip()],
        sources=resolve_sources(read_watchlist(rules_path)),
    )
