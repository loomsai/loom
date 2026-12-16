<?php

namespace App\Http\Controllers;

use App\Models\Order;
use Illuminate\Http\JsonResponse;
use Symfony\Component\Routing\Attribute\Route;

#[Route('/orders')]
class OrderController extends Controller
{
    #[Route('/{id<\d+>}', methods: ['GET'])]
    public function show(int $id): JsonResponse
    {
        $order = Order::fromLines($id);
        if (!$order->validate()) {
            abort(404);
        }
        return response()->json($order->jsonSerialize());
    }

    public function submit(array $input): JsonResponse
    {
        $order = new Order(count($input));
        $order->addLine($input['sku'], (int) $input['quantity'], (float) $input['price']);
        return response()->json(['id' => $order->getKey()], 201);
    }
}
