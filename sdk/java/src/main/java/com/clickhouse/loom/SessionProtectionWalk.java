package com.clickhouse.loom;

import com.fasterxml.jackson.core.JsonFactory;
import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.core.StreamReadConstraints;
import com.fasterxml.jackson.core.StreamReadFeature;
import com.fasterxml.jackson.databind.DeserializationFeature;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.json.JsonMapper;
import java.nio.ByteBuffer;
import java.nio.charset.CharacterCodingException;
import java.nio.charset.CodingErrorAction;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;

/**
 * The decoder and the walk that look for {@code "mirrored": true} in one answer: at the top
 * level, under {@code result}, {@code structuredContent} or {@code error.data}, in a row of
 * {@code items}, or in the JSON object a text block of {@code content} holds. Every refusal is a
 * {@link SessionProtectionUnavailableException}.
 */
final class SessionProtectionWalk {
  /** The nodes one answer's walk visits at most. */
  static final int NODE_LIMIT = 10_000;

  /** The UTF-8 bytes of text blocks one answer's walk reads at most. */
  static final int TEXT_BYTE_LIMIT = 4 * 1024 * 1024;

  /** The arrays and objects inside one another that are read; {@code {"a":[]}} is 2. */
  static final int DEPTH_LIMIT = 512;

  /**
   * What a text block may carry around the object it holds: Unicode white space, U+001C to
   * U+001F, U+FEFF and NUL. The set is spelled out because the runtime's own white-space sets
   * differ from it and change with the runtime.
   */
  static final String PADDING =
      "\u0000\u0009\n\u000b\u000c\r\u001c\u001d\u001e\u001f\u0020\u0085\u00a0\u1680"
          + "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
          + "\u2028\u2029\u202f\u205f\u3000\ufeff";

  /**
   * The walk's own mapper, so no setting of the client's or the application's reaches it. Its
   * only bound is the nesting depth: a number, a string and a name of any length are read. Long
   * integers go through the library's parser, whose cost does not grow with the square of the
   * digits. Data after the value is an error.
   */
  private static final JsonMapper JSON =
      JsonMapper.builder(
              JsonFactory.builder()
                  .streamReadConstraints(
                      StreamReadConstraints.builder()
                          .maxNestingDepth(DEPTH_LIMIT)
                          .maxNumberLength(Integer.MAX_VALUE)
                          .maxStringLength(Integer.MAX_VALUE)
                          .maxNameLength(Integer.MAX_VALUE)
                          .build())
                  .enable(StreamReadFeature.USE_FAST_BIG_NUMBER_PARSER)
                  .build())
          .enable(DeserializationFeature.FAIL_ON_TRAILING_TOKENS)
          .build();

  private SessionProtectionWalk() {}

  /** Exactly one JSON value, read strictly. */
  static JsonNode decode(String text) {
    try {
      return JSON.readTree(text);
    } catch (JsonProcessingException e) {
      throw new SessionProtectionUnavailableException();
    }
  }

  /**
   * The JSON value of an answer's bytes. The bytes are decoded here and not by the mapper or the
   * HTTP client, which replace a byte that is not UTF-8, drop a byte order mark or pick another
   * charset: after that the client cannot tell what arrived.
   */
  static JsonNode decodeBody(byte[] body) {
    String text;
    try {
      text =
          StandardCharsets.UTF_8
              .newDecoder()
              .onMalformedInput(CodingErrorAction.REPORT)
              .onUnmappableCharacter(CodingErrorAction.REPORT)
              .decode(ByteBuffer.wrap(body))
              .toString();
    } catch (CharacterCodingException e) {
      throw new SessionProtectionUnavailableException();
    }
    if (!text.isEmpty() && text.charAt(0) == '\ufeff') {
      throw new SessionProtectionUnavailableException();
    }
    return decode(text);
  }

  /**
   * Whether a decoded answer carries the mark. Inside a node the order is fixed: the mark, {@code
   * result}, {@code structuredContent}, {@code error.data}, {@code items}, {@code content}.
   */
  static boolean marked(JsonNode envelope) {
    List<JsonNode> stack = new ArrayList<>();
    stack.add(envelope);
    int remaining = NODE_LIMIT;
    int textBytes = TEXT_BYTE_LIMIT;
    while (!stack.isEmpty()) {
      remaining--;
      if (remaining < 0) {
        throw new SessionProtectionUnavailableException();
      }
      JsonNode item = stack.remove(stack.size() - 1);
      if (!item.isObject()) {
        continue;
      }
      JsonNode mirrored = item.get("mirrored");
      if (mirrored != null) {
        if (!mirrored.isBoolean()) {
          throw new SessionProtectionUnavailableException();
        }
        if (mirrored.booleanValue()) {
          return true;
        }
      }
      for (String key : List.of("result", "structuredContent")) {
        JsonNode child = item.get(key);
        if (child != null && child.isObject()) {
          stack.add(child);
        }
      }
      JsonNode error = item.get("error");
      if (error != null && error.isObject()) {
        JsonNode data = error.get("data");
        if (data != null && data.isObject()) {
          stack.add(data);
        }
      }
      JsonNode items = item.get("items");
      if (items != null && items.isArray()) {
        if (stack.size() + items.size() > remaining) {
          throw new SessionProtectionUnavailableException();
        }
        items.forEach(stack::add);
      }
      JsonNode content = item.get("content");
      if (content == null || !content.isArray()) {
        continue;
      }
      if (stack.size() + content.size() > remaining) {
        throw new SessionProtectionUnavailableException();
      }
      remaining -= content.size();
      for (JsonNode block : content) {
        String text = blockText(block);
        if (text == null) {
          continue;
        }
        if (text.length() > textBytes) {
          throw new SessionProtectionUnavailableException();
        }
        textBytes -= utf8Length(text); // the whole text, padding included
        if (textBytes < 0) {
          throw new SessionProtectionUnavailableException();
        }
        int start = 0;
        int end = text.length();
        while (start < end && PADDING.indexOf(text.charAt(start)) >= 0) {
          start++;
        }
        while (end > start && PADDING.indexOf(text.charAt(end - 1)) >= 0) {
          end--;
        }
        // Only a brace starts an object: any other block is plain text.
        if (start < end && text.charAt(start) == '{') {
          stack.add(decode(text.substring(start, end)));
        }
      }
    }
    return false;
  }

  /** The text of a {@code {"type": "text", "text": <string>}} block, else null. */
  private static String blockText(JsonNode block) {
    if (!block.isObject()) {
      return null;
    }
    JsonNode type = block.get("type");
    JsonNode text = block.get("text");
    boolean textBlock = type != null && type.isTextual() && "text".equals(type.textValue());
    return textBlock && text != null && text.isTextual() ? text.textValue() : null;
  }

  /**
   * The bytes of the text in UTF-8, with three for half of a surrogate pair. The runtime's
   * encoder writes one byte for such a half, so its count differs.
   */
  private static int utf8Length(String text) {
    int bytes = 0;
    for (int i = 0; i < text.length(); i++) {
      char c = text.charAt(i);
      if (c < 0x80) {
        bytes += 1;
      } else if (c < 0x800) {
        bytes += 2;
      } else if (Character.isHighSurrogate(c)
          && i + 1 < text.length()
          && Character.isLowSurrogate(text.charAt(i + 1))) {
        bytes += 4;
        i++;
      } else {
        bytes += 3;
      }
    }
    return bytes;
  }
}
