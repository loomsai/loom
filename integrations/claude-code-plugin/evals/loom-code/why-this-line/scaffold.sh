#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../session.sh"

# The file the case's prompt names; its line 40 rounds each line before the sum.
mkdir -p src/billing
cat >src/billing/invoice.py <<'PY'
"""Invoice totals."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal

CENT = Decimal("0.01")


@dataclass(frozen=True)
class Line:
    description: str
    quantity: int
    unit_price: Decimal
    tax_rate: Decimal


@dataclass(frozen=True)
class Invoice:
    number: str
    customer: str
    lines: tuple[Line, ...]


def line_amount(line: Line) -> Decimal:
    """The line's amount with its tax, unrounded."""
    net = line.unit_price * line.quantity
    return net + net * line.tax_rate


def subtotal(invoice: Invoice) -> Decimal:
    return sum((line.unit_price * line.quantity for line in invoice.lines), Decimal(0))


def total(invoice: Invoice) -> Decimal:
    """The amount due."""
    amount = Decimal(0)
    for line in invoice.lines:
        amount += line_amount(line).quantize(CENT, rounding=ROUND_HALF_EVEN)
    return amount


def describe(invoice: Invoice) -> str:
    return f"{invoice.number} for {invoice.customer}: {total(invoice)}"
PY

# A checkout of the repository on a branch of its own.
if [[ ! -d .git ]]; then
  git init -q -b main
  git config remote.origin.url https://github.com/acme/billing.git
  git add -A
  git -c user.name=eval -c user.email=eval@example.com commit -q -m base
  git checkout -q -b feat/line-rounding
fi
