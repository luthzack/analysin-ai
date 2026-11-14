"""Position sizing and risk metrics (Decimal arithmetic; money and quantities).

These are calculators, not trading advice: they turn a user's stated risk
parameters into exact quantities and reject inconsistent inputs.
"""

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from enum import StrEnum

from backend.core.errors import ValidationError


class Side(StrEnum):
    LONG = "LONG"
    SHORT = "SHORT"


@dataclass(frozen=True)
class PositionSize:
    quantity: Decimal
    risk_amount: Decimal  # loss if stopped out at `stop`, before fees/slippage
    notional: Decimal
    risk_per_unit: Decimal


def _positive(name: str, value: Decimal) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValidationError(f"{name} must be a positive Decimal")


def _check_stop(side: Side, entry: Decimal, stop: Decimal) -> None:
    if side is Side.LONG and stop >= entry:
        raise ValidationError("For a LONG position the stop must be below entry")
    if side is Side.SHORT and stop <= entry:
        raise ValidationError("For a SHORT position the stop must be above entry")


def position_size(
    *,
    equity: Decimal,
    risk_fraction: Decimal,
    entry: Decimal,
    stop: Decimal,
    side: Side,
    step_size: Decimal | None = None,
    max_notional: Decimal | None = None,
) -> PositionSize:
    """Quantity such that hitting `stop` loses at most equity * risk_fraction.

    Quantity is rounded DOWN to `step_size` (exchange lot size), so the actual
    risk never exceeds the budget. `max_notional` optionally caps exposure.
    """
    for name, v in (("equity", equity), ("entry", entry), ("stop", stop)):
        _positive(name, v)
    _positive("risk_fraction", risk_fraction)
    if risk_fraction > Decimal("1"):
        raise ValidationError("risk_fraction must be <= 1")
    _check_stop(side, entry, stop)

    risk_per_unit = abs(entry - stop)
    quantity = (equity * risk_fraction) / risk_per_unit
    if max_notional is not None:
        _positive("max_notional", max_notional)
        quantity = min(quantity, max_notional / entry)
    if step_size is not None:
        _positive("step_size", step_size)
        quantity = (quantity / step_size).to_integral_value(rounding=ROUND_DOWN) * step_size

    return PositionSize(
        quantity=quantity,
        risk_amount=quantity * risk_per_unit,
        notional=quantity * entry,
        risk_per_unit=risk_per_unit,
    )


def atr_stop(*, entry: Decimal, atr: Decimal, multiple: Decimal, side: Side) -> Decimal:
    _positive("entry", entry)
    _positive("atr", atr)
    _positive("multiple", multiple)
    distance = atr * multiple
    stop = entry - distance if side is Side.LONG else entry + distance
    if stop <= 0:
        raise ValidationError("ATR stop would be at or below zero")
    return stop


def reward_to_risk(*, entry: Decimal, stop: Decimal, target: Decimal, side: Side) -> Decimal:
    for name, v in (("entry", entry), ("stop", stop), ("target", target)):
        _positive(name, v)
    _check_stop(side, entry, stop)
    if (side is Side.LONG and target <= entry) or (side is Side.SHORT and target >= entry):
        raise ValidationError("Target must be on the profitable side of entry")
    return abs(target - entry) / abs(entry - stop)
