<?php

declare(strict_types=1);

namespace App\Models;

/**
 * The base of every stored record: an id and the attributes it was built from.
 */
abstract class Model
{
    protected array $attributes = [];

    public function __construct(protected int $id)
    {
    }

    public function getKey(): int
    {
        return $this->id;
    }

    abstract public function validate(): bool;

    protected function fill(array $attributes): static
    {
        $this->attributes = $attributes;
        return $this;
    }
}
