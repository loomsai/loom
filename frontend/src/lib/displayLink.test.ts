import { describe, expect, it } from "vitest";
import { displayLink } from "./displayLink";

describe("displayLink", () => {
  it("keeps an https link with a host as it is written", () => {
    for (const link of [
      "https://pages.example.com/page-1",
      "https://source.example.test/document#section",
      "HTTPS://pages.example.com:8443/a?b=c",
    ]) {
      expect(displayLink(link)).toBe(link);
    }
  });

  // Fails when a string the server's rule refuses becomes an href.
  it("refuses every other scheme, a user name, a missing host, and a space, backslash or control character", () => {
    for (const link of [
      "",
      null,
      undefined,
      "http://pages.example.com/page-1",
      "javascript:alert(1)",
      "data:text/html,<script>alert(1)</script>",
      "urn:ref",
      "//pages.example.com/page-1",
      "pages.example.com/page-1",
      "https:pages.example.com",
      "https:///pages.example.com",
      "https://",
      "https://:443/x",
      "https://[invalid",
      "https://name@source.example.test/doc",
      "https://name:secret@source.example.test/doc",
      "https://@source.example.test/doc",
      "https://pages.example.com/a b",
      "https://pages.example.com/a\tb",
      "https://pages.example.com\\@evil.example/",
      "https://pages.example.com/\u0000",
      "https://pages.example.com/\u007f",
      // A space to the server's rule that `\s` leaves out.
      "https://pages.example.com/a\u0085b",
      " https://pages.example.com/",
    ]) {
      expect(displayLink(link), String(link)).toBeNull();
    }
  });
});
