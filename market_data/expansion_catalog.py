"""Opt-in batch verified against Liquid Market List on 2026-11-19.

Contract units are per LOT, not per coin. Keep SOL's legacy registry contract
unchanged; v6 execution snapshots supply its new contract only at opening.
"""
import os

SIXTEEN_ENABLED = os.getenv('MONEY_WATCHLIST_SIXTEEN_ENABLED', '') == '1'
CRYPTO_SIX_ENABLED = SIXTEEN_ENABLED or os.getenv('MONEY_CRYPTO_SIX_ENABLED', '') == '1'
FX_CROSSES = ('EUR/GBP', 'EUR/JPY', 'GBP/JPY', 'AUD/JPY', 'EUR/AUD',
              'EUR/CAD', 'EUR/CHF', 'AUD/CAD', 'AUD/CHF', 'NZD/JPY')
# contract, leverage cap, tick, pip, decimals, magnitude reference
CRYPTO_ADDITIONS = {
    'SOLUSD': (1000, 100, .001, .01, 3, 100),
    'LTCUSD': (300, 30, .01, .001, 2, 60),
    'XRPUSD': (10000, 50, .00001, .0001, 5, 1.3),
    'ADAUSD': (200000, 30, .0001, .001, 4, .15),
    'DOGEUSD': (300000, 50, .00001, .0001, 5, .08),
    'BCHUSD': (100, 30, .001, 1, 3, 400),
}
SIXTEEN_SYMBOLS = frozenset(FX_CROSSES) | CRYPTO_ADDITIONS.keys()
ACTIVE_ADDITIONS = (frozenset(FX_CROSSES) if SIXTEEN_ENABLED else frozenset()) | (frozenset(CRYPTO_ADDITIONS) if CRYPTO_SIX_ENABLED else frozenset())
CONVERSION_PAIRS = {'GBP': 'GBP/USD', 'JPY': 'USD/JPY', 'AUD': 'AUD/USD',
                    'CAD': 'USD/CAD', 'CHF': 'USD/CHF'}

def conversion_dependency(symbol):
    return CONVERSION_PAIRS[symbol.split('/')[1]] if symbol in FX_CROSSES else None

def leverage_cap(symbol):
    return 500 if symbol in FX_CROSSES else CRYPTO_ADDITIONS[symbol][1]
