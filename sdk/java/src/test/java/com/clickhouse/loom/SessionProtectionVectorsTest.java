package com.clickhouse.loom;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.clickhouse.loom.SessionProtectionStore.State;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Iterator;
import java.util.List;
import java.util.Set;
import java.util.stream.Stream;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;

/**
 * The walk gives every vector of the file all clients share its outcome. The file is read from
 * this repository; a checkout without it fails here.
 */
class SessionProtectionVectorsTest {
  private static final ObjectMapper JSON = new ObjectMapper();
  private static final Set<String> OUTCOMES = Set.of("mirrored", "clean", "refused");

  /** A part of a body that is {@code unit} written {@code count} times. */
  record Repeat(String unit, int count) {}

  /** One vector: an envelope with what fills it, or the parts of a body. */
  record Row(String name, String expect, JsonNode envelope, JsonNode fill, List<Object> body) {}

  /**
   * The bytes of one answer: a string is its UTF-8 bytes, an integer one byte and a {@link
   * Repeat} its unit's bytes that many times.
   */
  static byte[] join(List<Object> parts) {
    ByteArrayOutputStream out = new ByteArrayOutputStream();
    for (Object part : parts) {
      if (part instanceof String text) {
        out.writeBytes(text.getBytes(StandardCharsets.UTF_8));
      } else if (part instanceof Integer one) {
        out.write(one);
      } else {
        Repeat repeat = (Repeat) part;
        byte[] unit = repeat.unit().getBytes(StandardCharsets.UTF_8);
        for (int i = 0; i < repeat.count(); i++) {
          out.writeBytes(unit);
        }
      }
    }
    return out.toByteArray();
  }

  /**
   * Hands {@code body} to a latch over a clean store as the answer of a 200: {@code mirrored} is
   * a return with the store protected after one mark, {@code clean} a return with the store
   * untouched, {@code refused} a throw with the store protected after one mark.
   */
  static void judge(String expect, byte[] body) {
    RecordingStore store = new RecordingStore();
    SessionProtection latch = new SessionProtection(store);
    if (expect.equals("clean")) {
      assertNotNull(latch.observe(body, 200));
      assertEquals(0, store.marks.get());
      assertEquals(0, store.reads.get());
      assertEquals(State.CLEAN, store.state);
      return;
    }
    if (expect.equals("mirrored")) {
      assertNotNull(latch.observe(body, 200));
    } else {
      assertEquals("refused", expect);
      SessionProtectionUnavailableException e =
          assertThrows(SessionProtectionUnavailableException.class, () -> latch.observe(body, 200));
      assertNull(e.getCause());
    }
    assertEquals(1, store.marks.get());
    assertEquals(State.PROTECTED, store.state);
  }

  /** The rows of a document in the file's form. A key the form does not have fails. */
  static List<Row> rows(JsonNode document) {
    requireKeys(document, Set.of("description", "vectors"), "the document");
    List<Row> rows = new ArrayList<>();
    for (JsonNode vector : document.get("vectors")) {
      requireKeys(vector, Set.of("name", "expect", "envelope", "fill", "body"), "a vector");
      String name = vector.get("name").textValue();
      String expect = vector.get("expect").textValue();
      require(OUTCOMES.contains(expect), name + ": expect is " + expect);
      require(vector.has("envelope") != vector.has("body"), name + ": one of envelope and body");
      require(!(vector.has("body") && vector.has("fill")), name + ": fill beside body");
      if (vector.has("body")) {
        rows.add(new Row(name, expect, null, null, parts(name, vector.get("body"))));
        continue;
      }
      require(vector.get("envelope").isObject(), name + ": the envelope is an object");
      JsonNode fill = vector.has("fill") ? vector.get("fill") : JSON.createArrayNode();
      for (JsonNode entry : fill) {
        requireKeys(entry, Set.of("key", "count", "value", "text_repeat"), name + ": a fill entry");
        require(entry.get("value").isObject(), name + ": a fill value is an object");
        if (entry.has("text_repeat")) {
          requireKeys(entry.get("text_repeat"), Set.of("unit", "count"), name + ": text_repeat");
        }
      }
      rows.add(new Row(name, expect, vector.get("envelope"), fill, null));
    }
    return rows;
  }

  private static List<Object> parts(String name, JsonNode body) {
    List<Object> parts = new ArrayList<>();
    for (JsonNode part : body) {
      if (part.isTextual()) {
        parts.add(part.textValue());
      } else if (part.isInt()) {
        require(part.intValue() >= 0 && part.intValue() <= 255, name + ": a byte is 0 to 255");
        parts.add(part.intValue());
      } else {
        requireKeys(part, Set.of("unit", "count"), name + ": a repeated part");
        require(part.has("unit") && part.has("count"), name + ": a repeated part names both");
        parts.add(new Repeat(part.get("unit").textValue(), part.get("count").intValue()));
      }
    }
    return parts;
  }

  private static void requireKeys(JsonNode node, Set<String> known, String what) {
    require(node.isObject(), what + " is an object");
    for (Iterator<String> names = node.fieldNames(); names.hasNext(); ) {
      String key = names.next();
      require(known.contains(key), what + " has the unknown key " + key);
    }
  }

  private static void require(boolean holds, String message) {
    if (!holds) {
      throw new IllegalArgumentException(message);
    }
  }

  /** Runs one row and compares the outcome. An array a fill builds holds separate copies. */
  static void run(Row row) {
    if (row.body() != null) {
      judge(row.expect(), join(row.body()));
      return;
    }
    ObjectNode envelope = row.envelope().deepCopy();
    for (JsonNode entry : row.fill()) {
      ObjectNode value = entry.get("value").deepCopy();
      JsonNode repeat = entry.get("text_repeat");
      if (repeat != null) {
        value.put("text", repeat.get("unit").textValue().repeat(repeat.get("count").intValue()));
      }
      ArrayNode filled = envelope.putArray(entry.get("key").textValue());
      for (int i = 0; i < entry.get("count").intValue(); i++) {
        filled.add(value.deepCopy());
      }
    }
    switch (row.expect()) {
      case "mirrored" -> assertTrue(SessionProtectionWalk.marked(envelope));
      case "clean" -> assertFalse(SessionProtectionWalk.marked(envelope));
      default ->
          assertThrows(
              SessionProtectionUnavailableException.class,
              () -> SessionProtectionWalk.marked(envelope));
    }
  }

  static Stream<Arguments> vectors() throws IOException {
    Path file =
        Path.of(System.getProperty("basedir", "."))
            .resolve("../testdata/session_protection_vectors.json");
    return rows(JSON.readTree(file.toFile())).stream().map(row -> Arguments.of(row.name(), row));
  }

  @ParameterizedTest(name = "{0}")
  @MethodSource("vectors")
  void theWalkGivesEachSharedVectorItsOutcome(String name, Row row) {
    run(row);
  }

  private static JsonNode document(String vectors) throws IOException {
    return JSON.readTree("{\"description\":\"d\",\"vectors\":[" + vectors + "]}");
  }

  @Test
  void theReaderRunsARowWithABody() throws IOException {
    List<Row> rows =
        rows(
            document(
                "{\"name\":\"text\",\"body\":[\"{\\\"mirrored\\\":true}\"],\"expect\":\"mirrored\"},"
                    + "{\"name\":\"byte\",\"body\":[\"{\\\"note\\\":\\\"\",255,\"\\\"}\"],"
                    + "\"expect\":\"refused\"},"
                    + "{\"name\":\"repeat\",\"body\":[\"{\\\"a\\\":\",{\"unit\":\"[\",\"count\":3},"
                    + "{\"unit\":\"]\",\"count\":3},\"}\"],\"expect\":\"clean\"}"));

    assertEquals(List.of("text", "byte", "repeat"), rows.stream().map(Row::name).toList());
    assertEquals("{\"a\":[[[]]]}", new String(join(rows.get(2).body()), StandardCharsets.UTF_8));
    assertEquals(12, join(rows.get(1).body()).length);
    assertEquals((byte) 0xff, join(rows.get(1).body())[9]);
    rows.forEach(SessionProtectionVectorsTest::run);

    // The outcome is compared, not only computed: a row that names another one fails.
    Row wrong = new Row("wrong", "clean", null, null, rows.get(0).body());
    assertThrows(AssertionError.class, () -> run(wrong));
  }

  @Test
  void theReaderRefusesAKeyItDoesNotKnow() {
    for (String vectors :
        List.of(
            "{\"name\":\"n\",\"envelope\":{},\"expect\":\"clean\",\"note\":\"x\"}",
            "{\"name\":\"n\",\"body\":[{\"unit\":\"x\",\"count\":1,\"pad\":0}],\"expect\":\"clean\"}",
            "{\"name\":\"n\",\"envelope\":{\"items\":[]},\"expect\":\"clean\","
                + "\"fill\":[{\"key\":\"items\",\"count\":1,\"value\":{},\"note\":\"x\"}]}",
            "{\"name\":\"n\",\"envelope\":{\"content\":[]},\"expect\":\"clean\",\"fill\":[{\"key\":"
                + "\"content\",\"count\":1,\"value\":{},\"text_repeat\":{\"unit\":\"x\",\"count\":1,"
                + "\"pad\":0}}]}")) {
      assertThrows(IllegalArgumentException.class, () -> rows(document(vectors)), vectors);
    }
    assertThrows(
        IllegalArgumentException.class,
        () -> rows(JSON.readTree("{\"description\":\"d\",\"vectors\":[],\"note\":\"x\"}")));
  }

  @Test
  void theReaderRefusesBothFormsAndNeither() {
    for (String vectors :
        List.of(
            "{\"name\":\"n\",\"envelope\":{},\"body\":[\"{}\"],\"expect\":\"clean\"}",
            "{\"name\":\"n\",\"expect\":\"clean\"}",
            "{\"name\":\"n\",\"body\":[\"{}\"],\"fill\":[],\"expect\":\"clean\"}")) {
      assertThrows(IllegalArgumentException.class, () -> rows(document(vectors)), vectors);
    }
  }
}
