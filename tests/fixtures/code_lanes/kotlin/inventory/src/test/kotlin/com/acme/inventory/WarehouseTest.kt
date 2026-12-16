package com.acme.inventory

import com.acme.inventory.legacy.LegacyLedger
import com.acme.inventory.model.Catalog
import com.acme.inventory.model.Item
import java.time.Clock
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Test

class WarehouseTest {
    private val ledger = LegacyLedger(Clock.systemUTC())

    private fun warehouse(vararg items: Item): Warehouse =
        Warehouse(InMemoryCatalog(items.toList()), ledger)

    @Test
    fun `restock adds to the count and posts to the ledger`() {
        val restocked = warehouse(Item("A-1", "B2", 3)).restock("A-1", 9)
        assertEquals(12, restocked?.count)
        assertEquals(1, ledger.entries())
    }
}

private class InMemoryCatalog(private val items: List<Item>) : Catalog {
    override fun find(sku: String): Item? = items.firstOrNull { it.sku == sku }

    override fun all(): List<Item> = items
}
