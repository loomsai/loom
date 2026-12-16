#!/usr/bin/env node
// Exchange the agent's workload token for a Loom token (RFC 8693; it never
// outlives the workload token) and save it, 0600, where resolveToken reads it
// (lib/loom-client.mjs, agent mode). A hook's resolveToken runs this when it
// is due. Exits 1 when the exchange did not happen; writes nothing else.
import { exchangeAgentToken } from "../lib/loom-client.mjs";

exchangeAgentToken().then(
  (ok) => process.exit(ok ? 0 : 1),
  () => process.exit(1),
);
