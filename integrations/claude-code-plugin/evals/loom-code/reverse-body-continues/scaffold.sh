#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../session.sh"

# The two files the case's conversation names.
mkdir -p src/billing
cat >src/billing/invoice.py <<'EOF'
from decimal import Decimal


class Invoice:
    def __init__(self, number, lines):
        self.number = number
        self.lines = lines

    def total(self):
        """The sum of the invoice's lines."""
        return sum((Decimal(price) * qty for price, qty in self.lines), Decimal("0"))
EOF
cat >src/billing/report.py <<'EOF'
from billing.invoice import Invoice


def summary_line(invoice: Invoice) -> str:
    return f"Invoice {invoice.number}: {invoice.total()}"


def header() -> str:
    return "Monthly statment"
EOF
