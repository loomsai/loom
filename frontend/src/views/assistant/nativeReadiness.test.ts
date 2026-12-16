import { afterEach, expect, it, vi } from "vitest";
import { ApiError } from "../../api";
import { refusalReason } from "./chatStore";
import { readAssistantCheck, readReadiness } from "./readiness";

afterEach(() => vi.unstubAllGlobals());

it.each([
  "provider_required",
  "model_required",
  "budget_required",
  "model_price_unknown",
  "provider_key_missing",
  "bedrock_configuration_missing",
  "bedrock_requires_direct_route",
])("keeps native configuration failure %s consistent across chat and readiness", async (reason) => {
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response(
          JSON.stringify({
            checks: { assistant: { ok: false, reason, required: false } },
          }),
          { status: 200 },
        ),
    ),
  );
  expect(await readAssistantCheck()).toEqual({ check: "failing", reason });
  expect(
    refusalReason(
      new ApiError({
        status: 503,
        code: "ASSISTANT_UNAVAILABLE",
        message: "configuration failed",
        detail: { reason },
      }),
    ),
  ).toEqual({ kind: "failing" });
});

it.each(["revocation_list_unready", "signing_keyring_unready"])(
  "names the token state out of date %s, not a configuration failure, across chat and readiness",
  async (reason) => {
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(JSON.stringify({ checks: { assistant: { ok: false, reason, required: false } } }), {
            status: 503,
          }),
      ),
    );
    expect(await readAssistantCheck()).toEqual({ check: "token_state", reason });
    expect(await readReadiness()).toEqual({ kind: "token_state" });
    expect(
      refusalReason(
        new ApiError({
          status: 503,
          code: "ASSISTANT_UNAVAILABLE",
          message: "the native assistant cannot answer",
          detail: { reason },
        }),
      ),
    ).toEqual({ kind: "token_state" });
  },
);
