<?php

require_once __DIR__ . '/lib/helpers.php';
require_once __DIR__ . '/app/Models/Model.php';

$order = App\Models\Order::fromLines(1, [['sku' => 'A-1', 'quantity' => 2, 'price' => 9.5]]);
echo formatMoney($order->grandTotal(0.2)), PHP_EOL;
