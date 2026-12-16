package com.acme.inventory

import com.acme.inventory.legacy.LegacyLedger
import com.acme.inventory.model.Catalog
import com.acme.inventory.model.Item
import com.acme.inventory.model.StockLevel
import com.acme.inventory.model.level
import java.time.Clock
import kotlinx.coroutines.flow.Flow

/** Holds the items and keeps the ledger in step. */
class Warehouse(
    private val catalog: Catalog,
    private val ledger: LegacyLedger,
) : Catalog by catalog {
    fun restock(sku: String, by: Int): Item? {
        val item = find(sku) ?: return null
        val next = item.restocked(by)
        record(next)
        return next
    }

    fun shortages(floor: Int): List<Item> = all().filter { it.level(floor) !is StockLevel.Ample }

    private fun record(item: Item) {
        ledger.postEntry(item.sku, item.count)
    }
}

fun interface Alert {
    fun raise(item: Item)
}

fun Warehouse.alertShortages(alert: Alert, floor: Int) {
    shortages(floor).forEach { alert.raise(it) }
}
