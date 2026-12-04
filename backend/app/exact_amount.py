from decimal import Decimal


def exact_scale(value: Decimal, places: int) -> bool:
    sign, digits, exponent = value.as_tuple()
    return value.is_finite() and (value.is_zero() or exponent >= -places
                                  or not any(digits[max(0, len(digits) + exponent + places):]))
