package com.acme

class Item(val id: Long) {
    constructor() : this(0)

    fun price(): Long = id

    companion object {
        fun of(id: Long) = Item(id)
    }
}
