package com.acme.lib;

import java.util.List;

public final class Util {

    private Util() {}

    public static String join(List<String> parts) {
        return String.join(",", parts);
    }
}
