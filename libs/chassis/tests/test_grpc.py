from decimal import Decimal

import pytest

from chassis.grpc import from_money, to_money


@pytest.mark.parametrize("amount", ["355.58", "0.0001", "10000", "-12.3456", "0", "123456789.123456789"])
def test_money_round_trip_is_exact(amount):
    assert from_money(to_money(Decimal(amount))) == Decimal(amount)


def test_money_fields():
    money = to_money(Decimal("355.58"))
    assert (money.currency_code, money.units, money.nanos) == ("USD", 355, 580_000_000)
    negative = to_money(Decimal("-1.5"))
    assert (negative.units, negative.nanos) == (-1, -500_000_000)  # same sign, as the type requires
