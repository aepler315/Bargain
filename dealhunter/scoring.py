"""Integer-cent landed cost, conservative valuation and watchlist rules."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from math import log1p
import json
import re
from statistics import median

from .matching import extract_identity, has_keyword, match_conflict, normalize_brand, normalize_title


DAY = 86_400
UNTESTED = re.compile(r'\b(?:untested|not tested|as[- ]is|for parts|parts only|not working)\b', re.I)
BASE_CONFIDENCE = {'keepa': 1, 'logimu': .92, 'walmart': .85, 'bestbuy': .85, 'comps': .70, 'claimed_retail': .50}


@dataclass(frozen=True)
class RiskProfile:
    p_defect: Decimal
    recovery: Decimal
    value_factor: Decimal
    hassle_cents: int = 0

    @property
    def multiplier(self) -> Decimal:
        return (1 + self.p_defect * (1 - self.recovery)) / self.value_factor


def _risk(p_defect, recovery, value_factor, hassle_cents=0) -> RiskProfile:
    return RiskProfile(Decimal(str(p_defect)), Decimal(str(recovery)), Decimal(str(value_factor)), int(hassle_cents))


NEUTRAL = _risk(0, 0, 1)
HIGH_RISK = _risk(.50, 0, .70)
RISK_PRIORS = {
    'keepa': {'like_new': _risk(.05, .95, .93), 'very_good': _risk(.08, .95, .87),
              'refurbished': _risk(.08, .95, .88), 'new': NEUTRAL, 'default': _risk(.10, .85, .90)},
    'bestbuy': {'new': NEUTRAL, 'open_box': _risk(.04, .97, .94), 'like_new': _risk(.04, .97, .94),
                'default': _risk(.10, .85, .90)},
    'buywander': {'default': _risk(.20, .80, .85)},
    'bargain_reboot': {'default': _risk(.20, .85, .85)},
    'voltage': {'default': _risk(.30, .10, .80, 500)},
}
SOURCE_COST_DEFAULTS = {
    'keepa': {'tax_rate_bps': 910},
    'bestbuy': {'tax_rate_bps': 910},
    'buywander': {'tax_rate_bps': 900, 'buyers_premium_bps': 1500},
    'bargain_reboot': {'tax_rate_bps': 910, 'delivery_fee_cents': 599, 'free_delivery_at_cents': 3500},
    'voltage': {'tax_rate_bps': 900, 'buyers_premium_bps': 800},
}


@dataclass(frozen=True)
class CostProfile:
    buyers_premium_bps: int
    tax_rate_bps: int
    fixed_fee_cents: int = 0
    fee_taxable: bool = True
    shipping_cents: int = 0
    delivery_fee_cents: int = 0
    free_delivery_at_cents: int | None = None

    def fee_cents(self, price_cents: int) -> int:
        delivery = self.delivery_fee_cents
        if self.free_delivery_at_cents is not None and price_cents >= self.free_delivery_at_cents:
            delivery = 0
        return self.fixed_fee_cents + delivery

    def breakdown(self, price_cents: int) -> dict:
        premium = Decimal(price_cents) * self.buyers_premium_bps / 10_000
        fee = self.fee_cents(price_cents)
        taxable = price_cents + premium + self.shipping_cents + (fee if self.fee_taxable else 0)
        tax = taxable * self.tax_rate_bps / 10_000
        landed = round(price_cents + premium + fee + self.shipping_cents + tax)
        rounded_premium = round(premium)
        rounded_tax = landed - price_cents - rounded_premium - fee - self.shipping_cents
        return {'price_cents': price_cents, 'premium_cents': rounded_premium, 'tax_cents': rounded_tax,
                'fee_cents': fee, 'shipping_cents': self.shipping_cents,
                'landed_cents': landed}


def time_weighted_median(csv: Sequence[int], now_km: int, days: int) -> int | None:
    """Compute the median listed price, requiring stock for 60% of the requested window."""
    width = days * 1440
    start = now_km - width
    spans = []
    for index in range(0, len(csv) - 1, 2):
        when, price = csv[index:index + 2]
        until = csv[index + 2] if index + 2 < len(csv) else now_km
        weight = min(now_km, until) - max(start, when)
        if price > 0 and weight > 0:
            spans.append((price, weight))
    covered = sum(weight for _, weight in spans)
    if not covered or covered * 5 < width * 3:
        return None
    running = 0
    for price, weight in sorted(spans):
        running += weight
        if running * 2 >= covered:
            return price
    return None


def _money(row: Mapping, cents_key: str, *usd_keys: str, default=None):
    if row.get(cents_key) is not None:
        return int(row[cents_key])
    for key in usd_keys:
        if row.get(key) is not None:
            return round(Decimal(str(row[key])) * 100)
    return default


def _bps(row: Mapping, bps_key: str, rate_key: str, default=0) -> int:
    if row.get(bps_key) is not None:
        return int(row[bps_key])
    if row.get(rate_key) is not None:
        return round(Decimal(str(row[rate_key])) * 10_000)
    return default


def _source_cost(listing: Mapping, source: Mapping, source_id: str) -> CostProfile:
    defaults = SOURCE_COST_DEFAULTS.get(source_id, {})
    premium = _bps(source, 'buyers_premium_bps', 'buyers_premium', defaults.get('buyers_premium_bps', 0))
    for key in ('premium_bps', 'buyers_premium_bps'):
        if listing.get(key) is not None:
            premium = int(listing[key])
            break
    fixed = _money(source, 'fixed_fee_cents', 'fixed_fee_usd', default=0)
    if source.get('pickup_miles_round_trip'):
        mileage = Decimal(str(source['pickup_miles_round_trip']))
        dollar_rate = Decimal(str(source.get('mileage_rate_usd', source.get('pickup_cost_per_mile_usd', .70))))
        fixed += round(mileage * dollar_rate * 100 / max(1, int(source.get('items_per_trip', 1))))
    shipping = _money(listing, 'shipping_cents', 'shipping_usd')
    if shipping is None:
        shipping = _money(source, 'shipping_cents', 'shipping_usd', default=0)
    return CostProfile(
        buyers_premium_bps=premium,
        tax_rate_bps=_bps(source, 'tax_rate_bps', 'tax_rate', defaults.get('tax_rate_bps', 0)),
        fixed_fee_cents=fixed,
        fee_taxable=bool(source.get('fee_taxable', True)),
        shipping_cents=shipping,
        delivery_fee_cents=_money(source, 'delivery_fee_cents', 'delivery_fee_usd', default=defaults.get('delivery_fee_cents', 0)),
        free_delivery_at_cents=_money(source, 'free_delivery_at_cents', 'free_delivery_over_usd',
                                      default=defaults.get('free_delivery_at_cents')),
    )


def _source_risk(listing: Mapping, source: Mapping, source_id: str, condition: str) -> RiskProfile:
    profiles = RISK_PRIORS.get(source_id, {})
    risk = profiles.get(condition, profiles.get('default', NEUTRAL))
    if source_id in {'keepa', 'amazon'}:
        if source_id == 'amazon' and condition != 'new':
            risk = RISK_PRIORS['keepa'].get(condition, RISK_PRIORS['keepa']['default'])
        label = str(listing.get('external_id', '')).partition(':')[2]
        if listing.get('keepa_price_type') == 19 or label in ('19', 'used_like_new'):
            risk = profiles['default']
        elif listing.get('keepa_price_type') == 20 or label in ('20', 'used_very_good'):
            risk = _risk(.12, .85, .85)
    title = listing.get('title_raw') or listing.get('title') or ''
    description = listing.get('description_raw') or listing.get('description') or ''
    high_risk = condition == 'untested' or bool(UNTESTED.search(f'{title} {description}'))
    if high_risk:
        risk = _risk(HIGH_RISK.p_defect, HIGH_RISK.recovery, HIGH_RISK.value_factor, risk.hassle_cents)
    overrides = listing.get('risk_override') or source.get('risk_override') or source.get('risk_profiles') or source.get('risk') or {}
    if isinstance(overrides, Mapping):
        direct_override = any(key in overrides for key in ('p_defect', 'recovery', 'value_factor', 'hassle_cents', 'hassle_usd'))
        if high_risk:
            overrides = overrides.get('untested', {})
        elif not direct_override:
            overrides = overrides.get(condition, overrides.get('default', {}))
        risk = _risk(overrides.get('p_defect', risk.p_defect), overrides.get('recovery', risk.recovery),
                     overrides.get('value_factor', risk.value_factor),
                     _money(overrides, 'hassle_cents', 'hassle_usd', default=risk.hassle_cents))
    if listing.get('relist_of'):
        risk = _risk(min(1, risk.p_defect + Decimal('.10')), risk.recovery, risk.value_factor, risk.hassle_cents)
    return risk


def _json_setting(rule: Mapping, key: str, default):
    value = rule.get(key, default)
    return json.loads(value) if isinstance(value, str) else value


def _rule_attrs(listing: Mapping, product: Mapping | None) -> dict:
    attrs = extract_identity(product)['attrs'] if product else {}
    return {**attrs, **extract_identity(listing)['attrs']}


def _attributes_fit(attrs: Mapping, constraints: Mapping) -> bool:
    for field, expected in constraints.items():
        value = attrs.get(field)
        if value is None:
            continue
        if isinstance(expected, Mapping):
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                return False
            low, high = expected.get('min'), expected.get('max')
            if (low is not None and numeric < low) or (high is not None and numeric > high):
                return False
        else:
            allowed = expected if isinstance(expected, (list, tuple, set)) else [expected]
            if not any(value == item or str(value).casefold() == str(item).casefold() for item in allowed):
                return False
    return True


def applies_to_rule(listing: Mapping, product: Mapping | None, rule: Mapping, *,
                    global_exclude_keywords: Sequence[str] = (), category_match: bool = False) -> bool:
    if not rule.get('enabled', True):
        return False
    title = listing.get('title_raw') or listing.get('title') or ''
    description = listing.get('description_raw') or listing.get('description') or ''
    if any(has_keyword(f'{title} {description}', keyword) for keyword in (
        *_json_setting(rule, 'exclude_keywords', []), *global_exclude_keywords,
    )):
        return False
    includes = _json_setting(rule, 'include_keywords', [])
    if includes and not category_match and not any(has_keyword(title, keyword) for keyword in includes):
        return False
    if any(re.search(pattern, normalize_title(title), re.I) for pattern in _json_setting(rule, 'exclude_models', [])):
        return False
    allowed_brands = _json_setting(rule, 'include_brands', [])
    blocked_brands = _json_setting(rule, 'exclude_brands', [])
    brand = extract_identity(listing, (*allowed_brands, *blocked_brands))['brand'] or (product or {}).get('brand')
    brand_key = normalize_brand(brand or '')
    if allowed_brands and brand_key not in {normalize_brand(item) for item in allowed_brands}:
        return False
    if blocked_brands and brand_key in {normalize_brand(item) for item in blocked_brands}:
        return False
    condition = listing.get('condition_grade') or listing.get('condition') or 'unknown'
    allowed_conditions = _json_setting(rule, 'allowed_conditions', [])
    return (not allowed_conditions or condition in allowed_conditions) and _attributes_fit(
        _rule_attrs(listing, product), _json_setting(rule, 'attr_constraints', {}),
    )


def _baseline(listing: Mapping, product: Mapping | None, rule: Mapping, comps: Sequence[int]) -> tuple:
    product = product or {}
    method = rule.get('baseline_method', 'min_median_90_180')
    keys = {
        'min_median_90_180': ('baseline_90d_cents', 'baseline_180d_cents'),
        'median_90': ('baseline_90d_cents',),
        'avg30': ('avg_30d_cents',),
    }[method]
    historical = [value for key in keys if (value := product.get(key)) and value > 0]
    current = product.get('current_new_cents')
    available = [*historical]
    if current and current > 0:
        available.append(current)
    if available:
        source = product.get('baseline_source') or 'keepa'
        default_confidence = BASE_CONFIDENCE[source]
        if source == 'keepa' and listing.get('match_method') in {'brand_mpn', 'fuzzy'}:
            default_confidence = .92
        recorded = product.get('baseline_confidence')
        if recorded is None:
            recorded = default_confidence
        divergence = bool(historical and current and abs(current - min(historical)) * 100 > min(historical) * 35)
        return min(available), min(default_confidence, recorded), source, product.get('baseline_updated_at'), divergence
    usable_comps = [price for price in comps if price > 0]
    if usable_comps:
        return round(median(usable_comps)), BASE_CONFIDENCE['comps'], 'comps', None, False
    claimed = listing.get('claimed_retail_cents')
    if not product and rule.get('allow_unmatched') and claimed and claimed > 0:
        return claimed, BASE_CONFIDENCE['claimed_retail'], 'claimed_retail', None, False
    return None, 0., None, None, False


def _maximum_price(effective: int, discount_min: int, savings_min: int, increment: int,
                   cost: CostProfile, risk: RiskProfile) -> int | None:
    adjusted_ceiling = min(effective * (10_000 - discount_min) // 10_000, effective - savings_min)
    if adjusted_ceiling < risk.hassle_cents:
        return None
    divisor = (1 + Decimal(cost.tax_rate_bps) / 10_000) * (1 + Decimal(cost.buyers_premium_bps) / 10_000)
    # Allow both integer rounding steps to settle the exact boundary.
    upper = int(((adjusted_ceiling - risk.hassle_cents + 1) / risk.multiplier + 1) / divisor) // increment + 1
    split = cost.free_delivery_at_cents
    ranges = [(0, upper)]
    if split and cost.delivery_fee_cents:
        boundary = (split + increment - 1) // increment
        ranges = [(0, min(upper, boundary - 1)), (boundary, upper)]
    best = None
    for low, high in ranges:
        while low <= high:
            middle = (low + high) // 2
            price = middle * increment
            landed = cost.breakdown(price)['landed_cents']
            if round(landed * risk.multiplier + risk.hassle_cents) <= adjusted_ceiling:
                best = price
                low = middle + 1
            else:
                high = middle - 1
    return best


def score(listing: Mapping, product: Mapping | None, rule: Mapping, source: Mapping, now: int,
          comps: Sequence[int] | None = None) -> dict:
    if not isinstance(listing, Mapping):
        listing = dict(listing)
    if product is not None and not isinstance(product, Mapping):
        product = dict(product)
    if not isinstance(rule, Mapping):
        rule = dict(rule)
    if not isinstance(source, Mapping):
        source = dict(source)
    source_id = listing.get('source_id') or source.get('source_id') or ''
    condition = listing.get('condition_grade') or listing.get('condition') or 'unknown'
    price = int(listing.get('current_price_cents', listing.get('price_cents', 0)))
    cost = _source_cost(listing, source, source_id)
    risk = _source_risk(listing, source, source_id, condition)
    breakdown = cost.breakdown(price)
    landed = breakdown['landed_cents']
    adjusted = round(landed * risk.multiplier + risk.hassle_cents)
    baseline, confidence, origin, updated, divergence = _baseline(listing, product, rule, comps or ())
    effective = round(Decimal(str(confidence)) * baseline) if baseline else None
    match_confidence = listing.get('match_confidence')
    if match_confidence is None:
        match_confidence = {'asin': 1., 'gtin': .98, 'brand_mpn': .95, 'manual': 1.}.get(listing.get('match_method'), 0.)
        if not match_confidence and origin in {'comps', 'claimed_retail'}:
            match_confidence = confidence
    min_discount = max(_bps(rule, 'min_discount_bps', 'min_discount', 5_000), _bps(source, 'min_discount_bps', 'min_discount'))
    min_baseline = _money(rule, 'min_baseline_cents', 'min_baseline_usd', default=7_500)
    min_savings = _money(rule, 'min_savings_cents', 'min_savings_usd', default=4_000)
    min_match = rule.get('min_match_confidence', .86)
    sale_format = listing.get('sale_format', 'fixed')
    increment = int(listing.get('bid_increment_cents') or source.get('bid_increment_cents') or 100)
    if sale_format == 'falling_price':
        increment = 1
    ceiling = None
    if effective and baseline >= min_baseline and sale_format in {'auction', 'falling_price'}:
        ceiling = _maximum_price(effective, min_discount, min_savings, increment, cost, risk)
    discount_bps = round((effective - adjusted) * 10_000 / effective) if effective else None
    savings = effective - adjusted if effective else None
    rank = max(0, 1 - adjusted / effective) * log1p(max(savings, 0) / 100) * match_confidence if effective else 0.
    age = now - updated if updated is not None else None
    stale = origin in {'keepa', 'logimu', 'walmart', 'bestbuy'} and (age is None or age >= 21 * DAY)
    refresh = origin in {'keepa', 'logimu', 'bestbuy'} and (age is None or age >= 7 * DAY or divergence)
    attrs = _rule_attrs(listing, product)
    tags = [f'{key.replace("_", " ").capitalize()} unknown' for key in _json_setting(rule, 'attr_constraints', {})
            if attrs.get(key) is None]
    if origin in {'comps', 'claimed_retail'} or (listing.get('match_method') == 'fuzzy' and match_confidence < .86):
        tags.append('Unverified match')

    identity = extract_identity(listing)
    end_at = listing.get('auction_end_at') or listing.get('end_at')
    allowed = _json_setting(rule, 'allowed_conditions', [])
    reason = None
    if listing.get('status', 'active') not in {'active', 'closing'} or (sale_format == 'auction' and end_at and end_at <= now):
        reason = 'Listing has closed'
    elif not rule.get('enabled', True):
        reason = 'Watchlist rule is disabled'
    elif identity['bulk'] or identity['quantity'] > 1:
        reason = 'Bulk or multi-quantity listing'
    elif product and (conflict := match_conflict(listing, identity, product)):
        reason = conflict
    elif allowed and condition not in allowed:
        reason = 'Condition is outside the rule'
    elif not effective:
        reason = 'Market baseline unavailable'
    elif stale:
        reason = 'Market baseline is stale'
    elif baseline < min_baseline:
        reason = 'Market baseline is below the rule minimum'
    elif match_confidence < min_match and origin != 'claimed_retail':
        reason = 'Match confidence is below the rule minimum'
    elif savings < min_savings:
        reason = 'Savings are below the rule minimum'
    elif savings * 10_000 < min_discount * effective:
        reason = 'Discount is below the rule minimum'

    return {
        'qualified': reason is None, 'reason': reason, 'landed_cents': landed, 'adjusted_cents': adjusted,
        'baseline_cents': baseline, 'effective_baseline_cents': effective, 'baseline_confidence': confidence,
        'baseline_source': origin, 'discount_bps': discount_bps, 'savings_cents': savings,
        'max_bid_cents': ceiling, 'bid_increment_cents': increment, 'score': rank,
        'match_confidence': match_confidence, 'needs_baseline_refresh': refresh, 'baseline_diverged': divergence,
        'tags': tags, 'cost_breakdown': breakdown, 'risk_multiplier': float(risk.multiplier),
        'hassle_cents': risk.hassle_cents,
    }
