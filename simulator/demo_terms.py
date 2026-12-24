"""Frozen entitlements for the Money demo catalogue. No live feed switches here."""
from market_data.expansion_catalog import EXPANSION_SYMBOLS

DEMO_CODES = ("demo-standard", "demo-ecn")
DEMO_LEVERAGE = 500
DEMO_SYMBOLS = EXPANSION_SYMBOLS | frozenset({
    "EUR/USD", "GBP/USD", "USD/JPY", "AUD/USD", "USD/CAD", "USD/CHF", "NZD/USD",
    "BTCUSD", "ETHUSD", "XAG/USD", "XAU/USD",
})


# Keep the exact first issuance even when a later release adds a symbol.
_DEMO_V1 = frozenset((
    "ADAUSD AUD/CAD AUD/CHF AUD/JPY AUD/NZD AUD/USD BCHUSD "
    "BTCUSD CAD/CHF CAD/JPY CHF/JPY DOGEUSD ETHUSD EUR/AUD "
    "EUR/CAD EUR/CHF EUR/GBP EUR/JPY EUR/NZD EUR/USD GBP/AUD "
    "GBP/CAD GBP/CHF GBP/JPY GBP/NZD GBP/USD LTCUSD NZD/CAD "
    "NZD/CHF NZD/JPY NZD/USD SOLUSD USD/CAD USD/CHF USD/JPY "
    "XAG/USD XAU/USD XRPUSD "
).split())


def has_demo_catalogue(symbols):
    """Recognize exact server-issued sets only, including legacy versions."""
    if not isinstance(symbols, list) or not all(isinstance(s, str) for s in symbols):
        return False
    unique = frozenset(symbols)
    return len(unique) == len(symbols) and unique in (_DEMO_V1, DEMO_SYMBOLS)
