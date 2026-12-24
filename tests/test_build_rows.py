"""`build_rows` decides everything that lands in the spreadsheet, so this is where
the filtering and the value rungs get pinned. No client, no network, no key - just
fetched data in, rows out.

Row layout, used throughout:
    0 Account Name  1 Character Name  2 Amount  3 Item ID
    4 Item Name     5 Value           6 Source  7 Description
"""

import unittest
from unittest import mock

from requests.exceptions import ConnectionError, HTTPError, Timeout

from .harness import (ACCOUNT_NAME, BANK, CHARACTERS, CURRENCIES, ECTO, ETERNITY,
                      GEM_RATE, MATERIALS, MINI, SHARED, SHINY, SHINY_NAME, SPINEGUARD,
                      TRANSFORM, WALLET, extractor, items_dict, prices_dict)

ACCOUNT, CHARACTER, AMOUNT, ITEM_ID, ITEM_NAME, VALUE, SOURCE, DESCRIPTION = range(8)

build_rows = extractor.build_rows
item_value = extractor.item_value
currency_value = extractor.currency_value
format_coin = extractor.format_coin
wallet_first = extractor.wallet_first

COIN = extractor.COIN_CURRENCY_ID
GEM = extractor.GEM_CURRENCY_ID
KARMA = 2


def inv_groups():
    return [(ACCOUNT_NAME + '.shared', SHARED),
            (ACCOUNT_NAME + '.materials', MATERIALS),
            (ACCOUNT_NAME + '.bank', BANK)]


def char_invs():
    return list(CHARACTERS.items())


def rows(item_ids=(), dump_all=False, with_wallet=False, groups=None, chars=None,
         hide_empty=False, gem_rate=GEM_RATE):
    """build_rows with the filter wired the way main() wires it."""
    item_ids = list(item_ids)
    id_filter = set(item_ids) if (item_ids and not dump_all) else None
    return build_rows(
        ACCOUNT_NAME,
        inv_groups() if groups is None else groups,
        char_invs() if chars is None else chars,
        items_dict(), prices_dict(), item_ids,
        id_filter=id_filter, dump_all=dump_all,
        wallet=WALLET if with_wallet else None,
        currencies=list(CURRENCIES.values()) if with_wallet else None,
        gem_rate=gem_rate if with_wallet else None,
        hide_empty=hide_empty,
    )


class FilteringTest(unittest.TestCase):
    """One item asked for means one item returned, from every section alike."""

    def test_single_id_filters_every_section(self):
        out = rows([SHINY])
        self.assertEqual({r[ITEM_ID] for r in out}, {SHINY})
        self.assertEqual({r[ITEM_NAME] for r in out}, {SHINY_NAME})

    def test_sections_contribute_what_they_hold(self):
        out = rows([SHINY])
        by_section = {r[CHARACTER]: r[AMOUNT] for r in out}
        self.assertEqual(by_section[ACCOUNT_NAME + '.shared'], 1)
        self.assertEqual(by_section[ACCOUNT_NAME + '.bank'], 3)
        # Materials hold no baubles, so they produce no row at all.
        self.assertNotIn(ACCOUNT_NAME + '.materials', by_section)

    def test_several_ids(self):
        out = rows([SHINY, ECTO])
        self.assertEqual({r[ITEM_ID] for r in out}, {SHINY, ECTO})

    def test_id_nobody_owns_still_reports_per_character(self):
        # MINI is in no inventory. Storage contributes nothing; each character gets a
        # zero row, which is how mom sees "none of you have this".
        out = rows([MINI])
        self.assertEqual([r[CHARACTER] for r in out], list(CHARACTERS))
        self.assertEqual({r[AMOUNT] for r in out}, {0})

    def test_dump_all_ignores_the_filter(self):
        out = rows([SHINY], dump_all=True)
        self.assertIn(ECTO, {r[ITEM_ID] for r in out})
        self.assertIn(TRANSFORM, {r[ITEM_ID] for r in out})

    def test_no_ids_and_no_dump_all_leaves_characters_out(self):
        # Long-standing corner: storage is dumped whole, but the character loop has no
        # ids to walk, so it contributes nothing. Pinned to catch an accidental change.
        out = rows([])
        self.assertEqual([r[CHARACTER] for r in out if r[CHARACTER] in CHARACTERS], [])
        self.assertIn(ECTO, {r[ITEM_ID] for r in out})

    def test_failed_character_fetch_is_skipped(self):
        out = rows([SHINY], chars=[('Hoarder', CHARACTERS['Hoarder']), ('Brokechar', None)])
        self.assertEqual([r[CHARACTER] for r in out if r[CHARACTER] == 'Brokechar'], [])

    def test_every_row_has_one_cell_per_column(self):
        for row in rows([SHINY], with_wallet=True):
            self.assertEqual(len(row), len(extractor.COLUMNS))


class WalletTest(unittest.TestCase):
    """Currencies are a different namespace that shares the Item ID column."""

    def test_omitted_when_not_asked_for(self):
        self.assertEqual([r for r in rows([SHINY]) if r[CHARACTER].endswith('.wallet')], [])

    def test_included_when_asked_for(self):
        out = [r for r in rows(with_wallet=True) if r[CHARACTER].endswith('.wallet')]
        self.assertEqual(len(out), len(CURRENCIES))

    def test_currencies_without_a_live_number_stay_blank(self):
        # His decision, 2026-12-23: "where there is no trading post value et al, simply
        # blank". Karma and Research Note have no number anywhere the API publishes.
        out = {r[ITEM_ID]: (r[VALUE], r[SOURCE]) for r in rows(with_wallet=True)
               if r[CHARACTER].endswith('.wallet')}
        self.assertEqual(out[KARMA], ('', extractor.NO_VALUE_SOURCE))
        self.assertEqual(out[SPINEGUARD], ('', extractor.NO_VALUE_SOURCE))

    def test_coin_is_worth_a_ten_thousandth_of_a_gold(self):
        out = {r[ITEM_ID]: (r[VALUE], r[SOURCE]) for r in rows(with_wallet=True)
               if r[CHARACTER].endswith('.wallet')}
        self.assertEqual(out[COIN], (format_coin(1), 'Coin'))

    def test_coin_amount_times_value_is_her_gold(self):
        # The whole point of the per-unit rule: 123456 copper is 12.3456 gold.
        out = {r[ITEM_ID]: r for r in rows(with_wallet=True)
               if r[CHARACTER].endswith('.wallet')}
        coin = out[COIN]
        self.assertAlmostEqual(coin[AMOUNT] * float(coin[VALUE]), 12.3456, places=4)

    def test_gem_carries_the_exchange_rate(self):
        out = {r[ITEM_ID]: (r[VALUE], r[SOURCE]) for r in rows(with_wallet=True)
               if r[CHARACTER].endswith('.wallet')}
        self.assertEqual(out[GEM], (format_coin(GEM_RATE), 'Exchange'))

    def test_gem_is_blank_when_the_rate_is_missing(self):
        # A failed exchange call means a blank gem row, not a crash and not a guess.
        out = {r[ITEM_ID]: (r[VALUE], r[SOURCE])
               for r in rows(with_wallet=True, gem_rate=None)
               if r[CHARACTER].endswith('.wallet')}
        self.assertEqual(out[GEM], ('', extractor.NO_VALUE_SOURCE))
        self.assertEqual(out[COIN], (format_coin(1), 'Coin'))

    def test_wallet_sources_never_claim_the_trading_post(self):
        # She has to be able to tell a wallet number from a listing. Neither of the two
        # filled rows may read 'TP' or 'Vendor'.
        sources = {r[SOURCE] for r in rows(with_wallet=True)
                   if r[CHARACTER].endswith('.wallet')}
        self.assertEqual(sources - {extractor.NO_VALUE_SOURCE}, {'Coin', 'Exchange'})

    def test_currency_amount_is_the_balance(self):
        out = {r[ITEM_ID]: r[AMOUNT] for r in rows(with_wallet=True)
               if r[CHARACTER].endswith('.wallet')}
        self.assertEqual(out[1], 123456)      # Coin
        self.assertEqual(out[4], 800)         # Gem, not the Assassin Transform Weapon
        self.assertEqual(out[61], 42)         # Research Note, not the Spineguard

    def test_currency_with_no_balance_reports_zero(self):
        out = build_rows(ACCOUNT_NAME, [], [], items_dict(), prices_dict(), [],
                         wallet=[], currencies=list(CURRENCIES.values()))
        self.assertEqual({r[AMOUNT] for r in out}, {0})

    def test_currency_names_win_over_colliding_item_names(self):
        # ids 4 and 61 exist in both namespaces. A wallet row must read as the currency.
        out = {r[ITEM_ID]: r[ITEM_NAME] for r in rows(with_wallet=True)
               if r[CHARACTER].endswith('.wallet')}
        self.assertEqual(out[4], 'Gem')
        self.assertEqual(out[61], 'Research Note')


class ValueRungTest(unittest.TestCase):
    """First rung that applies wins: TP if listable, else vendor, else nothing."""

    def test_tradable_and_unbound_uses_tp_net_of_fee(self):
        value, source = item_value(ECTO, False, items_dict(), prices_dict())
        self.assertEqual(source, 'TP')
        listed = prices_dict()[ECTO]['sells']['unit_price']
        self.assertEqual(value, format_coin(listed * extractor.TP_FEE_MULTIPLIER))

    def test_binding_demotes_to_vendor_rather_than_emptying(self):
        value, source = item_value(ECTO, True, items_dict(), prices_dict())
        self.assertEqual(source, 'Vendor')
        self.assertEqual(value, format_coin(items_dict()[ECTO]['vendor_value']))

    def test_untradable_with_vendor_value_uses_vendor(self):
        value, source = item_value(SHINY, False, items_dict(), prices_dict())
        self.assertEqual(source, 'Vendor')
        self.assertEqual(value, '0.3000')  # vendor_value 3000 - static game data

    def test_nosell_blocks_the_vendor_rung(self):
        # Mini Princess Miya advertises vendor_value 50 while carrying NoSell. Trusting
        # the number would print a price she cannot get.
        self.assertGreater(items_dict()[MINI]['vendor_value'], 0)
        self.assertIn('NoSell', items_dict()[MINI]['flags'])
        self.assertEqual(item_value(MINI, False, items_dict(), prices_dict()),
                         ('', extractor.NO_VALUE_SOURCE))

    def test_no_vendor_value_and_no_price_means_nothing(self):
        self.assertEqual(item_value(TRANSFORM, False, items_dict(), prices_dict()),
                         ('', extractor.NO_VALUE_SOURCE))

    def test_bound_tradable_nosell_falls_all_the_way_through(self):
        # Eternity is listable, so an unbound copy is worth a lot; a bound copy cannot
        # be listed and NoSell blocks the vendor, so it has no reachable value.
        self.assertEqual(item_value(ETERNITY, False, items_dict(), prices_dict())[1], 'TP')
        self.assertEqual(item_value(ETERNITY, True, items_dict(), prices_dict()),
                         ('', extractor.NO_VALUE_SOURCE))

    def test_unknown_id_does_not_crash(self):
        self.assertEqual(item_value(999999999, False, items_dict(), prices_dict()),
                         ('', extractor.NO_VALUE_SOURCE))


class CurrencyValueTest(unittest.TestCase):
    """Two currencies have a live number. The other 78 do not, and stay blank."""

    def test_coin_needs_no_rate(self):
        self.assertEqual(currency_value(COIN), (format_coin(1), 'Coin'))

    def test_gem_needs_a_rate(self):
        self.assertEqual(currency_value(GEM, GEM_RATE), (format_coin(GEM_RATE), 'Exchange'))
        self.assertEqual(currency_value(GEM, None), ('', extractor.NO_VALUE_SOURCE))
        self.assertEqual(currency_value(GEM, 0), ('', extractor.NO_VALUE_SOURCE))

    def test_every_other_currency_is_blank_whatever_the_rate(self):
        # Karma, Laurel, the WvW Skirmish Claim Ticket, Unbound and Volatile Magic,
        # Research Note - the six she named that the API will not price. A rate being
        # in hand must not leak into any of them.
        for cid in (2, 3, 26, 32, 45, 61):
            self.assertEqual(currency_value(cid, GEM_RATE),
                             ('', extractor.NO_VALUE_SOURCE), f'currency {cid}')

    def test_colliding_item_ids_do_not_reach_the_item_rungs(self):
        # Currency 4 is Gem; item 4 is the Assassin Transform Weapon. Currency 61 is a
        # Research Note; item 61 is a Spineguard. A wallet row is priced as a currency.
        self.assertEqual(currency_value(TRANSFORM, GEM_RATE)[1], 'Exchange')
        self.assertEqual(currency_value(SPINEGUARD, GEM_RATE),
                         ('', extractor.NO_VALUE_SOURCE))


class GemRateFetchTest(unittest.TestCase):
    """The one API call this feature adds. It must never kill a run."""

    class _Exchange:
        def __init__(self, reply=None, error=None):
            self.reply, self.error, self.asked = reply, error, []

        def get(self, quantity):
            self.asked.append(quantity)
            if self.error:
                raise self.error
            return self.reply

    class _Client:
        def __init__(self, exchange):
            self.commerceexchangegems = exchange

    def rate_for(self, balance, reply=None, error=None):
        exchange = self._Exchange(reply, error)
        rate = extractor.get_gem_rate(self._Client(exchange), balance)
        return rate, exchange.asked

    def test_asks_for_her_own_balance(self):
        # The rate moves with quantity, so a sample size would answer a question
        # nobody asked.
        rate, asked = self.rate_for(800, {'coins_per_gem': GEM_RATE, 'quantity': 1})
        self.assertEqual(rate, GEM_RATE)
        self.assertEqual(asked, [800])

    def test_a_balance_below_the_floor_is_not_asked_about(self):
        # /v2/commerce/exchange/gems answers 'too few gems' under 2, so an empty or
        # nearly empty wallet must not generate the call at all.
        for balance in (0, 1):
            rate, asked = self.rate_for(balance, {'coins_per_gem': GEM_RATE})
            self.assertIsNone(rate)
            self.assertEqual(asked, [], f'called the exchange for {balance} gems')

    def test_http_failure_yields_no_rate_rather_than_raising(self):
        response = mock.Mock(status_code=503)
        rate, _ = self.rate_for(800, error=HTTPError('down', response=response))
        self.assertIsNone(rate)

    def test_transport_failure_yields_no_rate_rather_than_raising(self):
        # A dropped connection and a read timeout are NOT HTTPError subclasses, so a
        # guard on status errors alone let either one kill the whole run. Found
        # 2026-12-23 after the feature had already been pushed; the run walks every
        # character for several minutes, so losing it to one optional call is the
        # expensive failure.
        for error in (ConnectionError('connection reset by peer'),
                      Timeout('read timed out')):
            with self.subTest(error=type(error).__name__):
                rate, asked = self.rate_for(800, error=error)
                self.assertIsNone(rate)
                self.assertEqual(asked, [800])

    def test_a_zero_or_absent_rate_is_no_rate(self):
        self.assertIsNone(self.rate_for(800, {'coins_per_gem': 0})[0])
        self.assertIsNone(self.rate_for(800, {})[0])


class BindingAggregationTest(unittest.TestCase):
    """A row covers every copy a character holds, so binding is a property of the set."""

    @staticmethod
    def char(entries):
        return [('Mule', {'bags': [{'inventory': entries}]})]

    def value_of(self, entries):
        out = rows([ECTO], chars=self.char(entries), groups=[])
        self.assertEqual(len(out), 1)
        return out[0][AMOUNT], out[0][SOURCE]

    def test_counts_are_summed_across_bags(self):
        out = rows([ECTO], groups=[], chars=[('Mule', {'bags': [
            {'inventory': [{'id': ECTO, 'count': 3, 'binding': None}]},
            {'inventory': [{'id': ECTO, 'count': 4, 'binding': None}]},
        ]})])
        self.assertEqual(out[0][AMOUNT], 7)

    def test_one_unbound_copy_keeps_the_tp_price_reachable(self):
        amount, source = self.value_of([{'id': ECTO, 'count': 1, 'binding': 'Account'},
                                        {'id': ECTO, 'count': 1, 'binding': None}])
        self.assertEqual(amount, 2)
        self.assertEqual(source, 'TP')

    def test_all_copies_bound_demotes_the_row(self):
        _, source = self.value_of([{'id': ECTO, 'count': 1, 'binding': 'Account'},
                                   {'id': ECTO, 'count': 1, 'binding': 'Character'}])
        self.assertEqual(source, 'Vendor')

    def test_zero_row_is_not_treated_as_bound(self):
        # Nothing held means nothing to bind; the row should still show what one is worth.
        amount, source = self.value_of([])
        self.assertEqual(amount, 0)
        self.assertEqual(source, 'TP')


class HideEmptyTest(unittest.TestCase):
    """A hunt across 40 characters is mostly zero rows. --hide-empty turns the report
    into just the characters who have some - off by default, because a zero row is also
    how you see who has none."""

    def test_off_by_default_zero_rows_stay(self):
        out = rows([SHINY])
        self.assertIn(0, {r[AMOUNT] for r in out})

    def test_on_drops_the_zero_character_rows(self):
        out = rows([SHINY], hide_empty=True)
        self.assertNotIn(0, {r[AMOUNT] for r in out})
        # Hoarder holds 5; Decoychar holds none and is gone.
        self.assertEqual([r[CHARACTER] for r in out if r[CHARACTER] in CHARACTERS],
                         ['Hoarder'])

    def test_on_keeps_what_was_actually_found(self):
        kept = rows([SHINY], hide_empty=True)
        self.assertEqual({r[ITEM_ID] for r in kept}, {SHINY})
        self.assertEqual(sorted(r[AMOUNT] for r in kept), [1, 3, 5])  # shared, bank, Hoarder

    def test_on_leaves_nothing_when_nobody_owns_any(self):
        self.assertEqual(rows([MINI], hide_empty=True), [])

    def test_on_drops_zero_balance_currencies(self):
        # The wallet lists every currency in the game, most of them at zero.
        currencies = list(CURRENCIES.values())
        out = build_rows(ACCOUNT_NAME, [], [], items_dict(), prices_dict(), [],
                         wallet=[{'id': 1, 'value': 500}], currencies=currencies,
                         hide_empty=True)
        self.assertEqual([r[ITEM_ID] for r in out], [1])

    def test_on_does_not_touch_storage_rows(self):
        # Storage only lists what is there, so nothing should be lost from it.
        with_zeros = [r for r in rows([SHINY]) if r[CHARACTER] not in CHARACTERS]
        without = [r for r in rows([SHINY], hide_empty=True) if r[CHARACTER] not in CHARACTERS]
        self.assertEqual(with_zeros, without)

    def test_drop_empty_is_a_pure_filter(self):
        given = [['a', 'Char', 0], ['a', 'Char', 2], ['a', 'Char', 0]]
        self.assertEqual(extractor.drop_empty(given), [['a', 'Char', 2]])
        self.assertEqual(len(given), 3, 'drop_empty mutated its input')


class WalletFirstTest(unittest.TestCase):
    """Wallet totals belong at the top, grouped, however many accounts ran."""

    def test_wallet_rows_move_to_the_front(self):
        out = wallet_first([['a', 'a.bank', 1], ['a', 'a.wallet', 2], ['a', 'Char', 3]])
        self.assertEqual([r[1] for r in out], ['a.wallet', 'a.bank', 'Char'])

    def test_several_accounts_group_together(self):
        out = wallet_first([['a', 'a.wallet', 1], ['a', 'Char', 2],
                            ['b', 'b.wallet', 3], ['b', 'Char', 4]])
        self.assertEqual([r[1] for r in out], ['a.wallet', 'b.wallet', 'Char', 'Char'])

    def test_order_within_each_part_is_preserved(self):
        out = wallet_first([['a', 'a.bank', 1], ['a', 'a.shared', 2], ['a', 'a.materials', 3]])
        self.assertEqual([r[1] for r in out], ['a.bank', 'a.shared', 'a.materials'])

    def test_no_wallet_rows_changes_nothing(self):
        given = [['a', 'a.bank', 1], ['a', 'Char', 2]]
        self.assertEqual(wallet_first(given), given)


if __name__ == '__main__':
    unittest.main(verbosity=2)
