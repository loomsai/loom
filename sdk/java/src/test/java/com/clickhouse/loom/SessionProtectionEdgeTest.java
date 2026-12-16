package com.clickhouse.loom;

import static org.junit.jupiter.api.Assertions.assertTimeoutPreemptively;

import com.clickhouse.loom.SessionProtectionVectorsTest.Repeat;
import java.time.Duration;
import java.util.List;
import java.util.stream.Stream;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;

/**
 * Answers on which JSON and text decoders differ and that the shared file does not hold, each
 * with the one outcome the client gives it: an overlong UTF-8 form, a key written twice, a first
 * value of such a key nested past the depth bound, a long string, a long name and a long integer.
 */
class SessionProtectionEdgeTest {
  private static Arguments row(String name, String expect, Object... parts) {
    return Arguments.of(name, expect, List.of(parts));
  }

  private static Repeat times(String unit, int count) {
    return new Repeat(unit, count);
  }

  static Stream<Arguments> rows() {
    return Stream.of(
        row("utf8-overlong", "refused", "{\"note\":\"", 0xc0, 0x80, "\"}"),
        row("repeated-key-last-false", "clean", "{\"mirrored\":true,\"mirrored\":false}"),
        row("repeated-key-last-true", "mirrored", "{\"mirrored\":false,\"mirrored\":true}"),
        // The depth is bounded while the answer is parsed, so every value of a key written
        // twice counts.
        row(
            "repeated-key-first-value-nested-513",
            "refused",
            "{\"a\":",
            times("[", 512),
            times("]", 512),
            ",\"a\":0}"),
        row(
            "string-20000001-characters",
            "clean",
            "{\"note\":\"",
            times("x", 20_000_001),
            "\"}"),
        row("name-50001-characters", "clean", "{\"", times("k", 50_001), "\":1}"));
  }

  @ParameterizedTest(name = "{0}")
  @MethodSource("rows")
  void theAnswerHasItsOneOutcome(String name, String expect, List<Object> parts) {
    SessionProtectionVectorsTest.judge(expect, SessionProtectionVectorsTest.join(parts));
  }

  /** A long integer costs time in proportion to its digits, not to their square. */
  @Test
  void anIntegerOfAMillionDigitsIsReadInTime() {
    byte[] body = SessionProtectionVectorsTest.join(List.of("{\"n\":", times("7", 1_000_000), "}"));

    assertTimeoutPreemptively(
        Duration.ofSeconds(10), () -> SessionProtectionVectorsTest.judge("clean", body));
  }
}
