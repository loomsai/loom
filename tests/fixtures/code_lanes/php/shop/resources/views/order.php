<!doctype html>
<html>
<body>
<?php /** @var \App\Models\Order $order */ ?>
<h1>Order <?= htmlspecialchars((string) $order->getKey()) ?></h1>
<ul>
<?php foreach ($order->jsonSerialize()['lines'] as $line): ?>
    <li><?= $line['sku'] ?>: <?= formatMoney(lineTotal($line)) ?></li>
<?php endforeach; ?>
</ul>
</body>
</html>
