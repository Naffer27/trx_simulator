"""Frozen entitlements for the Money demo catalogue. No live feed switches here."""
from market_data.expansion_catalog import EXPANSION_SYMBOLS

DEMO_CODES = ("demo-standard", "demo-ecn")
DEMO_LEVERAGE = 500
DEMO_SYMBOLS = EXPANSION_SYMBOLS | frozenset({
    "EUR/USD", "GBP/USD", "USD/JPY", "AUD/USD", "USD/CAD", "USD/CHF", "NZD/USD",
    "BTCUSD", "ETHUSD", "XAG/USD", "XAU/USD",
})


def has_demo_catalogue(symbols):
    """Only recognize an exact server-issued snapshot, never a partial list."""
    return (
        isinstance(symbols, list)
        and len(symbols) == len(DEMO_SYMBOLS)
        and all(isinstance(s, str) for s in symbols)
        and frozenset(symbols) == DEMO_SYMBOLS
    )
