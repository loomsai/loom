<!-- loom:decisions-start v1 keys=decision:3f9a0c2e7b1d4a55,decision:a17c0e44b2d9f310 sha256=221063f8e49d -->
### Decisions behind this change

<details><summary><b>Decision:</b> Retry failed upload parts with exponential backoff and jitter, capped at 60 s.</summary>

**Context:** Retry delay for failed upload parts.
**Why:** A fixed delay makes clients retry in step; the load test showed a 503 burst at every retry tick.
**Rejected:** A fixed 5 s delay, because it keeps clients in step.
**Rejected:** A client-side retry queue, because the uploader cannot recover its state after a crash.
**Loom key:** `decision:3f9a0c2e7b1d4a55`

</details>
<details><summary><b>Decision (proposed):</b> Keep part size at 8 MiB.</summary>

**Context:** Part size for multipart uploads.
**Why:** Larger parts raise the cost of each retry; smaller ones exceed the store's part-count limit for 80 GiB files.
**Loom key:** `decision:a17c0e44b2d9f310`

</details>

Not shown here: 1 more decision, 1 kept private. In ClickHouse Loom: run cc-5d1c2e9a-7f3b-4c1d-9e2a-0b6f4a8c2d17.
<!-- loom:decisions-end
Loom-Run: cc-5d1c2e9a-7f3b-4c1d-9e2a-0b6f4a8c2d17
-->
