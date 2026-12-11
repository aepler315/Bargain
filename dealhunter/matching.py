"""Conservative product identity resolution against the local catalog."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from functools import lru_cache
import hashlib
import json
import math
import os
import re
import sqlite3
import struct
import unicodedata

from rapidfuzz.fuzz import token_set_ratio


ASIN_RE = re.compile(r'\bB0[A-Z0-9]{8}\b', re.I)
AMAZON_ASIN_RE = re.compile(r'\b(?:www\.)?amazon\.com/(?:[^\s/]+/)?(?:dp|gp/product)/([A-Z0-9]{10})\b', re.I)
GTIN_RE = re.compile(r'(?<!\d)\d{12,14}(?!\d)')
MODEL_RE = re.compile(r'\b(?:\d{3,5}-\d{2,3}|(?=[A-Z0-9-]*[A-Z])(?=[A-Z0-9-]*\d)[A-Z0-9]+(?:-[A-Z0-9]+)*)\b')
UNIT_RE = re.compile(r'\d+(?:GB|TB|MB|W|V|A|AH|MAH|IN|QT|L|HZ|MM|CH|WIRE|PACK|PCS?)')
ACCESSORY_RE = re.compile(r'\b(?:case|cover|skin|strap|mount|bracket|manual|box only|empty box|replacement|compatible with)\b', re.I)
BULK_RE = re.compile(r'\b(?:pallet(?:s|ized)?|bulk(?:\s+lot)?|case\s+pack)\b', re.I)
QUANTITY_PATTERNS = (
    re.compile(r'\blot of\s+(\d+)\b', re.I),
    re.compile(r'\b(\d+)\s*-?\s*(?:packs?|pcs|pieces)\b', re.I),
    re.compile(r'(?<!\w)(?:x\s*|X\s+)(\d{1,3})(?!\w)'),
)
ATTRIBUTE_PATTERNS = {
    'capacity_gb': re.compile(r'\b(\d+(?:\.\d+)?)\s*(TB|GB|MB)\b', re.I),
    'wattage_w': re.compile(r'\b(\d+(?:\.\d+)?)\s*(?:W|WATTS?)\b', re.I),
    'voltage_v': re.compile(r'\b(\d+(?:\.\d+)?)\s*(?:V|VOLTS?)\b', re.I),
    'battery_ah': re.compile(r'\b(\d+(?:\.\d+)?)\s*(MAH|AH)\b', re.I),
    'channel_count': re.compile(r'\b(\d+(?:\.\d+)?)\s*-?\s*(?:CH|CHANNELS?)\b', re.I),
    'size_in': re.compile(r'\b(\d+(?:\.\d+)?)\s*(?:IN\b|INCH(?:ES)?\b|["″])', re.I),
}
HARD_ATTRIBUTES = frozenset((*ATTRIBUTE_PATTERNS, 'kit_type', 'interface', 'ram_total_gb', 'psu_watts', 'pack_quantity'))
BUILT_IN_BRANDS = (
    'alpine', 'asus', 'autel', 'big agnes', 'bosch', 'boss', 'coleman', 'corsair', 'crucial', 'dewalt',
    'electro-harmonix', 'epiphone', 'fender', 'fluke', 'focusrite', 'focal', 'gearwrench', 'gibson', 'hertz',
    'ibanez', 'jetboil', 'jl audio', 'jvc', 'kelty', 'kenwood', 'kicker', 'kingston', 'klein', 'launch',
    'line 6', 'makita', 'milwaukee', 'mountain hardwear', 'msr', 'nemo', 'neural dsp', 'osprey', 'pioneer',
    'prs', 'ridgid', 'rockford fosgate', 'rtic', 'ryobi', 'sabrent', 'samsung', 'sea to summit', 'seagate',
    'sk hynix', 'skar', 'snap-on', 'solidigm', 'sony', 'squier', 'strymon', 'tc electronic', 'tekton',
    'therm-a-rest', 'universal audio', 'walrus audio', 'wd', 'western digital', 'yamaha', 'yeti',
)
BRAND_ALIASES = {'wd': 'western digital', 'westerndigital': 'western digital'}
EMBEDDING_DIMENSIONS = 384
FLOAT_VECTOR = struct.Struct(f'<{EMBEDDING_DIMENSIONS}f')
HASH_MODEL = 'title-features-v1'


def normalize_title(raw: str) -> str:
    title = unicodedata.normalize('NFKC', str(raw)).upper()
    title = re.sub(r'\b(?:OPEN BOX|BRAND NEW|NEW|SEALED|RETAIL \$?[\d,.]+|MSRP \$?[\d,.]+)\b', ' ', title)
    title = re.sub(r'(\d)\s+(GB|TB|MB|W|V|AH|IN|QT|L)\b', r'\1\2', title)
    return ' '.join(re.sub(r'[^A-Z0-9.+-]+', ' ', title).split())


def normalize_brand(brand: str) -> str:
    value = ' '.join(unicodedata.normalize('NFKC', str(brand)).casefold().split())
    return BRAND_ALIASES.get(value, value)


def normalize_model(model: str) -> str:
    return re.sub(r'[\s-]+', '', unicodedata.normalize('NFKC', str(model)).upper())


def model_tokens(title: str) -> list[str]:
    tokens = [normalize_model(token) for token in MODEL_RE.findall(normalize_title(title))]
    return list(dict.fromkeys(token for token in tokens if len(token) >= 4 and not (
        UNIT_RE.fullmatch(token) or ASIN_RE.fullmatch(token)
    )))


def gtin_valid(code: str) -> bool:
    if not re.fullmatch(r'\d{12,14}', code, re.ASCII) or int(code) == 0:
        return False
    digits = [int(digit) for digit in code.zfill(14)]
    total = sum(digit * (3 if index % 2 == 0 else 1) for index, digit in enumerate(digits[:-1]))
    return (10 - total % 10) % 10 == digits[-1]


def _keyword_pattern(keyword: str) -> str:
    return rf'(?<!\w){re.escape(keyword)}(?!\w)'


def has_keyword(text: str, keyword: str) -> bool:
    return bool(keyword and re.search(_keyword_pattern(keyword), text, re.I))


def attrs_from_row(row: Mapping) -> dict:
    attrs = row.get('attrs') or row.get('attrs_json') or {}
    if isinstance(attrs, str):
        attrs = json.loads(attrs)
    return dict(attrs) if isinstance(attrs, Mapping) else {}


def _quantity(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 1


def _attributes(title: str, supplied: dict) -> dict:
    attrs = {}
    for name, pattern in ATTRIBUTE_PATTERNS.items():
        values = set()
        for hit in pattern.finditer(title):
            amount = float(hit[1])
            if name == 'capacity_gb':
                amount *= {'MB': .001, 'GB': 1, 'TB': 1_000}[hit[2].upper()]
            if name == 'battery_ah' and hit[2].upper() == 'MAH':
                amount /= 1_000
            values.add(amount)
        if len(values) == 1:
            attrs[name] = values.pop()

    if 'capacity_gb' in attrs and re.search(r'\b(?:DDR[345]|RAM|DIMM|SO-DIMM)\b', title, re.I):
        attrs['ram_total_gb'] = attrs['capacity_gb']
    if 'wattage_w' in attrs and re.search(r'\b(?:PSU|POWER SUPPLY)\b', title, re.I):
        attrs['psu_watts'] = attrs['wattage_w']
    interfaces = [kind for kind in ('nvme', 'sata') if has_keyword(title, kind)]
    if len(interfaces) == 1:
        attrs['interface'] = interfaces[0]
    if re.search(r'\b(?:bare tool|tool only|body only|no battery)\b', title, re.I):
        attrs['kit_type'] = 'bare'
    elif has_keyword(title, 'kit'):
        attrs['kit_type'] = 'kit'
    return {**attrs, **supplied}


def extract_identity(listing: Mapping, brands: Iterable[str] = ()) -> dict:
    title = str(listing.get('title_raw') or listing.get('title') or '')
    facts = ' '.join([title, str(listing.get('description_raw') or listing.get('description') or ''),
                      str(listing.get('url') or '')])
    asin = str(listing.get('asin') or '').upper().strip()
    if not re.fullmatch(r'[A-Z0-9]{10}', asin):
        explicit_link = AMAZON_ASIN_RE.search(facts)
        embedded = ASIN_RE.search(facts)
        asin = explicit_link[1].upper() if explicit_link else embedded[0].upper() if embedded else None
    gtin_claims = [listing.get('gtin'), listing.get('upc'), listing.get('ean'), *GTIN_RE.findall(facts)]
    gtin = next((str(code).zfill(14) for code in gtin_claims if code and gtin_valid(str(code))), None)

    known_brands = sorted(set(BUILT_IN_BRANDS).union(brands), key=lambda brand: (-len(brand), brand))
    brand = listing.get('brand') or next((candidate for candidate in known_brands if has_keyword(title, candidate)), None)
    compatible = brand and re.search(rf'\bfor (?:the )?{re.escape(str(brand))}\b', title, re.I)
    accessory = bool(listing.get('is_accessory') or ACCESSORY_RE.search(title) or compatible)
    attrs = _attributes(title, attrs_from_row(listing))
    quantity = max([1, _quantity(listing.get('quantity')), _quantity(attrs.get('pack_quantity')),
                    *[int(hit) for pattern in QUANTITY_PATTERNS for hit in pattern.findall(title)]])
    if quantity > 1:
        attrs['pack_quantity'] = quantity
    models = model_tokens(title)
    mpn = listing.get('mpn') or listing.get('model_number') or next(iter(models), None)
    return {
        'asin': asin,
        'gtin': gtin,
        'sku': str(listing['sku']) if listing.get('sku') else None,
        'brand': brand,
        'brand_norm': normalize_brand(brand) if brand else None,
        'mpn': mpn,
        'mpn_norm': normalize_model(mpn) if mpn else None,
        'model_tokens': models,
        'attrs': attrs,
        'is_accessory': accessory,
        'quantity': quantity,
        'bulk': bool(listing.get('bulk') or BULK_RE.search(title)),
        'normalized_title': normalize_title(title),
    }


def _same_attribute(left, right) -> bool:
    try:
        return math.isclose(float(left), float(right), rel_tol=.001)
    except (TypeError, ValueError):
        return str(left).strip().casefold() == str(right).strip().casefold()


def match_conflict(listing: Mapping, identity: dict, product: Mapping, product_identity: dict | None = None) -> str | None:
    product_identity = product_identity or extract_identity(product)
    if identity['is_accessory'] != product_identity['is_accessory'] or product_identity['quantity'] > 1:
        return 'Accessory or quantity differs from the matched product'
    listing_category = listing.get('category')
    product_category = product.get('category')
    if listing_category and product_category and listing_category != product_category:
        return 'Category differs from the matched product'
    left, right = identity['attrs'], product_identity['attrs']
    for name in sorted(HARD_ATTRIBUTES.intersection(left, right)):
        if left[name] is not None and right[name] is not None and not _same_attribute(left[name], right[name]):
            return f'{name.replace("_", " ").capitalize()} differs from the matched product'
    prices = [value for key in ('baseline_90d_cents', 'baseline_180d_cents', 'current_new_cents')
              if (value := product.get(key)) and value > 0]
    claimed = listing.get('claimed_retail_cents')
    if claimed and prices and claimed * 100 < min(prices) * 35:
        return 'Claimed retail is inconsistent with the matched product'
    return None


@lru_cache(maxsize=2)
def _sentence_model(model_name: str):
    from fastembed import TextEmbedding

    return TextEmbedding(model_name=model_name)


@lru_cache(maxsize=1024)
def _embedding(title: str, model_name: str) -> tuple[float, ...]:
    if model_name != HASH_MODEL:
        vector = next(iter(_sentence_model(model_name).embed([title]))).tolist()
        if len(vector) != EMBEDDING_DIMENSIONS:
            raise ValueError('DH_EMBEDDING_MODEL must produce 384 dimensions')
        return tuple(float(value) for value in vector)

    vector = [0.0] * EMBEDDING_DIMENSIONS
    for word in re.findall(r'[A-Z0-9]+', normalize_title(title)):
        tagged = f'^{word}$'
        features = [(f'word:{word}', 2.0)]
        features.extend((tagged[i:i + 3], 1.0) for i in range(len(tagged) - 2))
        for feature, weight in features:
            digest = hashlib.blake2s(feature.encode(), digest_size=4).digest()
            index = int.from_bytes(digest, 'little') % EMBEDDING_DIMENSIONS
            vector[index] += weight if digest[-1] & 1 else -weight
    norm = math.sqrt(sum(value * value for value in vector)) or 1
    return tuple(value / norm for value in vector)


def _product_embedding(conn: sqlite3.Connection, product: dict, model_name: str) -> bytes:
    product_id, title = product['product_id'], product['title']
    cached = conn.execute('SELECT embedding FROM product_embeddings WHERE product_id = ? AND model = ? AND title = ?',
                          (product_id, model_name, title)).fetchone()
    if cached:
        return cached[0]
    vector = FLOAT_VECTOR.pack(*_embedding(title, model_name))
    if conn.in_transaction:
        conn.execute('''
            INSERT INTO product_embeddings (product_id, model, title, embedding) VALUES (?, ?, ?, ?)
            ON CONFLICT(product_id) DO UPDATE SET model=excluded.model, title=excluded.title, embedding=excluded.embedding
        ''', (product_id, model_name, title, vector))
    return vector


def _sqlite_vectors(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute('SELECT vec_version()').fetchone()
    except sqlite3.OperationalError:
        try:
            import sqlite_vec

            conn.enable_load_extension(True)
            try:
                sqlite_vec.load(conn)
            finally:
                conn.enable_load_extension(False)
        except (ImportError, AttributeError, sqlite3.Error):
            return False
    return True


def _cosine(left_blob: bytes, right_blob: bytes, conn: sqlite3.Connection | None) -> float:
    if conn is not None:
        distance = conn.execute('SELECT vec_distance_cosine(?, ?)', (left_blob, right_blob)).fetchone()[0]
        return min(1.0, max(0.0, 1 - distance)) if distance is not None else 0.0
    left, right = FLOAT_VECTOR.unpack(left_blob), FLOAT_VECTOR.unpack(right_blob)
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    norm = math.sqrt(sum(value * value for value in left) * sum(value * value for value in right))
    return min(1.0, max(0.0, dot / norm)) if norm else 0.0


def _attribute_agreement(left: dict, right: dict) -> float:
    known = [key for key in HARD_ATTRIBUTES.intersection(left) if left[key] is not None and key != 'pack_quantity']
    if not known:
        return .5
    return sum(key in right and _same_attribute(left[key], right[key]) for key in known) / len(known)


def _fuzzy_candidates(conn: sqlite3.Connection, listing: Mapping, identity: dict) -> list[dict]:
    category = listing.get('category')
    title = identity['normalized_title']
    terms = list(dict.fromkeys(re.findall(r'[A-Z0-9]{2,}', title)))[:25]
    if not category or not terms:
        return []
    tokens = ' OR '.join(f'"{term}"' for term in terms)
    rows = conn.execute('''
        SELECT p.* FROM product_fts JOIN canonical_products p ON p.product_id = product_fts.rowid
        WHERE product_fts MATCH ? AND p.category = ? ORDER BY bm25(product_fts) LIMIT 20
    ''', (tokens, category)).fetchall()
    if not rows:
        return []
    model_name = os.environ.get('DH_EMBEDDING_MODEL') or HASH_MODEL
    extension = conn if model_name != HASH_MODEL and _sqlite_vectors(conn) else None
    ranked = []
    vector = None
    for row in rows:
        product = dict(row)
        candidate = extract_identity(product)
        if match_conflict(listing, identity, product, candidate):
            continue
        if vector is None:
            vector = FLOAT_VECTOR.pack(*_embedding(str(listing.get('title_raw') or listing.get('title') or ''), model_name))
        similarity = _cosine(vector, _product_embedding(conn, product, model_name), extension)
        lexical = token_set_ratio(title, candidate['normalized_title']) / 100
        attributes = _attribute_agreement(identity['attrs'], candidate['attrs'])
        ranked.append({'product_id': product['product_id'], 'title': product['title'],
                       'confidence': .5 * lexical + .3 * similarity + .2 * attributes})
    return sorted(ranked, key=lambda row: (-row['confidence'], row['product_id']))


def match(conn: sqlite3.Connection, listing: Mapping, brands: Iterable[str] = ()) -> dict:
    """Resolve identity in evidence order, with candidate vetoes applied at every tier."""
    identity = extract_identity(listing, brands)
    result = {'product_id': None, 'match_method': None, 'match_confidence': None,
              'candidates': [], 'identity': identity}
    if identity['bulk'] or identity['quantity'] > 1:
        return result

    def accept(rows, method, confidence):
        candidates = [dict(row) for row in rows]
        valid = [product for product in candidates if not match_conflict(listing, identity, product)]
        if len(valid) == 1:
            return dict(result, product_id=valid[0]['product_id'], match_method=method, match_confidence=confidence)
        return None

    if listing.get('product_id'):
        rows = conn.execute('SELECT * FROM canonical_products WHERE product_id = ?', (listing['product_id'],)).fetchall()
        resolved = accept(rows, listing.get('match_method') or 'manual', listing.get('match_confidence') or 1.0)
        if resolved:
            return resolved

    if identity['asin']:
        rows = conn.execute('SELECT * FROM canonical_products WHERE asin = ?', (identity['asin'],)).fetchall()
        resolved = accept(rows, 'asin', 1.0)
        if resolved:
            return resolved

    def identifier_rows(clauses, params):
        return conn.execute(f'''
            SELECT DISTINCT p.* FROM product_identifiers i JOIN canonical_products p USING(product_id)
            WHERE {clauses}
        ''', params).fetchall()

    if gtin := identity['gtin']:
        aliases = [gtin, *[gtin[-length:] for length in (12, 13) if not gtin[:-length].strip('0')]]
        params = ','.join('?' for _ in aliases)
        rows = identifier_rows(f"i.id_type IN ('gtin14','upc','ean') AND i.id_value IN ({params})", aliases)
        resolved = accept(rows, 'gtin', .98)
        if resolved:
            return resolved
    if sku := identity['sku']:
        rows = identifier_rows("i.id_type = 'bestbuy_sku' AND i.id_value = ?", (sku,))
        resolved = accept(rows, 'gtin', .98)
        if resolved:
            return resolved

    models = list(dict.fromkeys(value for value in (identity['mpn_norm'], *identity['model_tokens']) if value))
    if identity['brand_norm'] and models:
        aliases = [identity['brand_norm'], *[name for name, brand in BRAND_ALIASES.items() if brand == identity['brand_norm']]]
        brand_params, model_params = ','.join('?' for _ in aliases), ','.join('?' for _ in models)
        rows = conn.execute(f'''
            SELECT * FROM canonical_products WHERE lower(brand_norm) IN ({brand_params}) AND mpn_norm IN ({model_params})
        ''', (*aliases, *models)).fetchall()
        resolved = accept(rows, 'brand_mpn', .95)
        if resolved:
            return resolved

    ranked = _fuzzy_candidates(conn, listing, identity)
    if ranked:
        best = ranked[0]
        next_confidence = ranked[1]['confidence'] if len(ranked) > 1 else 0
        if best['confidence'] >= .86 and best['confidence'] - next_confidence >= .05:
            return dict(result, product_id=best['product_id'], match_method='fuzzy', match_confidence=best['confidence'])
        result['candidates'] = [candidate for candidate in ranked[:5] if candidate['confidence'] >= .72]
    return result
