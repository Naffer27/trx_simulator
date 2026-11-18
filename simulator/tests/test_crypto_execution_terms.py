"""Offline candidate-policy checks. No database, wallet, feed or VPS access."""
import json
import unittest
from decimal import Decimal
from dataclasses import FrozenInstanceError
from simulator.crypto_execution_terms import (
    InvalidExecutionTerms, proposed_spot_terms, recover_terms, may_merge,
)


class CryptoExecutionTermsTests(unittest.TestCase):
    def old(self, symbol='ETHUSD', snapshot=None):
        return recover_terms(snapshot, symbol=symbol, legacy_contract_size='1',
                             legacy_opening_rate='0', legacy_opening_per_lot='7')

    def test_old_ecn_opens_at_seven_per_lot(self):
        self.assertEqual(self.old().commission('.01', '1800'), Decimal('.07'))

    def test_old_position_still_closes_free_after_new_policy_created(self):
        proposed_spot_terms('ETHUSD')
        self.assertEqual(self.old().commission('.01', '1900', closing=True), Decimal('0'))

    def test_old_eth_pnl_keeps_one_coin_contract(self):
        self.assertEqual(self.old().quote_pnl('BUY', '.01', '1800', '1900'), Decimal('1'))

    def test_new_eth_pnl_uses_twenty_coin_contract(self):
        self.assertEqual(proposed_spot_terms('ETHUSD').quote_pnl('BUY', '.01', '1800', '1900'), Decimal('20'))

    def test_new_eth_open_and_close_use_their_own_fill_prices(self):
        terms = proposed_spot_terms('ETHUSD')
        self.assertEqual(terms.commission('.01', '1823.13'), Decimal('.13'))
        self.assertEqual(terms.commission('.01', '1761.80', closing=True), Decimal('.12'))

    def test_new_btc_both_sides(self):
        terms = proposed_spot_terms('BTCUSD')
        self.assertEqual(terms.commission('.01', '63131'), Decimal('.22'))
        self.assertEqual(terms.commission('.01', '64000', closing=True), Decimal('.22'))

    def test_close_charges_only_closed_quantity(self):
        terms = proposed_spot_terms('ETHUSD')
        self.assertEqual(terms.commission('.01', '2000', closing=True), Decimal('.14'))
        self.assertEqual(terms.commission('.02', '2000', closing=True), Decimal('.28'))

    def test_notional_matches_same_exposure_across_policies(self):
        self.assertEqual(self.old().notional('.20', '1800'),
                         proposed_spot_terms('ETHUSD').notional('.01', '1800'))

    def test_sell_pnl(self):
        self.assertEqual(proposed_spot_terms('ETHUSD').quote_pnl('SELL', '.01', '1800', '1900'), Decimal('-20'))

    def test_snapshot_survives_reload(self):
        terms = proposed_spot_terms('ETHUSD')
        stored = json.loads(json.dumps(terms.snapshot()))
        self.assertEqual(self.old(snapshot=stored), terms)

    def test_conditions_immutable(self):
        terms = proposed_spot_terms('ETHUSD')
        with self.assertRaises(FrozenInstanceError):
            terms.contract_size = '1'

    def test_cannot_net_legacy_with_new_contract(self):
        self.assertFalse(may_merge(self.old(), proposed_spot_terms('ETHUSD')))

    def test_same_policy_may_net(self):
        self.assertTrue(may_merge(proposed_spot_terms('ETHUSD'), proposed_spot_terms('ETHUSD')))

    def test_bad_snapshot_does_not_fall_back_to_new_conditions(self):
        for snapshot in ({}, {'version': 77}, [], 'bad'):
            with self.subTest(snapshot=snapshot), self.assertRaises(InvalidExecutionTerms):
                self.old(snapshot=snapshot)

    def test_wrong_symbol_snapshot_rejected(self):
        with self.assertRaises(InvalidExecutionTerms):
            self.old(snapshot=proposed_spot_terms('BTCUSD').snapshot())

    def test_invalid_quantity_price_rejected(self):
        for bad in ('NaN', 'Infinity', '0', '-1', 'invalid'):
            with self.subTest(bad=bad), self.assertRaises(InvalidExecutionTerms):
                proposed_spot_terms('ETHUSD').commission(bad, '1800')
            with self.subTest(price=bad), self.assertRaises(InvalidExecutionTerms):
                proposed_spot_terms('ETHUSD').commission('.01', bad)

    def test_no_unverified_swap_or_perpetual_policy(self):
        self.assertEqual(proposed_spot_terms('BTCUSD').funding_policy, 'existing')
        with self.assertRaises(InvalidExecutionTerms):
            proposed_spot_terms('ETHUSDTPERP')
