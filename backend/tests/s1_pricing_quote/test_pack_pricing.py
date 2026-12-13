"""Synthetic contract for a single explicit binding; no database or HTTP writes."""
from dataclasses import replace
from decimal import Decimal, localcontext
from uuid import UUID

import pytest

from core.domain.pack_pricing import (
    ConversionBasis, CustomerPrice, PackPrices, PriceRefused, PricingMode, SkuPrice, price_pack,
)

CUSTOMER, OTHER, GROUP, CASE, BOTTLE = (UUID(int=i) for i in range(1, 6))
BASE = PackPrices(GROUP, SkuPrice(CASE, 7, Decimal(120)), SkuPrice(BOTTLE, 3, None), 12, 0)
AUTO = replace(BASE, mode=PricingMode.ALLOW_CASE_FALLBACK, policy_revision=2)
EXPLICIT = replace(BASE, mode=PricingMode.EXPLICIT_ONLY, policy_revision=1)


def quote(prices, *, currency='KES', cases=0, bottles=1, customer=CUSTOMER):
    return price_pack(prices, retailer_id=customer, currency=currency, cases=cases, bottles=bottles)


def refused(code, prices, **kwargs):
    with pytest.raises(PriceRefused) as exc:
        quote(prices, **kwargs)
    assert exc.value.code == code


@pytest.mark.parametrize('case_override,base,override,unit,source,total', [
    (None, None, None, 10, 'DERIVED_BASE_CASE', 150),
    (108, None, None, 9, 'DERIVED_RETAILER_CASE', 135),
    (None, 12, None, 12, 'BASE_PRICE', 156),
    (108, 12, None, 12, 'BASE_PRICE', 144),
    (108, 12, 11, 11, 'RETAILER_OVERRIDE', 141),
    (108, None, 11, 11, 'RETAILER_OVERRIDE', 141),
])
def test_mixed_order(case_override, base, override, unit, source, total):
    case = replace(AUTO.case, override=CustomerPrice(CUSTOMER, Decimal(case_override))) if case_override else AUTO.case
    bottle = replace(AUTO.bottle, base=Decimal(base) if base else None,
                     override=CustomerPrice(CUSTOMER, Decimal(override)) if override else None)
    result = quote(replace(AUTO, case=case, bottle=bottle), cases=1, bottles=3)
    sealed, loose = result.lines
    assert (sealed.sku_id, sealed.quantity) == (CASE, 1)
    assert sealed.unit_price == sealed.subtotal == (case_override or 120)
    assert (loose.sku_id, loose.quantity, loose.unit_price, loose.subtotal) == (BOTTLE, 3, unit, 3 * unit)
    assert loose.source == source and str(result.total) == f'{total}.00'
    assert (result.retailer_id, result.currency, result.mode, result.policy_revision) == (CUSTOMER, 'KES', AUTO.mode, 2)
    if source.startswith('DERIVED'):
        assert loose.conversion == ConversionBasis(GROUP, 2, CASE, 7, 3, 12, sealed.unit_price, sealed.source)
    else:
        assert loose.conversion is None


def test_only_explicit_opt_in_can_activate_override_without_base():
    bottle = replace(BASE.bottle, override=CustomerPrice(CUSTOMER, Decimal(11)))
    assert BASE.mode == PricingMode.LEGACY
    refused('BASE_PRICE_REQUIRED', replace(BASE, bottle=bottle))
    refused('BOTTLE_PRICE_REQUIRED', EXPLICIT)
    assert quote(replace(EXPLICIT, bottle=bottle)).total == 11
    with_base = replace(bottle, base=Decimal(12))
    assert quote(replace(BASE, bottle=with_base)).total == 11
    disabled = replace(BASE, mode=PricingMode.NO_BOTTLE_SALE, policy_revision=1, bottle=with_base)
    refused('BOTTLE_SALE_DISABLED', disabled, cases=1)
    assert quote(disabled, cases=1, bottles=0).total == 120


def test_retired_and_other_customers_prices_do_not_participate():
    case = replace(AUTO.case, override=CustomerPrice(OTHER, Decimal(108)))
    bottle = replace(AUTO.bottle, override=CustomerPrice(OTHER, Decimal(11)))
    prices = replace(AUTO, case=case, bottle=bottle)
    assert quote(prices, cases=1, bottles=3).total == 150
    assert quote(prices, cases=1, bottles=3, customer=OTHER).total == 141
    retired = CustomerPrice(CUSTOMER, Decimal('0.001'), retired=True)
    assert quote(replace(AUTO, case=replace(case, override=retired),
                         bottle=replace(bottle, override=retired))).lines[0].source == 'DERIVED_BASE_CASE'


@pytest.mark.parametrize('currency', ['KES', 'UGX'])
def test_non_divisible_customer_case_never_uses_divisible_base_or_rounds(currency):
    case = replace(AUTO.case, override=CustomerPrice(CUSTOMER, Decimal(100)))
    prices = replace(AUTO, case=case)
    refused('BOTTLE_PRICE_NOT_EXACT', prices, currency=currency, bottles=3)
    refused('BOTTLE_PRICE_NOT_EXACT', replace(AUTO, case=replace(AUTO.case, base=Decimal(100))),
            currency=currency, cases=1)
    explicit = replace(prices, bottle=replace(AUTO.bottle, base=Decimal(10)))
    assert quote(explicit, currency=currency, cases=1, bottles=3).total == 130


def test_case_contract_is_not_relaxed_or_required_for_independent_bottle():
    case = SkuPrice(CASE, 9, None, CustomerPrice(CUSTOMER, Decimal(108)))
    prices = replace(AUTO, case=case)
    refused('BASE_PRICE_REQUIRED', prices, cases=1, bottles=0)
    refused('BASE_PRICE_REQUIRED', prices)
    assert quote(replace(prices, bottle=replace(AUTO.bottle, base=Decimal(12)))).total == 12


@pytest.mark.parametrize('bad', [Decimal(0), Decimal(-1), Decimal('NaN'), Decimal('Infinity'),
                                 Decimal('10000000000'), 108.0, True])
def test_invalid_prices_do_not_fall_through(bad):
    invalid = CustomerPrice(CUSTOMER, bad)
    refused('INVALID_MONEY', replace(AUTO, bottle=replace(AUTO.bottle, base=bad)))
    refused('INVALID_MONEY', replace(AUTO, bottle=replace(AUTO.bottle, base=Decimal(12), override=invalid)))
    refused('INVALID_MONEY', replace(AUTO, case=replace(AUTO.case, override=invalid)))


def test_minor_units_and_precision_are_exact_regardless_of_decimal_context():
    with localcontext() as ctx:
        ctx.prec = 2
        prices = replace(AUTO, case=replace(AUTO.case, base=Decimal('10.080')))
        assert str(quote(prices).total) == '0.84'
        assert str(quote(prices, cases=1, bottles=3).total) == '12.60'
        refused('MONEY_PRECISION', prices, currency='UGX')
        refused('MONEY_PRECISION', replace(AUTO, bottle=replace(AUTO.bottle, base=Decimal('10.001'))))
        assert str(quote(AUTO, currency='UGX').total) == '10'
        refused('BOTTLE_PRICE_NOT_EXACT', replace(AUTO, case=replace(AUTO.case, base=Decimal('0.01'))))


def test_subtotal_and_combined_storage_limits():
    prices = replace(AUTO, bottle=replace(AUTO.bottle, base=Decimal('9999999999.99')))
    assert quote(prices).total == Decimal('9999999999.99')
    refused('INVALID_MONEY', prices, bottles=2)
    refused('INVALID_MONEY', prices, cases=1)
    refused('TENANT_CURRENCY_UNRESOLVED', prices, currency='USD')


def test_derived_dependency_detects_aba_but_independent_price_has_no_case_dependency():
    before = quote(AUTO).lines[0]
    changed = replace(AUTO.case, revision=9)
    for prices in (replace(AUTO, case=changed), replace(AUTO, policy_revision=4),
                   replace(AUTO, bottle=replace(AUTO.bottle, revision=5))):
        after = quote(prices).lines[0]
        assert before.unit_price == after.unit_price and before.conversion != after.conversion
    independent = replace(AUTO, bottle=replace(AUTO.bottle, base=Decimal(12)))
    assert quote(independent) == quote(replace(independent, case=changed))


@pytest.mark.parametrize('quantity', [-1, 0, 10001, True, 1.0])
def test_no_empty_or_invalid_quantities(quantity):
    refused('INVALID_QUANTITY', AUTO, bottles=quantity)


@pytest.mark.parametrize('mode', list(PricingMode))
def test_revision_zero_is_reserved_for_legacy(mode):
    legacy = mode == PricingMode.LEGACY
    prices = replace(BASE, mode=mode, policy_revision=0 if legacy else 1)
    assert quote(prices, cases=1, bottles=0).policy_revision == prices.policy_revision
    if mode == PricingMode.ALLOW_CASE_FALLBACK:
        assert quote(prices).total == 10
    invalid = replace(prices, policy_revision=2 if legacy else 0)
    refused('PACK_PRICING_INVALID', invalid)
    refused('PACK_PRICING_INVALID', invalid, cases=1, bottles=0)


def test_binding_and_policy_must_be_valid():
    refused('PACK_BINDING_INVALID', replace(AUTO, group_id=None))
    refused('PACK_BINDING_INVALID', replace(AUTO, bottle=AUTO.case))
    refused('PACK_BINDING_INVALID', replace(AUTO, bottles_per_case=1))
    refused('PACK_PRICING_INVALID', replace(AUTO, policy_revision=-1))
    refused('PACK_PRICING_INVALID', replace(AUTO, case=replace(AUTO.case, revision=None)))
    refused('PACK_PRICING_INVALID', replace(AUTO, mode='unknown'))


def test_invalid_customer_data_cannot_silently_select_base():
    override = CustomerPrice(CUSTOMER, Decimal('108.01'))
    prices = replace(AUTO, case=replace(AUTO.case, override=override))
    refused('MONEY_PRECISION', prices, currency='UGX')
    for invalid in (replace(override, retailer_id=None), replace(override, retired=None)):
        refused('PRICE_DATA_INTEGRITY_RED', replace(AUTO, case=replace(AUTO.case, override=invalid)))
