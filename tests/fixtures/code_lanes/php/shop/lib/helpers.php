<?php

if (!function_exists('formatMoney')) {
    /** Two decimals after the currency code. */
    function formatMoney(float $amount, string $currency = 'EUR'): string
    {
        return sprintf('%s %.2f', $currency, $amount);
    }
}

function lineTotal(array $line): float
{
    return $line['quantity'] * $line['price'];
}
