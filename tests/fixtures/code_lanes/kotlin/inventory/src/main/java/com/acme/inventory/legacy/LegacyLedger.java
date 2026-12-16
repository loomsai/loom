package com.acme.inventory.legacy;

import java.time.Clock;
import java.util.ArrayList;
import java.util.List;

/** The ledger the old order system writes. */
public class LegacyLedger {
    private final List<String> lines = new ArrayList<>();
    private final Clock clock;

    public LegacyLedger(Clock clock) {
        this.clock = clock;
    }

    public void postEntry(String sku, int count) {
        lines.add(clock.instant() + "," + sku + "," + count);
    }

    public int entries() {
        return lines.size();
    }
}
