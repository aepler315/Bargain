import sqlite3
import unittest

from dealhunter.matching import extract_identity, gtin_valid, match
from dealhunter.scoring import applies_to_rule, score, time_weighted_median


NOW = 1_800_000_000


def product(baseline=20_000):
    return {
        'baseline_90d_cents': baseline,
        'baseline_180d_cents': baseline,
        'baseline_source': 'keepa',
        'baseline_updated_at': NOW,
    }


class ScoringTests(unittest.TestCase):
    def test_amazon_resale_worked_example(self):
        listing = {
            'source_id': 'keepa', 'external_id': 'B012345678:9',
            'current_price_cents': 7_999, 'condition_grade': 'like_new',
            'match_method': 'asin', 'match_confidence': 1,
        }
        verdict = score(listing, product(), {}, {'tax_rate_bps': 910}, NOW)
        self.assertTrue(verdict['qualified'])
        self.assertEqual(verdict['landed_cents'], 8_727)
        self.assertEqual(verdict['adjusted_cents'], 9_407)
        self.assertEqual(verdict['savings_cents'], 10_593)
        self.assertFalse(score(listing, product(), {}, {'min_discount': .60}, NOW)['qualified'])

    def test_voltage_worked_example(self):
        listing = {
            'source_id': 'voltage', 'sale_format': 'auction', 'auction_end_at': NOW + 60,
            'current_price_cents': 5_000, 'match_method': 'asin', 'match_confidence': 1,
        }
        verdict = score(listing, product(), {}, {}, NOW)
        self.assertTrue(verdict['qualified'])
        self.assertEqual(verdict['adjusted_cents'], 9_844)
        self.assertEqual(verdict['max_bid_cents'], 5_000)
        self.assertFalse(score(dict(listing, current_price_cents=5_100), product(), {}, {}, NOW)['qualified'])

    def test_bargain_reboot_worked_example(self):
        listing = {
            'source_id': 'bargain_reboot', 'sale_format': 'falling_price',
            'current_price_cents': 3_000, 'match_method': 'brand_mpn', 'match_confidence': .95,
        }
        verdict = score(listing, product(12_000), {}, {}, NOW)
        self.assertEqual(verdict['landed_cents'], 3_927)
        self.assertEqual(verdict['adjusted_cents'], 4_759)
        self.assertEqual(verdict['effective_baseline_cents'], 11_040)
        self.assertEqual(verdict['savings_cents'], 6_281)

    def test_stale_match_blocks_alert_and_requests_refresh(self):
        old = dict(product(), baseline_updated_at=NOW - 22 * 86_400)
        verdict = score({'current_price_cents': 100, 'match_confidence': 1}, old, {}, {}, NOW)
        self.assertFalse(verdict['qualified'])
        self.assertTrue(verdict['needs_baseline_refresh'])
        self.assertIn('stale', verdict['reason'].lower())

    def test_existing_links_still_obey_variant_veto(self):
        listing = {'title_raw': 'Samsung NVMe SSD 2TB', 'current_price_cents': 100,
                   'match_confidence': 1, 'match_method': 'asin'}
        baseline = dict(product(), title='Samsung NVMe SSD 1TB')
        verdict = score(listing, baseline, {}, {}, NOW)
        self.assertFalse(verdict['qualified'])
        self.assertIn('differs from the matched product', verdict['reason'])

    def test_falling_price_ceiling_handles_delivery_threshold(self):
        listing = {'source_id': 'bargain_reboot', 'sale_format': 'falling_price',
                   'current_price_cents': 3_500, 'match_confidence': 1}
        rule = {'min_discount': .50, 'min_savings_cents': 0, 'min_baseline_cents': 0}
        baseline = product(9_500)
        verdict = score(listing, baseline, rule, {}, NOW)
        ceiling = verdict['max_bid_cents']
        self.assertEqual(verdict['bid_increment_cents'], 1)
        self.assertGreaterEqual(ceiling, 3_500)
        self.assertTrue(score(dict(listing, current_price_cents=ceiling), baseline, rule, {}, NOW)['qualified'])
        self.assertFalse(score(dict(listing, current_price_cents=ceiling + 1), baseline, rule, {}, NOW)['qualified'])

    def test_unmatched_claimed_baseline_requires_opt_in(self):
        listing = {'current_price_cents': 1_000, 'claimed_retail_cents': 20_000}
        self.assertFalse(score(listing, None, {}, {}, NOW)['qualified'])
        verdict = score(listing, None, {'allow_unmatched': True}, {}, NOW)
        self.assertTrue(verdict['qualified'])
        self.assertIn('Unverified match', verdict['tags'])
        self.assertEqual(verdict['effective_baseline_cents'], 10_000)

    def test_temporal_median_counts_stock_minutes(self):
        self.assertEqual(time_weighted_median([0, 500, 1200, 230], 1440, 1), 500)
        self.assertIsNone(time_weighted_median([0, -1, 800, 100], 1440, 1))

    def test_buyers_premium_shipping_and_untaxed_fee(self):
        listing = {'current_price_cents': 1000, 'shipping_cents': 100, 'buyers_premium_bps': 500}
        verdict = score(listing, None, {}, {'tax_rate_bps': 1_000, 'fixed_fee_cents': 700, 'fee_taxable': False}, NOW)
        self.assertEqual(verdict['landed_cents'], 1_965)

    def test_rule_exclusions_override_category_membership(self):
        rule = {'include_keywords': ['ssd'], 'exclude_keywords': ['enclosure']}
        self.assertFalse(applies_to_rule({'title_raw': 'SSD enclosure'}, None, rule, category_match=True))
        self.assertTrue(applies_to_rule({'title_raw': 'Samsung 990 PRO'}, None, rule, category_match=True))
        self.assertFalse(applies_to_rule({'title_raw': 'Samsung 990 PRO'}, None, rule))

    def test_rules_compare_known_attributes_and_tag_unknowns(self):
        rule = {'attr_constraints': {'capacity_gb': {'min': 500}, 'interface': ['nvme']}}
        self.assertFalse(applies_to_rule({'title_raw': 'SSD 250GB'}, None, rule))
        listing = {'title_raw': 'SSD 1TB', 'current_price_cents': 400, 'match_confidence': 1}
        self.assertTrue(applies_to_rule(listing, None, rule))
        self.assertIn('Interface unknown', score(listing, product(), rule, {}, NOW)['tags'])


class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.conn.executescript('''
            CREATE TABLE canonical_products(product_id INTEGER PRIMARY KEY, asin TEXT,
                brand TEXT, brand_norm TEXT, mpn TEXT, mpn_norm TEXT, title TEXT, category TEXT,
                attrs_json TEXT, is_accessory INTEGER, baseline_90d_cents INTEGER,
                baseline_180d_cents INTEGER, current_new_cents INTEGER);
            CREATE TABLE product_identifiers(id_type TEXT, id_value TEXT, product_id INTEGER);
            CREATE VIRTUAL TABLE product_fts USING fts5(title,brand,mpn);
            CREATE TABLE product_embeddings(product_id INTEGER PRIMARY KEY, model TEXT,
                title TEXT, embedding BLOB);
        ''')
        self.add_product(1, 'B012345678', 'Samsung 990 PRO NVMe SSD 1TB', '990PRO', 'ssd', '{"capacity_gb":1000}')
        self.conn.execute('INSERT INTO product_identifiers VALUES(?,?,?)', ('gtin14', '00036000291452', 1))

    def add_product(self, product_id, asin, title, mpn, category, attrs):
        self.conn.execute('INSERT INTO canonical_products VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                          (product_id, asin, 'Samsung', 'samsung', mpn, mpn, title, category, attrs, 0, 20_000, 20_000, 20_000))
        self.conn.execute('INSERT INTO product_fts(rowid,title,brand,mpn) VALUES(?,?,?,?)',
                          (product_id, title, 'Samsung', mpn))

    def test_explicit_and_extracted_identity(self):
        extracted = extract_identity({'title_raw': 'Samsung MZ-V9P2T0B 2 TB, UPC 036000291452', 'url': 'https://www.amazon.com/dp/B012345678'})
        self.assertEqual(extracted['attrs']['capacity_gb'], 2_000)
        self.assertEqual(extracted['asin'], 'B012345678')
        self.assertEqual(extracted['mpn_norm'], 'MZV9P2T0B')
        self.assertEqual(extracted['gtin'], '00036000291452')
        self.assertFalse(gtin_valid('036000291453'))

    def test_identifier_weight_and_hard_attribute_conflict(self):
        same = {'title_raw': 'SSD 1TB', 'gtin': '036000291452', 'category': 'ssd'}
        self.assertEqual(match(self.conn, same)['match_method'], 'gtin')
        conflict = dict(same, title_raw='SSD 2TB', asin='B012345678')
        self.assertIsNone(match(self.conn, conflict)['product_id'])

    def test_accessory_and_bulk_guard_veto_identical_asin(self):
        for title in ('Replacement SSD case', 'Lot of 4 Samsung SSDs'):
            with self.subTest(title=title):
                listing = {'title_raw': title, 'asin': 'B012345678', 'category': 'ssd'}
                self.assertIsNone(match(self.conn, listing)['product_id'])

    def test_ambiguous_fts_match_enters_review(self):
        self.add_product(2, 'B012345679', 'Samsung 990 PRO NVMe SSD', 'OFFERB', 'ssd', '{}')
        listing = {'title_raw': 'Samsung 990 PRO NVMe SSD 1TB', 'category': 'ssd'}
        self.assertEqual(match(self.conn, listing)['match_method'], 'fuzzy')
        self.conn.execute('UPDATE canonical_products SET title=? WHERE product_id=2', (listing['title_raw'],))
        result = match(self.conn, listing)
        self.assertIsNone(result['product_id'])
        self.assertEqual(len(result['candidates']), 2)


if __name__ == '__main__':
    unittest.main()
