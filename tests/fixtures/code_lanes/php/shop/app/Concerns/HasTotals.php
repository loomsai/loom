<?php

namespace App\Concerns;

/** Sums the lines of whatever uses it. */
trait HasTotals
{
    public function subtotal(): float
    {
        return array_sum(array_map(fn (array $line) => lineTotal($line), $this->lines));
    }

    public function grandTotal(float $taxRate): float
    {
        return $this->subtotal() * (1 + $taxRate);
    }
}
