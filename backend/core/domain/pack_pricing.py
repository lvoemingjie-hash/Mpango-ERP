"""Pure pricing for one verified case/bottle binding. No stock or payment inputs.

The caller supplies one tenant's active binding, authenticated retailer and
persisted policy, not request-provided prices. Amounts are exact Decimals.
"""
from dataclasses import dataclass
from decimal import Context, Decimal, localcontext
from enum import StrEnum
from uuid import UUID


class PricingMode(StrEnum):
    LEGACY = 'LEGACY'
    EXPLICIT_ONLY = 'EXPLICIT_ONLY'
    ALLOW_CASE_FALLBACK = 'ALLOW_CASE_FALLBACK'
    NO_BOTTLE_SALE = 'NO_BOTTLE_SALE'


class PriceRefused(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class CustomerPrice:
    retailer_id: UUID
    amount: Decimal
    retired: bool = False


@dataclass(frozen=True, slots=True)
class SkuPrice:
    sku_id: UUID
    revision: int
    base: Decimal | None
    override: CustomerPrice | None = None


@dataclass(frozen=True, slots=True)
class PackPrices:
    group_id: UUID
    case: SkuPrice
    bottle: SkuPrice
    bottles_per_case: int
    policy_revision: int
    mode: PricingMode = PricingMode.LEGACY


@dataclass(frozen=True, slots=True)
class ConversionBasis:
    """Compare the entire basis on refresh, even when the amount is unchanged."""
    group_id: UUID
    policy_revision: int
    case_sku_id: UUID
    case_revision: int
    bottle_revision: int
    bottles_per_case: int
    case_price: Decimal
    case_source: str


@dataclass(frozen=True, slots=True)
class PriceLine:
    sku_id: UUID
    quantity: int
    unit_price: Decimal
    subtotal: Decimal
    source: str
    revision: int
    conversion: ConversionBasis | None = None


@dataclass(frozen=True, slots=True)
class PackQuote:
    retailer_id: UUID
    currency: str
    mode: PricingMode
    policy_revision: int
    lines: tuple[PriceLine, ...]
    total: Decimal


def _minor(amount: Decimal, scale: int) -> int:
    if not isinstance(amount, Decimal) or not amount.is_finite() or not 0 < amount <= Decimal('9999999999.99'):
        raise PriceRefused('INVALID_MONEY')
    # Never let the ambient Decimal context round a price into eligibility.
    with localcontext(Context(prec=28)):
        exact = amount.quantize(Decimal(1).scaleb(-scale))
        if exact != amount:
            raise PriceRefused('MONEY_PRECISION')
        return int(exact.scaleb(scale))


def _amount(minor: int, scale: int) -> Decimal:
    if not 0 < minor < 10 ** (10 + scale):
        raise PriceRefused('INVALID_MONEY')
    return Decimal(f'{minor}e-{scale}')


def _explicit(sku: SkuPrice, retailer_id: UUID, scale: int, *, require_base: bool) -> tuple[int, str] | None:
    if require_base and sku.base is None:
        raise PriceRefused('BASE_PRICE_REQUIRED')
    base = _minor(sku.base, scale) if sku.base is not None else None
    override = sku.override
    if override is not None:
        if not isinstance(override.retailer_id, UUID) or type(override.retired) is not bool:
            raise PriceRefused('PRICE_DATA_INTEGRITY_RED')
        if override.retailer_id == retailer_id and not override.retired:
            return _minor(override.amount, scale), 'RETAILER_OVERRIDE'
    return (base, 'BASE_PRICE') if base is not None else None


def price_pack(prices: PackPrices, *, retailer_id: UUID, currency: str,
               cases: int = 0, bottles: int = 0) -> PackQuote:
    """Price the requested sales units atomically; zero quantity omits a line."""
    case, bottle = prices.case, prices.bottle
    ids = (retailer_id, prices.group_id, case.sku_id, bottle.sku_id)
    if (not all(isinstance(key, UUID) for key in ids) or case.sku_id == bottle.sku_id
            or type(prices.bottles_per_case) is not int or not 2 <= prices.bottles_per_case <= 2147483647):
        raise PriceRefused('PACK_BINDING_INVALID')
    if not isinstance(prices.mode, PricingMode) or any(
        type(v) is not int or v < 0 for v in (prices.policy_revision, case.revision, bottle.revision)
    ):
        raise PriceRefused('PACK_PRICING_INVALID')
    if (prices.mode == PricingMode.LEGACY) != (prices.policy_revision == 0):
        raise PriceRefused('PACK_PRICING_INVALID')
    if any(type(q) is not int or not 0 <= q <= 10000 for q in (cases, bottles)) or not (cases or bottles):
        raise PriceRefused('INVALID_QUANTITY')
    if bottles and prices.mode == PricingMode.NO_BOTTLE_SALE:
        raise PriceRefused('BOTTLE_SALE_DISABLED')
    if currency not in ('KES', 'UGX'):
        raise PriceRefused('TENANT_CURRENCY_UNRESOLVED')
    scale = 2 if currency == 'KES' else 0
    loose = None
    if bottles:
        loose = _explicit(bottle, retailer_id, scale, require_base=prices.mode == PricingMode.LEGACY)
        if loose is None and prices.mode != PricingMode.ALLOW_CASE_FALLBACK:
            raise PriceRefused('BOTTLE_PRICE_REQUIRED')

    lines = []
    total = 0
    basis = None
    derive = bottles > 0 and loose is None
    if cases or derive:
        sealed = _explicit(case, retailer_id, scale, require_base=True)
        if sealed is None:
            raise PriceRefused('BASE_PRICE_REQUIRED')
        price, source = sealed
        if cases:
            total = price * cases
            lines.append(PriceLine(case.sku_id, cases, _amount(price, scale), _amount(total, scale),
                                   source, case.revision))
        if derive:
            unit, remainder = divmod(price, prices.bottles_per_case)
            if remainder:
                raise PriceRefused('BOTTLE_PRICE_NOT_EXACT')
            basis = ConversionBasis(prices.group_id, prices.policy_revision, case.sku_id, case.revision,
                                    bottle.revision, prices.bottles_per_case, _amount(price, scale), source)
            loose = unit, 'DERIVED_RETAILER_CASE' if source == 'RETAILER_OVERRIDE' else 'DERIVED_BASE_CASE'
    if loose is not None:
        price, source = loose
        subtotal = price * bottles
        lines.append(PriceLine(bottle.sku_id, bottles, _amount(price, scale), _amount(subtotal, scale),
                               source, bottle.revision, basis))
        total += subtotal
    return PackQuote(retailer_id, currency, prices.mode, prices.policy_revision, tuple(lines), _amount(total, scale))
