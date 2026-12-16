<?php

declare(strict_types=1);

namespace App\Models;

use App\Concerns\HasTotals;
use JsonSerializable;

/**
 * A customer's order and its lines.
 */
final class Order extends Model implements JsonSerializable
{
    use HasTotals;

    /** @var list<array{sku: string, quantity: int, price: float}> */
    private array $lines = [];

    public static function fromLines(int $id, array $lines = []): self
    {
        $order = new Order($id);
        foreach ($lines as $line) {
            $order->addLine($line['sku'], $line['quantity'], $line['price']);
        }
        return $order;
    }

    public function addLine(string $sku, int $quantity, float $price): void
    {
        $this->lines[] = ['sku' => $sku, 'quantity' => $quantity, 'price' => $price];
    }

    public function validate(): bool
    {
        return $this->lines !== [] && $this->subtotal() > 0;
    }

    public function jsonSerialize(): array
    {
        return [
            'id' => $this->getKey(),
            'lines' => $this->lines,
            'total' => formatMoney($this->grandTotal(OrderStatus::Paid->taxRate())),
        ];
    }
}

enum OrderStatus: string
{
    case Draft = 'draft';
    case Paid = 'paid';

    public function taxRate(): float
    {
        return $this === self::Paid ? 0.2 : 0.0;
    }
}

interface Shippable
{
    public function weight(): float;
}
