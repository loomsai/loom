// The file's package is not reflected in its directories, as Kotlin allows
package com.acme.inventory.report

import com.acme.inventory.Warehouse
import com.acme.inventory.model.Item

/** Reads a stock sheet and lists what runs short, one line per item. */
fun shortageReport(warehouse: Warehouse, sheet: List<String>, floor: Int): List<String> {
    val items = sheet.map { Item.fromCsv(it) }
    return warehouse.shortages(floor).map { "${it.sku}: ${it.count} left of ${items.size}" }
}
