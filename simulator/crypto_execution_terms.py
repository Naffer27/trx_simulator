"""Immutable spot-crypto execution terms attached by the opening transaction.

Only authoritative opening transactions may attach a snapshot. A missing
snapshot means legacy behaviour, never opt-in to new fees on close. Funding
and quote generation stay outside this module; no Liquid swap rate is assumed.
All amounts here are USD and all rates are fractions (0.00035 = 0.035%).
"""
from dataclasses import dataclass, asdict
from decimal import Decimal, ROUND_HALF_EVEN
from market_data.expansion_catalog import EXPANSION_SYMBOLS, ALL_FX_CROSSES as FX_CROSSES, leverage_cap


class InvalidExecutionTerms(ValueError):
    pass


def positive(value):
    try:
        number = Decimal(str(value))
    except Exception as exc:
        raise InvalidExecutionTerms('Invalid numeric input') from exc
    if not number.is_finite() or number <= 0:
        raise InvalidExecutionTerms('Expected a positive finite value')
    return number


@dataclass(frozen=True)
class CryptoExecutionTerms:
    version: int
    symbol: str
    contract_size: str
    opening_rate: str
    closing_rate: str
    opening_per_lot: str
    funding_policy: str = 'existing'
    effective_leverage: int | None = None

    def __post_init__(self):
        if type(self.version) is not int or self.version not in (1, 2, 3, 4, 5, 6):
            raise InvalidExecutionTerms('Unsupported terms version')
        supported = (EXPANSION_SYMBOLS if self.version == 6 else
            ('USD/CAD', 'USD/CHF', 'NZD/USD', 'XAG/USD') if self.version == 5 else
            ('BTCUSD', 'ETHUSD', 'EUR/USD', 'XAU/USD') if self.version == 4 else
            ('BTCUSD', 'ETHUSD'))
        if self.symbol not in supported:
            raise InvalidExecutionTerms('Unsupported symbol for terms version')
        if self.version == 6:
            if type(self.effective_leverage) is not int or not 1 <= self.effective_leverage <= leverage_cap(self.symbol):
                raise InvalidExecutionTerms('Invalid frozen v6 leverage')
        elif self.version == 5:
            cap = 200 if self.symbol == 'XAG/USD' else 500
            if type(self.effective_leverage) is not int or not 1 <= self.effective_leverage <= cap:
                raise InvalidExecutionTerms('Invalid frozen expansion leverage')
        elif self.version == 3:
            if self.symbol != 'ETHUSD' or type(self.effective_leverage) is not int or not 1 <= self.effective_leverage <= 100:
                raise InvalidExecutionTerms('Invalid frozen ETH leverage')
        elif self.version == 4:
            cap = {'BTCUSD': 100, 'ETHUSD': 100, 'EUR/USD': 500, 'XAU/USD': 200}[self.symbol]
            if type(self.effective_leverage) is not int or not 1 <= self.effective_leverage <= cap:
                raise InvalidExecutionTerms('Invalid frozen instrument leverage')
        elif self.effective_leverage is not None:
            raise InvalidExecutionTerms('Legacy leverage must remain unchanged')
        positive(self.contract_size)
        for value in (self.opening_rate, self.closing_rate, self.opening_per_lot):
            try:
                d = Decimal(value)
            except Exception as exc:
                raise InvalidExecutionTerms('Invalid fee') from exc
            if not d.is_finite() or d < 0:
                raise InvalidExecutionTerms('Invalid fee')
        if self.funding_policy != 'existing':
            raise InvalidExecutionTerms('Funding changes are outside this proposal')

    def snapshot(self):
        result = asdict(self)
        if self.effective_leverage is None:
            result.pop('effective_leverage')
        return result

    def commission(self, lots, execution_price, *, closing=False):
        lots, price = positive(lots), positive(execution_price)
        rate = Decimal(self.closing_rate if closing else self.opening_rate)
        per_lot = Decimal('0') if closing else Decimal(self.opening_per_lot)
        # Legacy resolver gives per-lot commission precedence over percentage.
        fee = lots * per_lot if per_lot else lots * positive(self.contract_size) * price * rate
        if self.version == 5 and not per_lot and self.symbol in ('USD/CAD', 'USD/CHF'):
            fee /= price
        if self.version == 6 and self.symbol in FX_CROSSES and not per_lot and rate:
            from .fx_conversion import quote_amount_usd
            fee = quote_amount_usd(self.symbol, fee)
        return fee.quantize(Decimal('0.01'), rounding=ROUND_HALF_EVEN)

    def quote_pnl(self, side, lots, entry_price, exit_price):
        if side.upper() not in ('BUY', 'SELL'):
            raise InvalidExecutionTerms('Invalid position side')
        delta = positive(exit_price) - positive(entry_price)
        return delta * positive(lots) * positive(self.contract_size) * (1 if side.upper() == 'BUY' else -1)

    def notional(self, lots, price):
        return positive(lots) * positive(price) * positive(self.contract_size)


def proposed_spot_terms(symbol):
    """Explicit preparation only; importing this function enables nothing."""
    if symbol not in ('BTCUSD', 'ETHUSD'):
        raise InvalidExecutionTerms('Unsupported spot instrument')
    return CryptoExecutionTerms(2, symbol, '1' if symbol == 'BTCUSD' else '20',
                                '0.00035', '0.00035', '0')


def recover_terms(snapshot, *, symbol, legacy_contract_size, legacy_opening_rate,
                  legacy_opening_per_lot):
    """Recover recorded conditions; never infer new terms from today's config.

    Explicit legacy inputs must be taken from the pre-change configuration.
    Corrupt snapshots block the caller rather than silently using another fee.
    """
    if snapshot is None:
        return CryptoExecutionTerms(1, symbol, str(legacy_contract_size),
                                    str(legacy_opening_rate), '0', str(legacy_opening_per_lot))
    if not isinstance(snapshot, dict):
        raise InvalidExecutionTerms('Invalid stored execution terms')
    try:
        terms = CryptoExecutionTerms(**snapshot)
    except (TypeError, ValueError) as exc:
        raise InvalidExecutionTerms('Invalid stored execution terms') from exc
    if terms.symbol != symbol:
        raise InvalidExecutionTerms('Position and terms symbol mismatch')
    return terms


def may_merge(existing, incoming):
    """Never average positions with different contracts or charging policies."""
    return existing == incoming
