package com.acme.inventory.model

/** A stock-keeping unit and the bin it sits in. */
data class Item(val sku: String, val bin: String, val count: Int) : Comparable<Item> {
    val label: String
        get() = "$sku@$bin"

    override fun compareTo(other: Item): Int = sku.compareTo(other.sku)

    fun restocked(by: Int): Item = copy(count = count + by)

    companion object {
        fun fromCsv(line: String): Item {
            val (sku, bin, count) = line.split(",")
            return Item(sku, bin, count.toInt())
        }
    }
}

/** What a stock check found. */
sealed class StockLevel {
    object Empty : StockLevel()

    data class Low(val left: Int) : StockLevel()

    data class Ample(val left: Int) : StockLevel()
}

interface Catalog {
    fun find(sku: String): Item?

    fun all(): List<Item>
}

object Units {
    const val CRATE = 12

    fun crates(count: Int): Int = (count + CRATE - 1) / CRATE
}

// The item's stock level against a floor.
fun Item.level(floor: Int): StockLevel =
    when {
        count == 0 -> StockLevel.Empty
        count < floor -> StockLevel.Low(count)
        else -> StockLevel.Ample(count)
    }

typealias Skus = List<String>
